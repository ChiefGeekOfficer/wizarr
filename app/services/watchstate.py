"""Opt-in WatchState integration. Only the background leader performs mutations.

The journal commits before command submission: an interrupted submit is never
blindly replayed. Remote command completion is not item-level verification.
"""

import base64
import copy
import hashlib
import re
import shlex
from datetime import UTC, datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from sqlalchemy import JSON, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation, Settings, User, WatchStateLink
from app.services import outbound
from app.services.invitation_email import public_base_url
from app.services.watchstate_client import WatchStateError, check_schedule
from app.services.watchstate_output import output_details

PREFIX = "watchstate_"
ACTIVE = (
    "queued",
    "processing",
    "submitting",
    "importing",
    "exporting",
    "recovering",
    "abandoning",
)
MODES = ("off", "map", "two_way")
ACTIONS = ("inspect", "create", "copy", "two_way", "pause")


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def _values():
    return {
        row.key.removeprefix(PREFIX): row.value or ""
        for row in Settings.query.filter(Settings.key.startswith(PREFIX)).all()
    }


def config():
    values = _values()
    return {
        "url": values.get("url", ""),
        "configured": bool(values.get("url") and values.get("key")),
        "enabled": values.get("enabled") == "true",
        "default_mode": values.get("default_mode", "off"),
        "auto_invites": values.get("auto_invites") == "true",
        "invitation_default": values.get("default_mode", "off")
        if values.get("auto_invites") == "true"
        else "off",
    }


def _cipher():
    secret = str(current_app.config["SECRET_KEY"]).encode()
    return Fernet(
        base64.urlsafe_b64encode(
            hashlib.sha256(b"wizarr-watchstate-v1\0" + secret).digest()
        )
    )


def save_config(form):
    old = _values()
    try:
        url = public_base_url(form.get("url", ""))
    except ValueError:
        raise ValueError(
            "Enter the WatchState HTTP(S) address without credentials, a query, or a fragment."
        ) from None
    error = outbound.url_error(url)
    if error:
        raise ValueError(error)
    if old.get("url") and old["url"] != url and WatchStateLink.query.first():
        raise ValueError(
            "Existing account mappings belong to the saved WatchState installation. Keep its URL or review the mappings before changing installations."
        )
    # The current form has one invitation-default selector. Keep accepting the
    # previous fields so old clients/forms do not unexpectedly enable automation.
    unified_default = form.get("invitation_default")
    mode = (
        unified_default
        if unified_default is not None
        else form.get("default_mode", "off")
    )
    if mode not in MODES:
        raise ValueError("Choose a valid invitation default.")
    if mode == "two_way" and not form.get("acknowledge"):
        raise ValueError(
            "Confirm that two-way sync can change watched and resume state on both servers."
        )
    key = form.get("api_key", "").strip()
    encrypted = _cipher().encrypt(key.encode()).decode() if key else old.get("key", "")
    if not encrypted:
        raise ValueError("Enter the WatchState API key.")
    values = {
        "url": url,
        "key": encrypted,
        "enabled": "true" if form.get("enabled") else "false",
        "auto_invites": "true"
        if (mode != "off" if unified_default is not None else form.get("auto_invites"))
        else "false",
        "default_mode": mode,
    }
    for name, value in values.items():
        row = Settings.query.filter_by(key=PREFIX + name).first()
        if row is None:
            row = Settings(key=PREFIX + name)
            db.session.add(row)
        row.value = value
    db.session.commit()


def client():
    from app.services.watchstate_client import WatchStateClient

    values = _values()
    if not values.get("url") or not values.get("key"):
        raise ValueError("Configure WatchState in Settings first.")
    try:
        key = _cipher().decrypt(values["key"].encode()).decode()
    except InvalidToken:
        raise ValueError(
            "Re-enter the WatchState API key; the saved key could not be decrypted."
        ) from None
    return WatchStateClient(values["url"], key)


def _pair(source, destination, *, allow_disabled=False):
    if not source or not destination or not source.server or not destination.server:
        raise ValueError("Both accounts need a media server.")
    pair = {
        source.server.server_type: source,
        destination.server.server_type: destination,
    }
    if set(pair) != {"plex", "emby"}:
        raise ValueError("Choose one Plex account and one Emby account.")
    if not allow_disabled and (source.is_disabled or destination.is_disabled):
        raise ValueError("Enable both media accounts before connecting watch history.")
    return pair["plex"], pair["emby"]


