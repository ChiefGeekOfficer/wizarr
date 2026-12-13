"""Per-person reconciliation for native Plex, Emby and Jellyfin playback state."""

import hashlib
import json
import os
from contextlib import ExitStack
from datetime import timedelta
from time import monotonic

from sqlalchemy import case, func, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db, scheduler_disabled_by_env
from app.models import User
from app.native_models import NativeMigrationJob, utcnow
from app.playback_models import PlaybackChange, PlaybackGroup, revision
from app.services import audit
from app.services.identity_linking import EXPLICIT_LINK_SOURCES
from app.services.native_matching import fingerprint, keys, protected
from app.services.native_media_state import safe_error_message
from app.services.playback_adapters import open_account

_AUTO_LIMIT = 100
_LEASE = timedelta(minutes=10)


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _validate(users):
    if len(users) not in (2, 3) or any(u is None or not u.server for u in users):
        raise ValueError("Select two or three existing media accounts.")
    platforms = {u.server.server_type for u in users}
    if len(platforms) != len(users) or not platforms <= {"plex", "emby", "jellyfin"}:
        raise ValueError("Select one account per platform.")
    if not users[0].identity_id or any(
        u.identity_id != users[0].identity_id
        or u.identity_link_source not in EXPLICIT_LINK_SOURCES
        for u in users
    ):
        raise ValueError("Explicitly link the selected accounts to one person first.")
    now = utcnow()
    if any(
        u.is_admin is not False
        or u.is_disabled
        or not u.remote_user_id
        or (u.expires and u.expires.replace(tzinfo=None) <= now)
        for u in users
    ):
        raise ValueError(
            "Use active non-admin accounts with a verified remote user ID."
        )
    return _digest(
        [
            [
                u.id,
                u.identity_id,
                u.server_id,
                u.server.server_type,
                u.server.url,
                u.remote_user_id,
                u.remote_server_id,
            ]
            for u in users
        ]
    )


def members(group):
    users = [db.session.get(User, uid) for uid in group.user_ids]
    if _validate(users) != group.binding or users[0].identity_id != group.identity_id:
        raise ValueError(
            "Account bindings changed. Review and recreate this sync group."
        )
    return users


def create_group(users, *, sync_resume=False, sync_unwatched=False, interval_minutes=5):
    if type(interval_minutes) is not int or not 5 <= interval_minutes <= 1440:
        raise ValueError("Set the interval between 5 and 1440 minutes.")
    binding = _validate(users)
    group = PlaybackGroup(
        identity_id=users[0].identity_id,
        user_ids=[u.id for u in users],
        binding=binding,
        sync_resume=sync_resume,
        sync_unwatched=sync_unwatched,
        interval_minutes=interval_minutes,
    )
    try:
        db.session.add(group)
        audit.record("Playback", "Sync created", users, staged=True)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ValueError("This person already has a sync group.") from None
    return group


def _update(group, **values):
    """Reject duplicate submissions if another request or worker has won."""
    if values.get("status") == "queued":
        # For queued jobs next_run records enqueue time, preserving creation
        # time on established groups. A new group defaults to created_at.
        values["next_run"] = utcnow()
    won = PlaybackGroup.query.filter_by(
        id=group.id, revision=group.revision, status=group.status
    ).update(dict(values, revision=revision()), synchronize_session=False)
    if not won:
        db.session.rollback()
        raise ValueError("This group changed. Refresh before continuing.")
    db.session.commit()


def _available(group):
    if group.status in ("queued", "running"):
        raise ValueError("A job is already queued or running.")
    members(group)


def queue_preview(group):
    _available(group)
    if group.user_paused:
        raise ValueError("The user has paused sync.")
    _update(
        group,
        task="preview",
        status="queued",
        enabled=False,
        approved=False,
        next_run=None,
        message="Preview queued.",
        preview=[],
        counts={},
        signature=None,
    )


def approve(group, revision):
    _available(group)
    if (
        group.user_paused
        or group.status != "preview"
        or not group.signature
        or revision != group.revision
    ):
        raise ValueError(
            "Resume access and review the current preview before applying."
        )
    _update(group, status="queued", task="apply", message="Checking approved changes.")


def set_enabled(group, enabled):
    if enabled:
        _available(group)
        if (
            not group.approved
            or group.user_paused
            or group.status not in ("idle", "error")
        ):
            raise ValueError("Complete an approved sync and resume access first.")
    _update(group, enabled=enabled, next_run=utcnow() if enabled else None)


