"""Discover existing WatchState pairs without creating accounts or starting sync.

The page queues local work with CSRF protection. The scheduler performs remote
reads and stores a short-lived status; refreshes do not reset a sync journal.
"""

import hashlib
import json
import math
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import MediaServer, User, WatchStateDiscovery, WatchStateLink
from app.services import watchstate
from app.services.watchstate_client import WatchStateError, _name, check_schedule
from app.services.watchstate_identity import (
    BackendAccount,
    _inspect,
    _same_account,
    list_plex_candidates,
)

ACTIVE = ("queued", "checking")


def _fingerprint(user):
    server = user.server
    values = watchstate._values()
    data = [
        user.id,
        user.username,
        user.email,
        user.token,
        user.server_id,
        server.server_type if server else None,
        values.get("url"),
        values.get("key"),
        values.get("enabled"),
    ]
    data.extend(
        (s.id, s.server_type, s.url, s.api_key)
        for s in MediaServer.query.filter(MediaServer.server_type.in_(("plex", "emby")))
        .order_by(MediaServer.id)
        .all()
    )
    # Importing a previously missing counterpart should invalidate the cache
    # immediately, without waiting five minutes or asking for another click.
    data.extend(
        (u.id, u.server_id, u.username, u.email, u.token)
        for u in User.query.join(MediaServer)
        .filter(MediaServer.server_type.in_(("plex", "emby")))
        .order_by(User.id)
        .all()
    )
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def status(user):
    cfg = watchstate.config()
    row = db.session.get(WatchStateDiscovery, user.id)
    configured = cfg["enabled"] and cfg["configured"]
    fresh = row is not None and row.fingerprint == _fingerprint(user)
    active = configured and fresh and row.state in ACTIVE
    lifetime = timedelta(minutes=1 if row and row.state == "error" else 5)
    needs_check = configured and (
        not fresh
        or (
            not active
            and (not row.checked_at or row.checked_at < watchstate.now() - lifetime)
        )
    )
    age = (watchstate.now() - row.requested_at).total_seconds() if fresh else 0
    message = row.message if fresh else "Looking for an existing watch-history match."
    if active and row.state == "queued" and age > 60:
        message = "Waiting for Wizarr's background worker. Make sure its scheduler is enabled."
    elif active and row.state == "checking" and age > 300:
        message = "The match check is taking longer than expected. Check the WatchState and media-server connections."
    return {
        "state": row.state if fresh else "unchecked",
        "message": message,
        "active": bool(active),
        "needs_check": bool(needs_check),
        "checked_at": row.checked_at if fresh else None,
        "retry_after": max(0, math.ceil(30 - age)) if fresh and not active else 0,
    }


def enqueue(user, *, force=False):
    cfg = watchstate.config()
    if not cfg["enabled"] or not cfg["configured"]:
        raise ValueError(
            "Enable and test WatchState in Settings before checking matches."
        )
    if not user.server or user.server.server_type not in ("plex", "emby"):
        raise ValueError("Select a Plex or Emby account.")
    info = status(user)
    row = db.session.get(WatchStateDiscovery, user.id)
    if row and (
        info["active"]
        or (
            not info["needs_check"]
            and (
                not force or row.requested_at > watchstate.now() - timedelta(seconds=30)
            )
        )
    ):
        return row
    values = {
        "state": "queued",
        "message": "Looking for an existing watch-history match…",
        "fingerprint": _fingerprint(user),
        "requested_at": watchstate.now(),
        "checked_at": None,
    }
    if row is None:
        row = WatchStateDiscovery(user_id=user.id, **values)
        db.session.add(row)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return db.session.get(WatchStateDiscovery, user.id)
    else:
        for key, value in values.items():
            setattr(row, key, value)
        db.session.commit()
    return row


def _source_account(user, api, configs):  # noqa: ARG001
    server = user.server
    uuid = api.server_uuid(server.server_type, server.url, server.api_key)
    if server.server_type == "emby":
        identifier = user.token
        if not identifier or identifier == "None":
            raise WatchStateError(
                "account",
                "This Emby account has no saved server user ID. Refresh its server's users first.",
            )
        rows = api.server_users(
            "emby", server.url, server.api_key, uuid, target_user=identifier
        )
        if len([row for row in rows if str(row.get("id", "")) == str(identifier)]) != 1:
            raise WatchStateError(
                "account",
                "This Emby account could not be verified on its server. Refresh the server's users first.",
            )
    else:
        saved = {
            link.plex_remote_id
            for link in WatchStateLink.query.filter_by(plex_user_id=user.id).all()
            if link.plex_remote_id and link.plex_server_uuid == uuid
        }
        rows = list_plex_candidates(user)
        if saved:
            matches = [row for row in rows if row["id"] in saved]
            if len(saved) != 1:
                matches = []
        else:
            username = (user.username or "").strip().casefold()
            email = (user.email or "").strip().casefold()
            matches = [
                row
                for row in rows
                if username
                and email
                and row["name"].strip().casefold() == username
                and row["email"].strip().casefold() == email
            ]
        if len(matches) != 1:
            raise WatchStateError(
                "ambiguous",
                "The exact Plex account could not be identified automatically. Select the account pair below and confirm the Plex user ID if needed.",
            )
        identifier = matches[0]["id"]
    return BackendAccount(server.server_type, uuid, str(identifier), server.url, "")