def can_choose_plex(link):
    """Allow initial selection/correction only before any verified mapping or work."""
    if link is None:
        return True
    return link.state not in ACTIVE and not any(
        (
            link.identity,
            link.instance_url,
            link.mode == "two_way",
            link.plex_backend,
            link.emby_backend,
            link.plex_server_uuid,
            link.emby_server_uuid,
            link.emby_remote_id,
            link.command,
            link.command_token,
            link.command_submitted_at,
            link.phase,
            link.original_flags,
            link.result_details,
        )
    )


class NativeMigrationConflict(ValueError):
    """A native migration owns this account pair until its review is finished."""


def _native_lock(plex_user_id, emby_user_id):
    # Lazy model import avoids coupling the two orchestration modules.
    from app.native_models import NativeMigrationJob

    return (
        db.session.query(NativeMigrationJob.id)
        .filter(
            NativeMigrationJob.active_key.is_not(None),
            or_(
                NativeMigrationJob.source_user_id == plex_user_id,
                NativeMigrationJob.target_user_id == emby_user_id,
            ),
        )
        .exists()
    )


def _assert_no_native_migration(plex_user_id, emby_user_id):
    if db.session.query(_native_lock(plex_user_id, emby_user_id)).scalar():
        raise NativeMigrationConflict(
            "Finish or discard the native watched-state migration for these accounts before starting WatchState matching or sync."
        )


def queue_pair(source, destination, action, plex_remote_id=None, *, automatic=False):
    if not config()["enabled"]:
        raise ValueError("Enable the WatchState integration in Settings first.")
    if action not in ACTIONS:
        raise ValueError("Choose a valid WatchState action.")
    plex, emby = _pair(
        source, destination, allow_disabled=action in ("pause", "inspect")
    )
    if action in ("create", "copy", "two_way"):
        _assert_no_native_migration(plex.id, emby.id)
    link = WatchStateLink.query.filter_by(
        plex_user_id=plex.id, emby_user_id=emby.id
    ).first()
    if link is None:
        link = WatchStateLink(plex_user_id=plex.id, emby_user_id=emby.id, state="ready")
        db.session.add(link)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            link = WatchStateLink.query.filter_by(
                plex_user_id=plex.id, emby_user_id=emby.id
            ).one()
    if link.state in ACTIVE:
        return link
    if link.command_token and link.phase in ("import", "export"):
        _save(
            link,
            "importing" if link.phase == "import" else "exporting",
            "Resuming checks for the existing command.",
        )
        return link
    if link.phase == "uncertain":
        raise ValueError(
            "A previous command may still exist in WatchState. Review its command history before starting more work."
        )
    if plex_remote_id:
        if not str(plex_remote_id).isdigit():
            raise ValueError("The Plex remote user ID must be numeric.")
        if str(plex_remote_id) != link.plex_remote_id and not can_choose_plex(link):
            raise ValueError(
                "This mapping already belongs to a different Plex user ID."
            )
    queued = WatchStateLink.query.filter(
        WatchStateLink.id == link.id, WatchStateLink.state.notin_(ACTIVE)
    )
    if action in ("create", "copy", "two_way"):
        queued = queued.filter(~_native_lock(plex.id, emby.id))
    changed = queued.update(
        {
            "state": "queued",
            "action": action,
            "automatic": automatic,
            "message": "Queued for the background worker.",
            "phase": None,
            "result_details": None
            if action in ("copy", "two_way")
            else link.result_details,
            "command": None,
            "command_token": None,
            "updated_at": now(),
            "plex_remote_id": str(plex_remote_id)
            if plex_remote_id
            else link.plex_remote_id,
        },
        synchronize_session=False,
    )
    db.session.commit()
    db.session.refresh(link)
    if not changed and action in ("create", "copy", "two_way"):
        _assert_no_native_migration(plex.id, emby.id)
    return link


def snapshot_invitation(form, source_user_id, servers):
    cfg = config()
    mode = form.get("watchstate_mode", "default")
    if mode == "default":
        mode = cfg["default_mode"] if cfg["enabled"] and cfg["auto_invites"] else "off"
    if mode not in MODES:
        raise ValueError("Choose a valid WatchState invitation option.")
    if mode == "off":
        return {"watchstate_mode": None, "watchstate_source_email": None}
    source = db.session.get(User, source_user_id) if source_user_id else None
    if (
        not source
        or not source.server
        or source.server.server_type != "plex"
        or len(servers) != 1
        or servers[0].server_type != "emby"
    ):
        # A default applies only to supported cross-server invitations.
        if form.get("watchstate_mode", "default") == "default":
            return {"watchstate_mode": None, "watchstate_source_email": None}
        raise ValueError(
            "Automatic WatchState matching requires an existing Plex user invited to one Emby server."
        )
    if not cfg["enabled"] or not cfg["configured"]:
        raise ValueError("Configure and enable WatchState first.")
    email = (source.email or "").strip().casefold()
    if form.get("unlimited"):
        raise ValueError(
            "Automatic watch-history matching requires a single-use invitation for this selected Plex account."
        )
    # The durable source account and provisioning provenance bind new invites.
    # Keep this snapshot only for the compatibility checks on older invitations.
    return {"watchstate_mode": mode, "watchstate_source_email": email or None}