def set_paused(group, paused):
    members(group)
    if group.status in ("queued", "running") and group.task != "auto":
        raise ValueError("Wait until the current job finishes.")
    _update(
        group,
        user_paused=paused,
        next_run=utcnow() if group.enabled and not paused else None,
    )


def request_sync(group):
    _available(group)
    if (
        not group.enabled
        or not group.approved
        or group.user_paused
        or group.status != "idle"
    ):
        raise ValueError("An enabled, unpaused sync group is required.")
    _update(group, next_run=utcnow())


def rollback(group, change_id):
    _available(group)
    change = PlaybackChange.query.filter_by(
        id=change_id, group_id=group.id, status="verified", reversible=True
    ).first()
    if not change or group.user_paused:
        raise ValueError("This change cannot be undone.")
    _update(
        group,
        task="rollback",
        rollback_id=change.id,
        status="queued",
        approved=False,
        enabled=False,
        next_run=None,
        message="Checking the previous state before undoing.",
    )


def cancel_queued(group):
    """Cancel before claim only. A worker racing this request must win or lose atomically."""
    if group.status != "queued":
        raise ValueError("This job is no longer queued. Refresh to see its progress.")
    _update(
        group,
        status="idle",
        task="preview",
        signature=None,
        preview=[],
        counts={},
        enabled=False,
        approved=False,
        rollback_id=None,
        next_run=None,
        message="Queued job cancelled. Prepare a new preview when ready.",
    )


def remove_group(group):
    if group.status in ("running", "queued"):
        raise ValueError("Wait until the current job finishes.")
    removed = PlaybackGroup.query.filter_by(
        id=group.id, status=group.status, revision=group.revision
    ).delete(synchronize_session=False)
    if not removed:
        db.session.rollback()
        raise ValueError("This group changed. Refresh before continuing.")
    db.session.commit()


def _due(now):
    g = PlaybackGroup
    return or_(
        g.status == "queued",
        (g.status == "running") & or_(g.lease_until.is_(None), g.lease_until <= now),
        g.status.in_(("idle", "error"))
        & g.enabled
        & g.approved
        & ~g.user_paused
        & (g.next_run <= now),
    )


def _queue(now):
    g = PlaybackGroup
    return (
        db.session.query(g.id, g.identity_id)
        .filter(_due(now))
        .order_by(
            case((g.status == "queued", 0), (g.status == "running", 1), else_=2),
            func.coalesce(g.next_run, g.created_at),
            g.id,
        )
    )


def due_ids():
    return [row.id for row in _queue(utcnow())]


def migration_blockers():
    from app.services.native_migration import ACTIVE

    return {
        row.identity_id
        for row in db.session.query(NativeMigrationJob.identity_id)
        .filter(NativeMigrationJob.state.in_((*ACTIVE, "rechecking")))
        .distinct()
    }


def _scheduler_issue():
    from app.background import is_background_leader
    from app.extensions import scheduler

    if scheduler_disabled_by_env():
        return "Scheduling is disabled. Remove WIZARR_DISABLE_SCHEDULER and restart Wizarr."
    if os.getenv("FLASK_SKIP_SCHEDULER") == "true":
        return "Background tasks are disabled. Remove FLASK_SKIP_SCHEDULER and restart Wizarr."
    # Other web processes have no local scheduler by design.
    if is_background_leader() and not scheduler.running:
        return "The background scheduler did not start. Check Wizarr’s startup logs."
    return None