def _counterpart(api, backend):
    """Resolve an already configured remote ID into one exact imported account."""
    kind, uuid, remote_id = (
        backend.get("type"),
        str(backend.get("uuid", "")),
        str(backend.get("user", "")),
    )
    if (
        kind not in ("plex", "emby")
        or backend.get("uuid") in (None, "", "None")
        or backend.get("user") in (None, "", "None")
        or isinstance(backend.get("user"), bool)
    ):
        return None
    candidates = []
    for server in MediaServer.query.filter_by(server_type=kind).all():
        try:
            actual_uuid = api.server_uuid(kind, server.url, server.api_key)
        except WatchStateError:
            continue
        if actual_uuid != uuid:
            continue
        if kind == "emby":
            rows = api.server_users(
                kind, server.url, server.api_key, uuid, target_user=remote_id
            )
            if len([row for row in rows if str(row.get("id", "")) == remote_id]) != 1:
                continue
            candidates.extend(
                User.query.filter_by(server_id=server.id, token=remote_id).all()
            )
        else:
            profiles = list_plex_candidates(SimpleNamespace(server=server))
            profiles = [row for row in profiles if row["id"] == remote_id]
            if len(profiles) != 1:
                continue
            known = {
                link.plex_user_id
                for link in WatchStateLink.query.filter_by(
                    plex_remote_id=remote_id, plex_server_uuid=uuid
                ).all()
                if link.plex_user_id
            }
            users = User.query.filter_by(server_id=server.id).all()
            exact = [u for u in users if u.id in known]
            if exact:
                candidates.extend(exact)
            else:
                name = profiles[0]["name"].strip().casefold()
                email = profiles[0]["email"].strip().casefold()
                candidates.extend(
                    u
                    for u in users
                    if name
                    and email
                    and (u.username or "").strip().casefold() == name
                    and (u.email or "").strip().casefold() == email
                )
    if len(candidates) != 1:
        return None
    return candidates[0]


def _protected(link):
    return (
        link.state in watchstate.ACTIVE
        or link.phase == "uncertain"
        or bool(link.original_flags)
        or bool(link.command_token and link.phase in ("import", "export"))
    )


def _links(user):
    return WatchStateLink.query.filter(
        or_(
            WatchStateLink.plex_user_id == user.id,
            WatchStateLink.emby_user_id == user.id,
        )
    ).all()


def _record_pair(api, source, target, source_account, remote, match):
    plex, emby = (
        (source, target) if source_account.server_type == "plex" else (target, source)
    )
    link = WatchStateLink.query.filter_by(
        plex_user_id=plex.id, emby_user_id=emby.id
    ).first()
    if link and _protected(link):
        return link
    version = (link.state, link.updated_at) if link else None
    journaled = bool(link and link.command)
    pa = source_account if source_account.server_type == "plex" else remote
    ea = remote if source_account.server_type == "plex" else source_account
    config = api.identity(match.identity)
    current = _inspect({match.identity: config}, pa, ea)
    if (
        current.status != "matched"
        or current.plex_backend != match.plex_backend
        or current.emby_backend != match.emby_backend
    ):
        raise WatchStateError(
            "ambiguous",
            "The WatchState match changed during this check. Refresh the match before syncing.",
        )
    if link and (
        (link.plex_remote_id and link.plex_remote_id != pa.user_id)
        or (link.emby_remote_id and link.emby_remote_id != ea.user_id)
        or (link.plex_server_uuid and link.plex_server_uuid != pa.server_id)
        or (link.emby_server_uuid and link.emby_server_uuid != ea.server_id)
    ):
        raise WatchStateError(
            "ambiguous",
            "The saved account IDs differ from this match. Review the account pair before starting sync.",
        )
    values = {
        "identity": match.identity,
        "plex_backend": match.plex_backend,
        "emby_backend": match.emby_backend,
        "plex_remote_id": pa.user_id,
        "emby_remote_id": ea.user_id,
        "plex_server_uuid": pa.server_id,
        "emby_server_uuid": ea.server_id,
        "instance_url": watchstate.config()["url"],
        "updated_at": watchstate.now(),
    }
    two_way = all(
        config[name].get(direction, {}).get("enabled") is True
        for name in (match.plex_backend, match.emby_backend)
        for direction in ("import", "export")
    )
    values["mode"] = "two_way" if two_way else "map"
    if not journaled:
        if two_way:
            scheduled, message = check_schedule(
                api, match.identity, [match.plex_backend, match.emby_backend]
            )
            values.update(state="ready" if scheduled else "review", message=message)
        else:
            values.update(
                state="ready",
                message="Existing watch-history match found. Choose a one-time sync or keep both accounts in sync.",
            )
    if link is None:
        link = WatchStateLink(
            plex_user_id=plex.id, emby_user_id=emby.id, action="inspect", **values
        )
        db.session.add(link)
        db.session.flush()
    else:
        # A remote read must never overwrite a job queued while it was in flight.
        WatchStateLink.query.filter_by(
            id=link.id, state=version[0], updated_at=version[1]
        ).update(values, synchronize_session=False)
        db.session.refresh(link)
    return link