def discover_invites():
    """Discover only durable provisioning records; never guess by name/code."""
    for inv in Invitation.query.filter(
        Invitation.watchstate_mode.in_(("map", "two_way"))
    ).all():
        source = (
            db.session.get(User, inv.source_user_id) if inv.source_user_id else None
        )
        if not source or not source.server or source.server.server_type != "plex":
            continue
        destinations = {
            u.id: u for u in inv.users if u.server and u.server.server_type == "emby"
        }
        attempts = EmbyConnectOnboarding.query.filter_by(invitation_id=inv.id).all()
        for attempt in attempts:
            if (
                attempt.state
                not in ("new", "creating", "password", "configuring", "support")
                and attempt.user_id
            ):
                u = db.session.get(User, attempt.user_id)
                if (
                    u
                    and u.token == attempt.external_user_id
                    and u.server_id == attempt.server_id
                ):
                    destinations[u.id] = u
        for destination in destinations.values():
            if WatchStateLink.query.filter_by(
                plex_user_id=source.id, emby_user_id=destination.id
            ).first():
                continue
            if not destination.server or destination.server_id not in {
                s.id for s in inv.servers
            }:
                continue
            expected = inv.watchstate_source_email
            explicit_pair = (
                source.identity_id is not None
                and source.identity_id == destination.identity_id
                and source.identity_link_source in ("manual", "invitation")
                and destination.identity_link_source in ("manual", "invitation")
            )
            legacy_pair = (
                source.identity_link_source is None
                and destination.identity_link_source is None
                and bool(expected)
                and (source.email or "").strip().casefold() == expected
                and (destination.email or "").strip().casefold() == expected
            )
            if (
                source.is_disabled
                or destination.is_disabled
                or inv.unlimited
                or len(inv.servers) != 1
                or len(destinations) != 1
                or not (explicit_pair or legacy_pair)
            ):
                db.session.add(
                    WatchStateLink(
                        plex_user_id=source.id,
                        emby_user_id=destination.id,
                        state="review",
                        message="The accepted account could not be verified as the selected person. Confirm the account pair in Users before connecting watch history.",
                    )
                )
                db.session.commit()
                continue
            try:
                queue_pair(
                    source,
                    destination,
                    "two_way" if inv.watchstate_mode == "two_way" else "create",
                    automatic=True,
                )
            except NativeMigrationConflict:
                # Revisit this invitation after the native migration releases it.
                continue


def _save(link, state, message):
    link.state = state
    link.message = message
    link.updated_at = now()
    db.session.commit()


def _flags(backend):
    return {
        "import": bool(backend.get("import", {}).get("enabled", False)),
        "export": bool(backend.get("export", {}).get("enabled", False)),
    }


def _backends(api, link):
    data = api.identity(link.identity)
    for kind in ("plex", "emby"):
        name = getattr(link, f"{kind}_backend")
        backend = data.get(name)
        if (
            not isinstance(backend, dict)
            or backend.get("type") != kind
            or str(backend.get("uuid", "")) != getattr(link, f"{kind}_server_uuid")
            or str(backend.get("user", "")) != getattr(link, f"{kind}_remote_id")
        ):
            raise ValueError(
                "The WatchState backend account changed. Review its exact server/user mapping before continuing; no settings or watch state were changed by this step."
            )
    return data


def _restore(api, link):
    if not link.original_flags:
        return
    if any(any(flags.values()) for flags in link.original_flags.values()):
        _assert_no_native_migration(link.plex_user_id, link.emby_user_id)
    _backends(api, link)
    for name, flags in link.original_flags.items():
        api.update_sync(
            link.identity,
            name,
            import_enabled=flags["import"],
            export_enabled=flags["export"],
        )
    link.original_flags = None
    db.session.commit()