def queue_info(groups):
    """Batch diagnostics using the same ordering and exclusions as the worker."""
    now = utcnow()
    active = [
        g
        for g in groups
        if g.status in ("queued", "running")
        or (
            g.enabled
            and g.approved
            and not g.user_paused
            and g.next_run
            and g.next_run <= now
        )
    ]
    if not active:
        return {}
    disabled = _scheduler_issue()
    blocked = migration_blockers()
    ordered = [row.id for row in _queue(now) if row.identity_id not in blocked]
    positions = {gid: i for i, gid in enumerate(ordered, 1)}
    info = {}
    for group in active:
        queued = group.status == "queued"
        running = group.status == "running"
        since = group.next_run or (group.created_at if queued else None)
        elapsed = max(0, int((now - since).total_seconds())) if since else None
        position = positions.get(group.id)
        if disabled:
            state, message = "disabled", disabled
        elif running and group.lease_until and group.lease_until > now:
            state, message = "running", group.message
        elif group.identity_id in blocked:
            state, message = (
                "blocked",
                "Waiting for this person’s watch history copy to finish.",
            )
        elif running:
            state, message = (
                "recovering",
                "An interrupted check needs recovery. The worker will verify the journal before continuing.",
            )
        elif elapsed is not None and elapsed >= 60:
            state, message = (
                "delayed",
                "Waiting longer than usual. Check for other active jobs and review the background worker logs.",
            )
        else:
            state, message = (
                "waiting",
                "Waiting for the next available background worker.",
            )
        info[group.id] = {
            "state": state,
            "message": message,
            "elapsed": elapsed,
            "position": position,
            "cancellable": queued,
        }
    return info


def _components(snapshots):
    """Provider-connected components. A duplicate or contradictory ID blocks the whole match."""
    rows, index = {}, {}
    for uid, items in snapshots.items():
        for item in items:
            key = (uid, item["id"])
            if key in rows:
                raise _Blocked(
                    "A server returned duplicate item IDs. Refresh its library."
                )
            rows[key] = item
            for identity in keys(item):
                index.setdefault(identity, []).append(key)
    while rows:
        key, item = rows.popitem()
        component = [(key[0], item)]
        for _, row in component:
            for identity in keys(row):
                for other in index.pop(identity, []):
                    candidate = rows.pop(other, None)
                    if candidate:
                        component.append((other[0], candidate))
        yield sorted(component, key=lambda pair: pair[0])


def _compatible(component):
    if len(component) < 2 or len({uid for uid, _ in component}) != len(component):
        return False
    evidence = {}
    shared = None
    runtimes = []
    for _, row in component:
        if protected(row):
            return False
        ids = keys(row)
        shared = ids if shared is None else shared & ids
        observations = list(ids)
        if row["kind"] == "episode":
            observations.extend(
                ("series", k, v) for k, v in row["series_providers"].items()
            )
            observations.extend(
                ("episode", k, row[k])
                for k in ("season", "episode")
                if row[k] is not None
            )
        for kind, provider, value in observations:
            if evidence.setdefault((kind, provider), value) != value:
                return False
        if row["duration_ms"]:
            runtimes.append(row["duration_ms"])
    return bool(shared) and (
        not runtimes or max(runtimes) - min(runtimes) <= min(runtimes) * 0.02
    )


def _media_key(row):
    return _digest([row["id"], fingerprint(row), row["duration_ms"]])


def _state(row):
    return row["watched"], row["progress_ms"]


def _observed(row):
    return {k: row[k] for k in ("watched", "progress_ms", "last_played")}


def _label(state):
    watched, ms = state
    if ms:
        return f"resume at {ms // 3600000}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}"
    return "watched" if watched else "unwatched"


def _decide(states, previous, sync_unwatched, sync_resume):
    """Only a single unambiguous change relative to the last convergence may win."""
    if len(states) == 1:
        return "same", next(iter(states))
    if any(watched and position for watched, position in states):
        return "deferred", "A partial rewatch needs review."
    if not sync_resume and any(ms for _, ms in states):
        return "deferred", "Existing playback progress was preserved."
    # A new match has no baseline. Only merge completion into untouched
    # accounts or copy a single unambiguous positive resume position.
    base = tuple(previous[:2]) if previous else (False, 0)
    changed = states - {base}
    if len(changed) != 1:
        return (
            "conflict",
            "Different changes detected. Align the item on the servers first.",
        )
    desired = next(iter(changed))
    if base[0] and not desired[0] and (not sync_unwatched or desired[1]):
        return "conflict", "A watched reset needs review."
    if base[1] and desired == (False, 0):
        return "conflict", "Clearing an existing resume position needs review."
    return "pending", desired


def _remember(baseline, key, rows):
    # The neutral state and a new item use the same non-destructive merge.
    # Persist timestamps only as evidence a baseline peer was also played.
    state = _state(next(iter(rows.values())))
    if state == (False, 0):
        baseline.pop(key, None)
    else:
        baseline[key] = [*state, *(row["last_played"] for row in rows.values())]


