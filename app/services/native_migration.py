"""Previewed, one-way watched-state copies. No authentication or WatchState dependency."""

import hashlib
import json
import uuid
from contextlib import ExitStack, suppress
from datetime import timedelta

from flask import current_app
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.native_models import NativeMigrationItem, NativeMigrationJob, utcnow
from app.services.identity_linking import canonical_remote_id
from app.services.native_matching import fingerprint, plan, protected
from app.services.native_media_state import (
    NativeStateError,
    open_account,
    safe_error_message,
)

ACTIVE = ("preparing", "queued", "applying")
EXPLICIT = ("manual", "invitation")
LABELS = {
    "pending": "Ready to copy",
    "verified": "Updated and verified",
    "already": "Already watched",
    "unmatched": "No exact media match",
    "ambiguous": "Ambiguous match",
    "unsupported": "Edition or version needs review",
    "progress": "Playback progress preserved",
    "stale": "Changed since preview",
    "failed": "Could not check item",
    "writing": "Checking interrupted update",
    "uncertain": "Update needs verification",
}


def pair(source, target):
    if not source or not target or not source.server or not target.server:
        raise ValueError("Both server accounts must still exist.")
    if source.server.server_type != "plex" or target.server.server_type not in (
        "emby",
        "jellyfin",
    ):
        raise ValueError("Choose a Plex source and an Emby or Jellyfin target.")
    if source.is_disabled or target.is_disabled:
        raise ValueError("Enable both server accounts before preparing a migration.")
    # For both destinations the token column is the local server's user ID.
    # A stale binding must never direct writes to a different account.
    platform = target.server.server_type
    if target.remote_user_id and canonical_remote_id(
        target.token, platform
    ) != canonical_remote_id(target.remote_user_id, platform):
        raise ValueError(
            "The destination account ID changed. Refresh and review its binding."
        )
    if (
        not source.identity_id
        or source.identity_id != target.identity_id
        or any(u.identity_link_source not in EXPLICIT for u in (source, target))
    ):
        raise ValueError(
            "Confirm these accounts belong to the same person before preparing a migration."
        )


def _open(stack, user):
    adapter = open_account(user)
    stack.callback(adapter.close)
    ref = adapter.ref
    if (
        not isinstance(ref, dict)
        or set(ref) != {"server_id", "user_id"}
        or any(not isinstance(v, str) or not v for v in ref.values())
    ):
        raise ValueError("The exact server account could not be verified.")
    if user.remote_server_id and user.remote_server_id != ref["server_id"]:
        raise ValueError(
            "This account belongs to a different server installation. Refresh and review its binding."
        )
    return adapter