def _check_mapping(api, link, create=False):
    from app.services.watchstate_identity import (
        ensure_pair,
        inspect_pair,
        resolve_accounts,
    )

    plex, emby = resolve_accounts(
        link.plex_user, link.emby_user, api, plex_user_id=link.plex_remote_id
    )
    if link.emby_remote_id and str(emby.user_id) != link.emby_remote_id:
        raise ValueError(
            "The Emby account ID changed. Review this mapping before continuing."
        )
    for name, account in (("plex", plex), ("emby", emby)):
        old = getattr(link, f"{name}_server_uuid")
        if old and old != account.server_id:
            raise ValueError(
                "The media server identity changed. Review this mapping before continuing."
            )
    if link.instance_url and link.instance_url != config()["url"]:
        raise ValueError("This mapping belongs to another WatchState installation.")
    link.instance_url = config()["url"]
    link.plex_remote_id = str(plex.user_id)
    link.emby_remote_id = str(emby.user_id)
    link.plex_server_uuid = plex.server_id
    link.emby_server_uuid = emby.server_id
    db.session.commit()
    match = (
        ensure_pair(
            api, plex, emby, f"wizarr_{link.id}_{link.plex_user_id}_{link.emby_user_id}"
        )
        if create
        else inspect_pair(api, plex, emby)
    )
    link.identity = match.identity
    link.plex_backend = match.plex_backend
    link.emby_backend = match.emby_backend
    db.session.commit()
    return match


def _command(link, kind, names):
    return " ".join(
        [
            f"state:{kind}",
            "--user",
            shlex.quote(link.identity),
            *[
                part
                for name in names
                for part in ("--select-backend", shlex.quote(name))
            ],
            "--force-full",
            "-v",
            *(["--jsonl"] if kind == "export" else []),
        ]
    )


def _submit(api, link, kind, names):
    _assert_no_native_migration(link.plex_user_id, link.emby_user_id)
    # No fallback to all users or a prefix that also matches unrelated backends.
    backends = _backends(api, link)
    for name in names:
        if not name or [
            key for key in backends if key.lower().startswith(name.lower())
        ] != [name]:
            raise ValueError(
                "WatchState backend names overlap. Rename them to unambiguous names before syncing."
            )
    sessions = api.commands()
    if any(
        s.get("status") in ("queued", "running")
        and re.search(r"state:(import|export)\b", s.get("command", ""))
        for s in sessions
    ):
        _save(link, "processing", "Waiting for another WatchState sync to finish.")
        return
    command = _command(link, kind, names)
    link.command = command
    link.command_submitted_at = now()
    _save(link, "submitting", "Submitting a scoped WatchState command.")
    result = api.start_command(command)
    token = result.get("token")
    if not isinstance(token, str) or not token:
        raise ValueError("WatchState did not return a command tracking token.")
    link.command_token = token
    _save(
        link,
        "importing" if kind == "import" else "exporting",
        "WatchState is importing state."
        if kind == "import"
        else "WatchState is exporting state to Emby.",
    )


def _begin(api, link):
    if link.action in ("create", "copy", "two_way"):
        _assert_no_native_migration(link.plex_user_id, link.emby_user_id)
    # A failed cleanup must not replace the original settings snapshot.
    if link.original_flags:
        _restore(api, link)
    if link.automatic and link.phase != "mapping":
        existing = _check_mapping(api, link)
        if existing.status == "matched":
            link.action = "inspect"
        else:
            # Remember that this operation is creating/completing the pair.
            # On restart its own newly saved mapping must not look pre-existing.
            link.phase = "mapping"
        db.session.commit()
    match = _check_mapping(api, link, create=link.action in ("create", "two_way"))
    if match.status != "matched":
        _save(
            link,
            "review",
            match.message
            or "No complete matching identity exists. Choose Connect accounts to create or complete it.",
        )
        return
    if link.action in ("inspect", "create"):
        flags = _backends(api, link)
        link.mode = (
            "two_way"
            if all(
                all(_flags(flags[n]).values())
                for n in (link.plex_backend, link.emby_backend)
            )
            else "map"
        )
        if link.mode == "two_way":
            scheduled, message = check_schedule(
                api, link.identity, [link.plex_backend, link.emby_backend]
            )
            _save(link, "ready" if scheduled else "review", message)
            return
        _save(
            link,
            "ready",
            "Exact Plex and Emby accounts are connected in WatchState. Existing sync settings were preserved.",
        )
        return
    backends = _backends(api, link)
    if set(backends) != {link.plex_backend, link.emby_backend}:
        raise ValueError(
            "This identity contains additional backends. Manage its sync in WatchState to avoid changing unrelated accounts."
        )
    if link.action == "pause":
        for name in (link.plex_backend, link.emby_backend):
            api.update_sync(
                link.identity, name, import_enabled=False, export_enabled=False
            )
        link.mode = "map"
        _save(
            link,
            "ready",
            "Scheduled import/export disabled for this pair. Already running commands may still finish; webhooks must be managed in WatchState.",
        )
        return
    link.original_flags = {
        name: _flags(backends[name]) for name in (link.plex_backend, link.emby_backend)
    }
    link.phase = "import"
    db.session.commit()
    _prepare_import(api, link)
    _submit(
        api,
        link,
        "import",
        [link.plex_backend, link.emby_backend]
        if link.action == "two_way"
        else [link.plex_backend],
    )