def _scan_progress(gid, token, message):
    """Publish without committing the ORM session holding live server credentials."""
    now = utcnow()
    g = PlaybackGroup
    with db.engine.begin() as connection:
        result = connection.execute(
            db.update(g)
            .where(
                g.id == gid,
                g.lease == token,
                g.lease_until > now,
                ~g.user_paused,
                or_(g.task != "auto", g.enabled),
            )
            .values(message=message, lease_until=now + _LEASE)
        )
        if result.rowcount != 1:
            raise _Blocked("Playback scan stopped. No further changes were made.")


def _scan_library(account, gid, token, label):
    started = monotonic()

    def report(count):
        nonlocal started
        if monotonic() - started >= 10:
            _scan_progress(gid, token, f"{label} · {count:,} items read")
            started = monotonic()

    _scan_progress(gid, token, label)
    account.report_progress = report
    try:
        return account.snapshot()
    finally:
        account.report_progress = None


def _plan(group, accounts, names, token):
    snapshots = {}
    for idx, (uid, account) in enumerate(accounts.items(), 1):
        label = f"Reading {names[uid][:100]} (server {idx} of {len(accounts)})"
        snapshots[uid] = _scan_library(account, group.id, token, label)
    total = sum(len(items) for items in snapshots.values())
    _scan_progress(
        group.id, token, f"Matching {total:,} items across {len(accounts)} servers."
    )
    baseline = group.baseline.copy()
    counts = dict.fromkeys(
        ("matched", "pending", "conflict", "skipped", "verified", "deferred"), 0
    )
    changes, display, other = [], [], []
    for component in _components(snapshots):
        title = component[0][1]["title"] or "Untitled"
        if len(component) != len(accounts) or not _compatible(component):
            counts["skipped"] += 1
            continue
        counts["matched"] += 1
        rows = dict(component)
        key = _digest([[uid, _media_key(row)] for uid, row in component])
        if any(row["playing"] for row in rows.values()):
            state, info = "deferred", "Active playback detected."
        else:
            state, info = _decide(
                {_state(row) for row in rows.values()},
                baseline.get(key),
                group.sync_unwatched,
                group.sync_resume,
            )
        if state == "same":
            _remember(baseline, key, rows)
            continue
        if (
            state == "pending"
            and info[1]
            and any(
                not accounts[uid].supports_resume
                or info[1] >= (row["duration_ms"] or 0)
                for uid, row in component
            )
        ):
            state, info = "deferred", "Resume position or runtime cannot be verified."
        if state == "pending" and key in baseline:
            times = baseline[key][2:]
            if any(
                _state(row) != info and row["last_played"] != previous
                for row, previous in zip(rows.values(), times, strict=True)
            ):
                state, info = (
                    "conflict",
                    "Another server also recorded playback. Review this item.",
                )
        if state != "pending":
            counts[state] += 1
            if len(other) < 100:
                other.append(
                    {"title": title, "state": state, "message": info, "changes": []}
                )
            continue
        targets = [uid for uid, row in component if _state(row) != info]
        source = next(uid for uid, row in component if _state(row) == info)
        counts["pending"] += len(targets)
        changes.append((key, rows, targets, info))
        display.append(
            {
                "title": title,
                "state": "pending",
                "message": f"From {names[source]}",
                "changes": [
                    f"{names[uid]}: {_label(_state(rows[uid]))} → {_label(info)}"
                    for uid in targets
                ],
            }
        )
    changes.sort(key=lambda c: c[0])
    signature = _digest(
        [
            [
                key,
                [(uid, _observed(row)) for uid, row in rows.items()],
                targets,
                desired,
            ]
            for key, rows, targets, desired in changes
        ]
    )
    return counts, display + other, changes, signature, baseline


class _Blocked(Exception):
    """Fixed diagnostics, safe to display without leaking remote error text."""


class _LostLease(Exception):
    pass


def _guard(gid, token, *, writing=False):
    # Always re-read configuration before a remote mutation. Queue settings
    # and pauses are editable by other requests while a snapshot is loading.
    db.session.expire_all()
    group = db.session.get(PlaybackGroup, gid)
    if not group or group.lease != token or group.lease_until <= utcnow():
        raise _LostLease
    if writing:
        if group.user_paused or (group.task == "auto" and not group.enabled):
            raise _Blocked("Sync paused. No additional items were changed.")
        try:
            members(group)
        except ValueError as exc:
            raise _Blocked(str(exc)) from None
    return group