def _clear_stale(user, matched_ids):
    for link in _links(user):
        if link.id in matched_ids or _protected(link):
            continue
        values = {
            "identity": None,
            "plex_backend": None,
            "emby_backend": None,
            "updated_at": watchstate.now(),
        }
        if not link.command:
            values.update(
                state="review",
                message="This saved pair was not found in WatchState. Confirm the account pair before creating a match.",
            )
        WatchStateLink.query.filter_by(
            id=link.id, state=link.state, updated_at=link.updated_at
        ).update(values, synchronize_session=False)
        db.session.refresh(link)


def _discover(api, user):
    configs = {name: api.identity(name) for name in api.identities()}
    if any(
        not isinstance(config, dict)
        or any(not isinstance(v, dict) for v in config.values())
        for config in configs.values()
    ):
        raise WatchStateError(
            "response", "WatchState returned an invalid match configuration."
        )
    source = _source_account(user, api, configs)
    found = [
        (identity, name, config)
        for identity, config in configs.items()
        for name, backend in config.items()
        if _same_account(backend, source)
    ]
    if not found:
        _clear_stale(user, set())
        return (
            "missing",
            "No saved WatchState match was found. Select this person's account on the other server to create one.",
        )
    if len(found) != 1:
        return (
            "ambiguous",
            "This account appears more than once in WatchState. Review those matches before syncing.",
        )
    identity, _, config = found[0]
    other = "emby" if source.server_type == "plex" else "plex"
    targets = [
        (name, backend)
        for name, backend in config.items()
        if backend.get("type") == other
    ]
    if not targets:
        return (
            "missing",
            "WatchState has this account but no account on the other platform. Select that account below to complete the match.",
        )
    matches = []
    for name, backend in targets:
        _name(name)
        target = _counterpart(api, backend)
        if target is None:
            return (
                "ambiguous",
                "A WatchState match exists, but its other account is missing or ambiguous in Wizarr. Refresh the destination server's users and check again.",
            )
        remote = BackendAccount(
            other, str(backend["uuid"]), str(backend["user"]), target.server.url, ""
        )
        match = (
            _inspect(configs, source, remote)
            if source.server_type == "plex"
            else _inspect(configs, remote, source)
        )
        if match.status != "matched" or match.identity != identity:
            return (
                "ambiguous",
                match.message or "The existing WatchState match needs review.",
            )
        matches.append((target, remote, match))
    ids = {
        _record_pair(api, user, target, source, remote, match).id
        for target, remote, match in matches
    }
    _clear_stale(user, ids)
    return (
        "matched",
        "Existing WatchState match found automatically. No sync settings were changed.",
    )


def process_pending(api):
    row = (
        WatchStateDiscovery.query.filter(WatchStateDiscovery.state.in_(ACTIVE))
        .order_by(WatchStateDiscovery.requested_at)
        .first()
    )
    if not row:
        return
    user = row.user
    if not user or not user.server:
        db.session.delete(row)
        db.session.commit()
        return
    fingerprint = row.fingerprint
    generation = row.requested_at
    user_id = row.user_id
    if fingerprint != _fingerprint(user):
        row.state, row.message, row.checked_at = (
            "error",
            "The account or connection changed. Check the match again.",
            watchstate.now(),
        )
        db.session.commit()
        return
    row.state = "checking"
    db.session.commit()
    try:
        state, message = _discover(api, user)
        if state in ("missing", "ambiguous"):
            _clear_stale(user, set())
        # Concurrent account/config edits invalidate results before they are saved.
        db.session.flush()
        db.session.expire_all()
        if fingerprint != _fingerprint(user):
            db.session.rollback()
            return
        row.state, row.message, row.checked_at = state, message, watchstate.now()
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        row = db.session.get(WatchStateDiscovery, user_id)
        if (
            row is None
            or row.fingerprint != fingerprint
            or row.requested_at != generation
        ):
            return
        row.state = (
            "ambiguous"
            if isinstance(exc, WatchStateError) and exc.code == "ambiguous"
            else "error"
        )
        row.message = (
            str(exc)
            if isinstance(exc, WatchStateError)
            else "The watch-history match could not be checked. Test the WatchState connection and try again."
        )
        if row.state == "ambiguous":
            _clear_stale(user, set())
        row.checked_at = watchstate.now()
        db.session.commit()


def connection_failed():
    for row in WatchStateDiscovery.query.filter(
        WatchStateDiscovery.state.in_(ACTIVE)
    ).all():
        row.state = "error"
        row.message = "WatchState is unavailable or its version is unsupported. Test the saved connection in Settings, then check again."
        row.checked_at = watchstate.now()
    db.session.commit()