def _prepare_import(api, link):
    _assert_no_native_migration(link.plex_user_id, link.emby_user_id)
    _backends(api, link)
    if link.action == "two_way":
        # Import both histories before enabling exports. Normal WatchState
        # timestamp conflict rules apply; this is not an additive-only merge.
        for name in (link.plex_backend, link.emby_backend):
            api.update_sync(
                link.identity, name, import_enabled=True, export_enabled=False
            )
    else:
        for name in (link.plex_backend, link.emby_backend):
            api.update_sync(
                link.identity,
                name,
                import_enabled=name == link.plex_backend,
                export_enabled=False,
            )


OLD_COPY_COMPLETED_MESSAGE = (
    "One-time sync completed. Plex import and Emby export finished successfully. "
    "WatchState does not report an exported-item total; check a few watched items in Emby to confirm the result."
)
COPY_COMPLETED_MESSAGE = (
    "One-time sync completed. Plex import and Emby export finished successfully."
)
LEGACY_COPY_MESSAGE = (
    "Copy commands finished. Review WatchState for unmatched items or per-item failures; "
    "command completion does not verify every item was copied."
)


def result_view(link):
    """Presentation of persisted outcomes; no remote calls or command log data.

    Older releases labeled every successful one-time copy as needing review.
    Normalize only that exact terminal message, never a genuine warning.
    """
    legacy = (
        link.action == "copy"
        and link.state == "review"
        and link.phase is None
        and link.message == LEGACY_COPY_MESSAGE
    )
    details = link.result_details if isinstance(link.result_details, dict) else {}
    phases = []
    for phase in ("import", "export"):
        if not isinstance(details.get(phase), dict):
            continue
        entry = {"phase": phase, **details[phase]}
        if phase == "export":
            counts = entry.get("export_counts")
            available = (
                entry.get("export_count_status") in ("confirmed", "partial")
                and isinstance(counts, dict)
                and all(
                    type(counts.get(key)) is int and counts[key] >= 0
                    for key in ("watched_updates", "resume_updates", "failed_updates")
                )
            )
            if not available:
                entry["export_counts"] = None
                entry["export_count_status"] = "unavailable"
            elif entry.get("status") != "completed":
                entry["export_count_status"] = "partial"
        phases.append(entry)
    completed = legacy or (
        link.action == "copy"
        and link.state == "ready"
        and link.phase is None
        and all(
            isinstance(details.get(phase), dict)
            and details[phase].get("status") == "completed"
            for phase in ("import", "export")
        )
    )
    message = link.message
    if legacy or (
        completed and message in (COPY_COMPLETED_MESSAGE, OLD_COPY_COMPLETED_MESSAGE)
    ):
        message = COPY_COMPLETED_MESSAGE
        if not any(
            p.get("export_counts") is not None for p in phases if p["phase"] == "export"
        ):
            message += " Export counts are unavailable for this run."
    return {
        "state": "ready" if legacy else link.state,
        "message": message,
        "phases": phases,
        "legacy_completion": legacy,
        "completed_copy": completed,
        "can_refresh_export": can_refresh_export_result(link),
    }


def can_refresh_export_result(link):
    """Only a retained, completed and explicitly scoped export can be replayed."""
    # Display-only summaries and older results may have no retained command.
    if not getattr(link, "command_token", None):
        return False
    details = link.result_details if isinstance(link.result_details, dict) else {}
    if not (
        link.action == "copy"
        and link.state == "ready"
        and link.phase is None
        and not link.original_flags
        and link.instance_url
        and isinstance(details.get("export"), dict)
        and details["export"].get("status") == "completed"
        and re.fullmatch(r"[a-fA-F0-9]{64}", link.command_token or "")
        and link.identity
        and link.emby_backend
    ):
        return False
    try:
        args = shlex.split(link.command or "")
    except ValueError:
        return False
    expected = [
        "state:export",
        "--user",
        link.identity,
        "--select-backend",
        link.emby_backend,
        "--force-full",
    ]
    return args in (expected, [*expected, "-v"], [*expected, "-v", "--jsonl"])