def _save(gid, token, **fields):
    won = (
        PlaybackGroup.query.filter_by(id=gid, lease=token)
        .filter(PlaybackGroup.lease_until > utcnow())
        .update(fields, synchronize_session=False)
    )
    if not won:
        db.session.rollback()
        raise _LostLease
    db.session.commit()


def _finish(gid, token, status, message, **fields):
    group = _guard(gid, token)
    # Skip routine empty polls to keep meaningful activity visible.
    if (
        status != "idle"
        or group.task != "auto"
        or fields.get("counts", {}).get("verified")
    ):
        accounts = User.query.filter(User.id.in_(group.user_ids)).all()
        audit.record(
            "Playback",
            {"preview": "Preview ready", "error": "Sync failed"}.get(
                status, "Change undone" if group.task == "rollback" else "Sync complete"
            ),
            accounts,
            actor="System",
            outcome="Failed" if status == "error" else "Success",
            reference=f"Sync #{gid}",
            staged=True,
        )
    automatic = fields.get("enabled", group.enabled) and not group.user_paused
    _save(
        gid,
        token,
        status=status,
        message=message,
        revision=revision(),
        lease=None,
        lease_until=None,
        next_run=utcnow() + timedelta(minutes=group.interval_minutes)
        if automatic
        else None,
        **fields,
    )


def _apply(gid, token, accounts, changes, counts, baseline):
    for key, rows, targets, desired in changes:
        for uid in targets:
            # Re-read every participant, including a previously written peer
            # in a three-way fan-out. Never rely on stale source playback.
            for peer, expected in rows.items():
                fresh = accounts[peer].item_state(expected["id"])
                if (
                    fresh["playing"]
                    or _media_key(fresh) != _media_key(expected)
                    or _observed(fresh) != _observed(expected)
                ):
                    raise _Blocked("Playback changed while syncing. Run a new preview.")
            row = rows[uid]
            _guard(gid, token, writing=True)
            change = PlaybackChange(
                group_id=gid,
                user_id=uid,
                item_id=row["id"],
                title=row["title"],
                media_key=_media_key(row),
                before=_observed(row),
                after={"watched": desired[0], "progress_ms": desired[1]},
            )
            db.session.add(change)
            _save(gid, token, lease_until=utcnow() + _LEASE)
            _guard(gid, token, writing=True)
            result = accounts[uid].apply(row, *desired)
            if (
                _media_key(result) != _media_key(row)
                or result["playing"]
                or _state(result) != desired
            ):
                raise _Blocked("A server could not confirm a playback update.")
            rows[uid] = result
            change.after = _observed(result)
            change.status = "verified"
            # A previously partial watch cannot safely be restored by toggling
            # watched, and clearing progress is not supported on all servers.
            change.reversible = bool(row["progress_ms"]) == bool(desired[1])
            counts["verified"] += 1
            _save(
                gid,
                token,
                counts=counts,
                lease_until=utcnow() + _LEASE,
                message=f"Verified {counts['verified']:,} of {counts['pending']:,} playback changes.",
            )
        _remember(baseline, key, rows)


def _undo(group, token, accounts):
    gid = group.id
    change = db.session.get(PlaybackChange, group.rollback_id)
    if (
        not change
        or change.group_id != gid
        or not change.reversible
        or change.status != "verified"
    ):
        raise _Blocked("The selected update cannot be undone.")
    account = accounts[change.user_id]
    current = account.item_state(change.item_id)
    if (
        current["playing"]
        or _media_key(current) != change.media_key
        or _observed(current) != change.after
        or PlaybackChange.query.filter_by(
            group_id=gid, user_id=change.user_id, item_id=change.item_id
        )
        .filter(PlaybackChange.id > change.id)
        .first()
    ):
        raise _Blocked("Playback changed after this update. Undo was cancelled.")
    _guard(gid, token, writing=True)
    change.status = "writing"
    change.reversible = False
    _save(gid, token, lease_until=utcnow() + _LEASE)
    _guard(gid, token, writing=True)
    account.apply(current, *_state(change.before))
    change.status = "reverted"
    _save(gid, token, rollback_id=None)
    _finish(
        gid,
        token,
        "idle",
        "Change undone. Review a new preview before restarting automatic sync.",
    )