def _configuration(user):
    return hashlib.sha256(
        json.dumps(
            [user.server_id, user.server.server_type, user.server.url],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def queue_preview(source, target):
    pair(source, target)
    with ExitStack() as stack:
        src = _open(stack, source)
        dst = _open(stack, target)
        key = hashlib.sha256(json.dumps(dst.ref, sort_keys=True).encode()).hexdigest()
        current = NativeMigrationJob.query.filter_by(active_key=key).first()
        if current:
            if (
                current.source_user_id != source.id
                or current.target_user_id != target.id
            ):
                raise ValueError(
                    "This target account already has an unfinished migration. Review that job first."
                )
            return current
        # An explicit admin association and exact account probe authorize the
        # first immutable server binding for older Emby/Jellyfin accounts.
        source.remote_server_id = src.ref["server_id"]
        target.remote_server_id = dst.ref["server_id"]
        job = NativeMigrationJob(
            source_user_id=source.id,
            target_user_id=target.id,
            identity_id=source.identity_id,
            source_ref=dict(src.ref),
            target_ref=dict(dst.ref),
            source_config=_configuration(source),
            target_config=_configuration(target),
            active_key=key,
            state="preparing",
            message="Reading both libraries to prepare a preview. No watched states have been changed.",
        )
        db.session.add(job)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            raise ValueError(
                "A migration for this target account was just started. Reload the page."
            ) from None
        return job


def approve(job):
    pair(job.source_user, job.target_user)
    if (
        job.state != "preview"
        or not job.preview_at
        or utcnow() - job.preview_at > timedelta(hours=24)
    ):
        raise ValueError("Prepare a fresh preview before copying watched states.")
    changed = NativeMigrationJob.query.filter_by(id=job.id, state="preview").update(
        {
            "state": "queued",
            "message": "Copy queued. Each change will be checked against the preview.",
            "updated_at": utcnow(),
        }
    )
    db.session.commit()
    if changed != 1:
        raise ValueError("This preview has changed. Reload its current status.")


def resume_reason(job):
    """Return an actionable local eligibility error; never probe or write remotely."""
    now = utcnow()
    if job.state != "review":
        return "Only a paused copy needing review can be resumed."
    if not job.preview_at or now - job.preview_at > timedelta(hours=24):
        return "This preview is older than 24 hours. Close this result and prepare a fresh preview."
    if not job.active_key:
        return "This migration no longer reserves its target. Prepare a fresh preview."
    if job.lease and (not job.lease_until or job.lease_until > now):
        return "Wait for the current worker to stop before resuming."
    try:
        _validate_bindings(job)
    except ValueError as exc:
        return str(exc)
    counts = summary(job)
    if counts["writing"] or counts["uncertain"]:
        return "Verify interrupted updates before resuming the remaining copy."
    if not counts["pending"]:
        return "There are no remaining eligible items to copy."
    return None


def resume(job):
    """Explicitly queue only the untouched portion of a still-valid preview."""
    db.session.expire_all()
    db.session.refresh(job)
    if reason := resume_reason(job):
        raise ValueError(reason)
    now = utcnow()
    unresolved = db.exists().where(
        NativeMigrationItem.job_id == job.id,
        NativeMigrationItem.state.in_(("writing", "uncertain")),
    )
    pending = db.exists().where(
        NativeMigrationItem.job_id == job.id,
        NativeMigrationItem.state == "pending",
    )
    changed = NativeMigrationJob.query.filter(
        NativeMigrationJob.id == job.id,
        NativeMigrationJob.state == "review",
        NativeMigrationJob.updated_at == job.updated_at,
        NativeMigrationJob.source_user_id == job.source_user_id,
        NativeMigrationJob.target_user_id == job.target_user_id,
        NativeMigrationJob.identity_id == job.identity_id,
        NativeMigrationJob.source_config == job.source_config,
        NativeMigrationJob.target_config == job.target_config,
        NativeMigrationJob.source_ref == job.source_ref,
        NativeMigrationJob.target_ref == job.target_ref,
        NativeMigrationJob.active_key == job.active_key,
        NativeMigrationJob.preview_at >= now - timedelta(hours=24),
        or_(NativeMigrationJob.lease.is_(None), NativeMigrationJob.lease_until <= now),
        ~unresolved,
        pending,
    ).update(
        {
            "state": "queued",
            "lease": None,
            "lease_until": None,
            "message": "Remaining copy queued. Verified items stay saved; only untouched eligible items will be checked and copied.",
            "updated_at": now,
        },
        synchronize_session=False,
    )
    db.session.commit()
    if changed != 1:
        raise ValueError(
            "This migration changed. Reload its current status before resuming."
        )


def discard(job):
    now = utcnow()
    if job.state not in ("preview", "blocked", "review") or (
        job.lease and (not job.lease_until or job.lease_until > now)
    ):
        raise ValueError("Wait for this migration to stop before closing its preview.")
    if NativeMigrationItem.query.filter(
        NativeMigrationItem.job_id == job.id,
        NativeMigrationItem.state.in_(("writing", "uncertain")),
    ).count():
        raise ValueError(
            "An uncertain write must be verified before this target can be released."
        )
    unresolved = db.exists().where(
        NativeMigrationItem.job_id == job.id,
        NativeMigrationItem.state.in_(("writing", "uncertain")),
    )
    changed = NativeMigrationJob.query.filter(
        NativeMigrationJob.id == job.id,
        NativeMigrationJob.state == job.state,
        or_(
            NativeMigrationJob.lease.is_(None),
            NativeMigrationJob.lease_until <= now,
        ),
        ~unresolved,
    ).update(
        {
            "state": "discarded",
            "active_key": None,
            "lease": None,
            "lease_until": None,
            "updated_at": now,
        },
        synchronize_session=False,
    )
    db.session.commit()
    if changed != 1:
        raise ValueError(
            "This migration changed. Reload its current status before closing it."
        )


def recheck(job):
    """Only verify uncertain writes; never retry a remote mutation here."""
    if job.state != "review":
        raise ValueError("Only a result needing review can be checked again.")
    changed = NativeMigrationJob.query.filter_by(id=job.id, state="review").update(
        {"state": "rechecking", "recheck_cursor": 0, "updated_at": utcnow()}
    )
    db.session.commit()
    if not changed:
        raise ValueError("This job changed. Reload the page.")


def _own(job, token):
    db.session.expire_all()
    current = db.session.get(NativeMigrationJob, job.id)
    if (
        current is None
        or current.lease != token
        or not current.lease_until
        or current.lease_until <= utcnow()
    ):
        raise ValueError(
            "The job lease expired. Saved write intentions will be checked before any further changes."
        )
    _validate_bindings(current)


def _validate_bindings(job):
    pair(job.source_user, job.target_user)
    if job.source_user.identity_id != job.identity_id:
        raise ValueError("The person association changed. Review this migration.")
    for user, ref, config_hash in (
        (job.source_user, job.source_ref, job.source_config),
        (job.target_user, job.target_ref, job.target_config),
    ):
        remote_id = user.remote_user_id or (
            user.token if user.server.server_type != "plex" else None
        )
        if (
            canonical_remote_id(remote_id, user.server.server_type) != ref["user_id"]
            or user.remote_server_id != ref["server_id"]
            or _configuration(user) != config_hash
        ):
            raise ValueError(
                "An account binding or server connection changed. Review this migration."
            )


def _lease_guard(job_id, token):
    return db.exists().where(
        NativeMigrationJob.id == job_id,
        NativeMigrationJob.lease == token,
        NativeMigrationJob.lease_until > utcnow(),
    )


def _item_done(job, item, token, state, message=None):
    _own(job, token)
    changed = NativeMigrationItem.query.filter(
        NativeMigrationItem.id == item.id,
        NativeMigrationItem.job_id == job.id,
        _lease_guard(job.id, token),
    ).update({"state": state, "message": message}, synchronize_session=False)
    db.session.commit()
    if changed != 1:
        raise ValueError("The job lease changed. Reload its saved result.")
    db.session.refresh(item)


def _reconcile(job, item, dst, token):
    try:
        current = dst.item_state(item.target_id)
    except (NativeStateError, ValueError):
        _item_done(
            job,
            item,
            token,
            "uncertain",
            "Could not read the saved update's result. No second write was attempted.",
        )
        return
    if fingerprint(current) == item.target_fingerprint and current["watched"]:
        _item_done(job, item, token, "verified")
    else:
        _item_done(
            job,
            item,
            token,
            "uncertain",
            "The saved update could not be confirmed. No second write was attempted.",
        )


def _apply_item(job, item, src, dst, token):
    _own(job, token)
    if item.state in ("writing", "uncertain"):
        _reconcile(job, item, dst, token)
        return
    try:
        source = src.item_state(item.source_id)
        target = dst.item_state(item.target_id)
        if (
            fingerprint(source) != item.source_fingerprint
            or fingerprint(target) != item.target_fingerprint
            or not source["watched"]
        ):
            _item_done(job, item, token, "stale")
            return
        if protected(source) or protected(target):
            _item_done(job, item, token, "unsupported")
            return
        if target["watched"]:
            _item_done(job, item, token, "already")
            return
        if target.get("progress_ms", 0) or target.get("playing"):
            _item_done(job, item, token, "progress")
            return
    except (NativeStateError, ValueError):
        _item_done(
            job,
            item,
            token,
            "failed",
            "The item could not be checked. No update was sent.",
        )
        return
    _own(job, token)
    # Commit intent BEFORE POST. Reclaimed jobs only reconcile this state.
    _item_done(job, item, token, "writing")
    with suppress(NativeStateError, ValueError):
        dst.mark_watched(item.target_id)
    _reconcile(job, item, dst, token)


def process_job(job_id):
    token = uuid.uuid4().hex
    now = utcnow()
    changed = NativeMigrationJob.query.filter(
        NativeMigrationJob.id == job_id,
        NativeMigrationJob.state.in_((*ACTIVE, "rechecking")),
        or_(
            NativeMigrationJob.lease_until.is_(None),
            NativeMigrationJob.lease_until < now,
        ),
    ).update(
        {"lease": token, "lease_until": now + timedelta(minutes=10)},
        synchronize_session=False,
    )
    db.session.commit()
    if not changed:
        return
    job = db.session.get(NativeMigrationJob, job_id)
    if job is None:
        return  # Removing either account also removes this job.
    stage = "Checking saved account links"
    try:
        _own(job, token)
        with ExitStack() as stack:
            src = None
            if job.state != "rechecking":
                stage = "Verifying Plex access"
                src = _open(stack, job.source_user)
            stage = "Verifying destination access"
            dst = _open(stack, job.target_user)
            if (
                src is not None and src.ref != job.source_ref
            ) or dst.ref != job.target_ref:
                raise ValueError(
                    "A server or account ID changed. No further updates will be sent."
                )
            if job.state == "preparing":
                if src is None:
                    raise ValueError("The preview requires a verified Plex account.")
                stage = "Reading the Plex library"
                source_items = src.snapshot()
                stage = "Reading the destination library"
                target_items = dst.snapshot()
                stage = "Matching library items"
                entries = plan(source_items, target_items)
                stage = "Saving the preview"
                _own(job, token)
                NativeMigrationItem.query.filter_by(job_id=job.id).delete()
                db.session.add_all(
                    NativeMigrationItem(job_id=job.id, **entry) for entry in entries
                )
                job.state = "preview"
                job.preview_at = utcnow()
                job.message = (
                    "Preview ready. Review the results before copying watched states."
                )
            else:
                stage = "Checking and copying watched items"
                checking = job.state == "rechecking"
                _own(job, token)
                changed = NativeMigrationJob.query.filter(
                    NativeMigrationJob.id == job.id,
                    NativeMigrationJob.lease == token,
                    NativeMigrationJob.lease_until > utcnow(),
                ).update(
                    {"state": "rechecking" if checking else "applying"},
                    synchronize_session=False,
                )
                db.session.commit()
                if not changed:
                    raise ValueError("The job lease changed.")
                db.session.refresh(job)
                interrupted = NativeMigrationItem.query.filter_by(
                    job_id=job.id, state="writing"
                ).count()
                if not checking and not interrupted:
                    if NativeMigrationItem.query.filter_by(
                        job_id=job.id, state="uncertain"
                    ).count():
                        raise ValueError(
                            "Verify interrupted updates before copying any remaining items."
                        )
                    if not job.preview_at or utcnow() - job.preview_at > timedelta(
                        hours=24
                    ):
                        raise ValueError(
                            "Prepare a fresh preview before copying remaining items."
                        )
                states = (
                    ("writing", "uncertain")
                    if checking
                    else ("writing",)
                    if interrupted
                    else ("pending",)
                )
                items_query = NativeMigrationItem.query.filter(
                    NativeMigrationItem.job_id == job.id,
                    NativeMigrationItem.state.in_(states),
                ).order_by(NativeMigrationItem.id)
                if checking:
                    items_query = items_query.filter(
                        NativeMigrationItem.id > job.recheck_cursor
                    )
                items = items_query.limit(10).all()
                for item in items:
                    _apply_item(job, item, src, dst, token)
                    if not checking and item.state == "uncertain":
                        break
                    if checking:
                        _own(job, token)
                        advanced = NativeMigrationJob.query.filter(
                            NativeMigrationJob.id == job.id,
                            NativeMigrationJob.lease == token,
                            NativeMigrationJob.lease_until > utcnow(),
                        ).update({"recheck_cursor": item.id}, synchronize_session=False)
                        if not advanced:
                            raise ValueError("The job lease changed.")
                        db.session.commit()
                        db.session.refresh(job)
                recheck_remaining = (
                    checking
                    and NativeMigrationItem.query.filter(
                        NativeMigrationItem.job_id == job.id,
                        NativeMigrationItem.state.in_(("writing", "uncertain")),
                        NativeMigrationItem.id > job.recheck_cursor,
                    ).count()
                )
                remaining = NativeMigrationItem.query.filter_by(
                    job_id=job.id, state="pending"
                ).count()
                unsettled = NativeMigrationItem.query.filter(
                    NativeMigrationItem.job_id == job.id,
                    NativeMigrationItem.state.in_(
                        ("writing", "uncertain", "failed", "stale")
                    ),
                ).count()
                uncertain = NativeMigrationItem.query.filter_by(
                    job_id=job.id, state="uncertain"
                ).count()
                if not recheck_remaining and (checking or not remaining or uncertain):
                    job.state = "review" if unsettled or remaining else "completed"
                    job.message = (
                        "Some items need review. No uncertain update will be sent again automatically."
                        if job.state == "review"
                        else "Migration finished. Updated items were read back from the target account."
                    )
                    if job.state == "completed":
                        job.active_key = None
            final = {
                key: getattr(job, key)
                for key in ("state", "preview_at", "message", "active_key")
            }
            if final["state"] not in (*ACTIVE, "rechecking"):
                # Publish terminal state and action availability together. SSE
                # closes on terminal state, so a later lease-release commit can
                # otherwise leave Resume hidden until the page is refreshed.
                final.update(lease=None, lease_until=None)
            _own(job, token)
            # ORM finalization follows an atomic fenced update in the same
            # transaction, preventing a lease claimant from interleaving.
            fenced = NativeMigrationJob.query.filter(
                NativeMigrationJob.id == job.id,
                NativeMigrationJob.lease == token,
                NativeMigrationJob.lease_until > utcnow(),
            ).update({**final, "updated_at": utcnow()}, synchronize_session=False)
            if not fenced:
                raise ValueError("The job lease changed.")
            db.session.commit()
    except Exception as exc:
        # Only allowlisted adapter messages may leave this boundary. Never log
        # raw exceptions, HTTP responses, credentials or remote media titles.
        reason = safe_error_message(exc)
        current_app.logger.warning(
            "Native migration %s failed at %s (%s)", job_id, stage, type(exc).__name__
        )
        # Exceptions may contain credentials or third-party response data.
        db.session.rollback()
        job = db.session.get(NativeMigrationJob, job_id)
        if job:
            state = "blocked" if job.state == "preparing" else "review"
            values = {
                "state": state,
                "lease": None,
                "lease_until": None,
                "message": (
                    f"{stage}: {reason} "
                    + (
                        "No watched states were changed. Prepare a new preview after resolving this."
                        if state == "blocked"
                        else "Saved updates will be checked before any further changes."
                    )
                ),
                "updated_at": utcnow(),
            }
            if state == "blocked":
                values["active_key"] = None
            NativeMigrationJob.query.filter(
                NativeMigrationJob.id == job_id,
                NativeMigrationJob.lease == token,
                NativeMigrationJob.lease_until > utcnow(),
            ).update(values, synchronize_session=False)
            db.session.commit()
    finally:
        NativeMigrationJob.query.filter_by(id=job_id, lease=token).update(
            {"lease": None, "lease_until": None}, synchronize_session=False
        )
        db.session.commit()


def process_pending(app):
    with app.app_context():
        try:
            ids = [
                row.id
                for row in NativeMigrationJob.query.filter(
                    NativeMigrationJob.state.in_((*ACTIVE, "rechecking")),
                    or_(
                        NativeMigrationJob.lease_until.is_(None),
                        NativeMigrationJob.lease_until < utcnow(),
                    ),
                )
                # Each completed batch advances updated_at. Give other targets
                # a turn before processing another batch of a large library.
                .order_by(NativeMigrationJob.updated_at, NativeMigrationJob.id)
                .limit(2)
                .all()
            ]
            for job_id in ids:
                process_job(job_id)
        finally:
            db.session.remove()


def summary(job):
    counts = dict(
        db.session.query(NativeMigrationItem.state, func.count(NativeMigrationItem.id))
        .filter(NativeMigrationItem.job_id == job.id)
        .group_by(NativeMigrationItem.state)
        .all()
    )
    return {key: counts.get(key, 0) for key in LABELS}