def refresh_export_result(link):
    """Re-read this saved export's history without submitting or changing a job."""
    if not can_refresh_export_result(link):
        raise ValueError(
            "This export has no completed saved command to refresh. No sync was started."
        )
    cfg = config()
    if not cfg["enabled"] or not cfg["configured"]:
        raise ValueError(
            "Enable and configure WatchState before refreshing this result."
        )
    if cfg["url"] != link.instance_url:
        raise ValueError(
            "The saved export belongs to a different WatchState installation. No result was changed."
        )
    fields = (
        "id",
        "state",
        "action",
        "phase",
        "command",
        "command_token",
        "instance_url",
        "identity",
        "emby_backend",
        "result_details",
        "updated_at",
        "original_flags",
    )
    saved = {name: copy.deepcopy(getattr(link, name)) for name in fields}
    api = client()
    api.check_version()
    jobs = [
        item for item in api.commands() if item.get("token") == saved["command_token"]
    ]
    if not jobs:
        raise ValueError(
            "Saved export history is no longer available in WatchState. No sync was started."
        )
    if len(jobs) != 1 or jobs[0].get("command") != saved["command"]:
        raise ValueError(
            "WatchState's saved command does not match this export. No result was changed."
        )
    job = jobs[0]
    if (
        job.get("status") != "completed"
        or type(job.get("exit_code")) is not int
        or job["exit_code"] != 0
        or job.get("outcome") != "success"
    ):
        raise ValueError(
            "WatchState has not confirmed this saved export completed successfully. No result was changed."
        )
    try:
        output = api.command_output(saved["command_token"])
    except WatchStateError as exc:
        if exc.status in (404, 410):
            raise ValueError(
                "Saved export history is no longer available in WatchState. No sync was started."
            ) from None
        raise
    refreshed = output_details(
        output, "export", saved["identity"], [saved["emby_backend"]]
    )
    if refreshed.get("status") != "completed" or refreshed.get("reason"):
        raise ValueError(
            "The saved export output could not be verified for this account. No result was changed."
        )
    if refreshed.get("export_count_status") != "confirmed" or not isinstance(
        refreshed.get("export_counts"), dict
    ):
        raise ValueError(
            "Saved export history does not contain verifiable update counts. No result was changed or sync started."
        )
    export = dict(refreshed)
    # Re-reading a transcript is not a new completion or a new operation.
    export["finished_at"] = saved["result_details"]["export"].get("finished_at")
    export["exit_code"] = saved["result_details"]["export"].get("exit_code")
    db.session.expire_all()
    if config()["url"] != saved["instance_url"]:
        raise ValueError(
            "The WatchState connection changed while refreshing. No result was changed."
        )
    guards = [
        or_(
            WatchStateLink.original_flags.is_(None),
            WatchStateLink.original_flags == JSON.NULL,
        )
        if name == "original_flags" and value is None
        else getattr(WatchStateLink, name) == value
        for name, value in saved.items()
    ]
    changed = WatchStateLink.query.filter(*guards).update(
        {"result_details": {**saved["result_details"], "export": export}},
        synchronize_session=False,
    )
    if changed != 1:
        db.session.rollback()
        raise ValueError(
            "This account's operation changed while refreshing. Reload the page to see its current result."
        )
    db.session.commit()
    db.session.refresh(link)


def _record_result(link, details, item):
    """Commit before advancing/restoring so later failures retain phase evidence."""
    if link.phase not in ("import", "export"):
        return
    exit_code = item.get("exit_code")
    entry = {
        **details,
        "finished_at": now().isoformat() + "Z",
        "exit_code": exit_code if type(exit_code) is int else None,
    }
    link.result_details = {**(link.result_details or {}), link.phase: entry}
    db.session.commit()