def _run(group, token):
    gid = group.id
    try:
        users = members(group)
    except ValueError as exc:
        raise _Blocked(str(exc)) from None
    with ExitStack() as stack:
        accounts = {u.id: stack.enter_context(open_account(u)) for u in users}
        refs = {str(uid): a.ref for uid, a in accounts.items()}
        if group.refs and refs != group.refs:
            raise _Blocked(
                "Server account identifiers changed. Recreate the group after review."
            )
        if group.task == "rollback":
            _scan_progress(
                gid, token, "Verifying the previously updated item before undoing."
            )
            _undo(group, token, accounts)
            return
        names = {u.id: u.server.name for u in users}
        counts, display, changes, signature, baseline = _plan(
            group, accounts, names, token
        )
        group = _guard(gid, token)
        if group.task == "auto":
            _guard(gid, token, writing=True)
        manual = group.task == "apply"
        if (
            group.task == "preview"
            or (manual and group.signature != signature)
            or (group.task == "auto" and counts["pending"] > _AUTO_LIMIT)
        ):
            message = {
                "preview": "Preview ready. Nothing has been changed.",
                "apply": "Playback changed since review. Check the new preview.",
                "auto": "Large update paused. Review the new preview.",
            }[group.task]
            _finish(
                gid,
                token,
                "preview",
                message,
                counts=counts,
                preview=display,
                signature=signature,
                refs=refs,
                approved=False,
                enabled=False,
            )
            return
        if not group.refs or not (manual or (group.task == "auto" and group.approved)):
            raise _Blocked("A new preview is required.")
        _guard(gid, token, writing=True)
        _save(
            gid,
            token,
            counts=counts,
            preview=display,
            lease_until=utcnow() + _LEASE,
            message=f"Verifying {counts['pending']:,} playback changes.",
        )
        _apply(gid, token, accounts, changes, counts, baseline)
        counts["pending"] = 0
        review = counts["conflict"] + counts["deferred"]
        message = (
            "Sync complete."
            if not review
            else f"Sync complete. {review} item(s) deferred or needing review."
        )
        _finish(
            gid,
            token,
            "idle",
            message,
            approved=True,
            baseline=baseline,
            signature=None,
            preview=[entry for entry in display if entry["state"] != "pending"],
            last_success=utcnow(),
            counts=counts,
        )


def _uncertain(gid):
    return PlaybackChange.query.filter_by(group_id=gid, status="writing").update(
        {"status": "uncertain", "reversible": False}, synchronize_session=False
    )


def process_group(group_id):
    """Claim one due job. Never blindly replay an interrupted write."""
    now = utcnow()
    token = revision()
    g = PlaybackGroup
    won = g.query.filter(g.id == group_id, _due(now)).update(
        {
            # Never blindly replay an abandoned fan-out. A stale job without
            # an outstanding journal entry can safely generate a fresh preview.
            g.task: case(
                (g.status == "running", "preview"),
                (g.status.in_(("idle", "error")), "auto"),
                else_=g.task,
            ),
            g.counts: {},
            g.status: "running",
            g.next_run: now,
            g.message: "Checking playback on all accounts.",
            g.lease: token,
            g.lease_until: now + _LEASE,
        },
        synchronize_session=False,
    )
    if not won:
        db.session.rollback()
        return
    db.session.commit()
    try:
        try:
            group = _guard(group_id, token)
            if _uncertain(group_id):
                _finish(
                    group_id,
                    token,
                    "error",
                    "An interrupted write needs review. Prepare a new preview.",
                    enabled=False,
                    approved=False,
                )
                return
            db.session.commit()
            _run(group, token)
        except Exception as exc:
            db.session.rollback()
            if isinstance(exc, _LostLease):
                return
            group = _guard(group_id, token)
            if _uncertain(group_id):
                _finish(
                    group_id,
                    token,
                    "error",
                    "An update could not be verified. Review a new preview.",
                    enabled=False,
                    approved=False,
                )
            else:
                message = (
                    str(exc) if isinstance(exc, _Blocked) else safe_error_message(exc)
                )
                if group.counts.get("verified"):
                    # A later peer failed. The previous baseline no longer
                    # represents every write; require review before restarting.
                    _finish(
                        group_id,
                        token,
                        "error",
                        message + " Review partial changes before continuing.",
                        enabled=False,
                        approved=False,
                    )
                else:
                    _finish(group_id, token, "error", message)
    except _LostLease:
        db.session.rollback()