def _poll(api, link):
    item = next(
        (s for s in api.commands() if s.get("token") == link.command_token), None
    )
    if item is None:
        link.phase = "uncertain"
        _save(
            link,
            "review",
            "WatchState no longer has this command record. Review its history and recover or close this operation before retrying.",
        )
        return
    if item.get("command") != link.command:
        link.phase = "uncertain"
        _save(
            link,
            "review",
            "The tracked command does not match this account pair. Review the WatchState command history.",
        )
        return
    if item.get("status") in ("queued", "running"):
        link.updated_at = now()
        db.session.commit()
        return
    command_failed = (
        item.get("status") != "completed"
        or item.get("exit_code") != 0
        or item.get("outcome") != "success"
    )
    failed_reason = "WatchState did not finish the command successfully. Review its command history before retrying."
    if command_failed and link.phase != "export":
        _record_result(link, {"status": "failed", "reason": failed_reason}, item)
        raise ValueError(failed_reason)
    try:
        output = api.command_output(link.command_token)
    except WatchStateError as exc:
        details = {
            "status": "failed" if command_failed else "review",
            "reason": str(exc),
        }
        if link.phase == "export":
            details["export_count_status"] = "unavailable"
            details["export_count_reason"] = (
                "A complete export transcript could not be verified."
            )
        _record_result(link, details, item)
        raise ValueError(str(exc)) from None
    details = output_details(
        output,
        link.phase,
        link.identity,
        [link.plex_backend, link.emby_backend]
        if link.phase == "import" and link.action == "two_way"
        else [link.plex_backend if link.phase == "import" else link.emby_backend],
    )
    if command_failed:
        details["status"] = "failed"
        details["reason"] = failed_reason
        if details.get("export_counts") is not None:
            details["export_count_status"] = "partial"
    _record_result(link, details, item)
    reason = details["reason"]
    if reason:
        stage = (
            "Plex import needs review. Emby export was not started. "
            if link.phase == "import" and link.action == "copy"
            else "Import needs review. Two-way sync was not enabled. "
            if link.phase == "import"
            else "Emby export needs review; some items may already have changed. "
        )
        raise ValueError(stage + reason)
    if link.phase == "import":
        _assert_no_native_migration(link.plex_user_id, link.emby_user_id)
        if link.action == "two_way":
            _backends(api, link)
            for name in (link.plex_backend, link.emby_backend):
                api.update_sync(
                    link.identity, name, import_enabled=True, export_enabled=True
                )
            link.original_flags = None
            link.mode = "two_way"
            link.phase = None
            scheduled, message = check_schedule(
                api, link.identity, [link.plex_backend, link.emby_backend]
            )
            _save(
                link,
                "ready" if scheduled else "review",
                message
                + " Import commands finished; individual media results are not independently verified.",
            )
        else:
            link.phase = "export"
            link.command_token = None
            _save(
                link,
                "processing",
                "Plex import finished. Preparing the scoped Emby export.",
            )
            _submit(api, link, "export", [link.emby_backend])
    else:
        _restore(api, link)
        link.phase = None
        _save(
            link,
            "ready",
            COPY_COMPLETED_MESSAGE,
        )


def _step(api, link):
    if (not link.plex_user or not link.emby_user) and link.state not in (
        "recovering",
        "abandoning",
    ):
        if link.state == "submitting" or link.phase == "uncertain":
            link.phase = "uncertain"
            _save(
                link,
                "review",
                "A media account was removed during an unconfirmed submission. Review the saved command in WatchState before changing this pair.",
            )
            return
        if link.command_token:
            item = next(
                (s for s in api.commands() if s.get("token") == link.command_token),
                None,
            )
            if (
                item
                and item.get("command") == link.command
                and item.get("status") in ("queued", "running")
            ):
                api.cancel_command(link.command_token)
                _save(
                    link,
                    link.state,
                    "A media account was removed. Waiting for WatchState to stop the pending command before restoring settings.",
                )
                return
        _restore(api, link)
        _save(
            link,
            "error",
            "A media account was removed. This operation stopped; its saved journal was retained.",
        )
        return
    if link.state in ("recovering", "abandoning"):
        sessions = api.commands()
        if link.state == "recovering":
            item = next(
                (s for s in sessions if s.get("token") == link.command_token), None
            )
            try:
                created = (
                    datetime.fromisoformat(
                        (item or {}).get("created_at", "").replace("Z", "+00:00")
                    )
                    .astimezone(UTC)
                    .replace(tzinfo=None)
                )
                recent = (
                    link.command_submitted_at
                    and created >= link.command_submitted_at - timedelta(seconds=5)
                    and created <= now() + timedelta(minutes=5)
                )
            except (ValueError, TypeError, AttributeError):
                recent = False
            if not item or item.get("command") != link.command or not recent:
                _save(
                    link,
                    "review",
                    "That job reference does not match the saved scoped command. Check the WatchState command history.",
                )
                return
            link.phase = (
                "import" if link.command.startswith("state:import ") else "export"
            )
            _save(
                link,
                "importing" if link.phase == "import" else "exporting",
                "Resumed tracking the existing WatchState command.",
            )
        else:
            if any(
                s.get("command") == link.command
                and s.get("status") in ("queued", "running")
                for s in sessions
            ):
                _save(
                    link,
                    "review",
                    "A matching WatchState command is still queued or running. Recover it instead of closing this operation.",
                )
                return
            _restore(api, link)
            link.phase = None
            link.command_token = None
            link.command = None
            _save(
                link,
                "review",
                "Previous sync settings restored. No migration result was verified. You can now start a new operation.",
            )
        return
    if link.state == "submitting":
        link.phase = "uncertain"
        _save(
            link,
            "review",
            "A command submission was interrupted. It may exist in WatchState; no duplicate was submitted. Review WatchState command history.",
        )
        return
    if link.state in ("importing", "exporting"):
        _poll(api, link)
        return
    _save(link, "processing", "Checking the exact account pair in WatchState.")
    if link.phase in ("import", "export"):
        if link.phase == "import":
            _prepare_import(api, link)
        _submit(
            api,
            link,
            link.phase,
            [link.plex_backend, link.emby_backend]
            if link.action == "two_way" and link.phase == "import"
            else [link.plex_backend if link.phase == "import" else link.emby_backend],
        )
    else:
        _begin(api, link)


def queue_recovery(link, action, token=""):
    if not config()["enabled"]:
        raise ValueError("Enable WatchState before recovering an operation.")
    if link.state in ACTIVE:
        return
    if link.phase != "uncertain":
        raise ValueError("This operation does not need command recovery.")
    if action == "recover":
        if not re.fullmatch(r"[a-fA-F0-9]{64}", token):
            raise ValueError("Enter the 64-character command token from WatchState.")
        link.command_token = token
    _save(
        link,
        "recovering" if action == "recover" else "abandoning",
        "Queued command recovery for the background worker.",
    )


def process_pending(app):
    """Called by the elected scheduler leader, one bounded batch at a time."""
    from app.services import watchstate_discovery

    with app.app_context():
        if not config()["enabled"]:
            return
        try:
            discover_invites()
            api = client()
            api.check_version()
        except Exception:
            db.session.rollback()
            # Never log credentials, full response bodies, or exception text.
            for waiting in WatchStateLink.query.filter(
                WatchStateLink.state.in_(ACTIVE)
            ).all():
                waiting.message = "WatchState is unavailable or its version is unsupported. Test the saved connection in Settings; the worker will retry."
            db.session.commit()
            watchstate_discovery.connection_failed()
            current_app.logger.warning("WatchState background connection check failed")
            return
        for link in (
            WatchStateLink.query.filter(WatchStateLink.state.in_(ACTIVE))
            .order_by(WatchStateLink.id)
            .limit(10)
            .all()
        ):
            try:
                _step(api, link)
            except Exception as exc:
                db.session.rollback()
                if isinstance(exc, NativeMigrationConflict):
                    _save(link, "review", str(exc))
                    continue
                if link.state in ("recovering", "abandoning"):
                    link.phase = "uncertain"
                    _save(
                        link,
                        "review",
                        "Command recovery could not be confirmed. Check the saved connection and WatchState command history before retrying recovery.",
                    )
                    continue
                if link.state == "submitting":
                    link.phase = "uncertain"
                    _save(
                        link,
                        "review",
                        "Command submission was not confirmed. Check WatchState command history before starting another copy; it will not be automatically resubmitted.",
                    )
                    continue
                if (
                    link.command_token
                    and link.state in ("importing", "exporting")
                    and isinstance(exc, WatchStateError)
                ):
                    if exc.code not in ("connection",) and not (
                        exc.status and exc.status >= 500
                    ):
                        link.phase = "uncertain"
                        _save(
                            link,
                            "review",
                            "The command's outcome could not be verified. Review WatchState's command history, then recover or close this operation.",
                        )
                        continue
                    _save(
                        link,
                        link.state,
                        str(exc)[:400]
                        + " Status checks will retry without starting another command.",
                    )
                    continue
                if link.command_token and link.state in ("importing", "exporting"):
                    link.phase = "failed"
                safe = (
                    str(exc)
                    if isinstance(exc, (ValueError, WatchStateError))
                    else "WatchState could not finish this operation. Check its connection and logs, then retry."
                )
                try:
                    _restore(api, link)
                except Exception:
                    safe = "WatchState could not restore the previous sync settings. Review the pair's import/export settings in WatchState before retrying."
                _save(link, "error", safe[:500])

        watchstate_discovery.process_pending(api)
