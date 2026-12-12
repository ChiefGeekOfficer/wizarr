"""Authenticated wake-ups do not carry authoritative media or account data."""

import hmac
from datetime import timedelta

from flask import Blueprint, abort, current_app, request, session

from app.extensions import db, limiter
from app.native_models import utcnow

playback_events_bp = Blueprint("playback_events", __name__)


def authenticated_notification():
    key = current_app.config.get("PLAYBACK_SYNC_WEBHOOK_KEY", "")
    return (
        len(key) >= 32
        and not session.get("_user_id")
        and not session.get("portal")
        and hmac.compare_digest(
            key.encode(), request.headers.get("X-Wizarr-Playback-Key", "").encode()
        )
    )


@playback_events_bp.post("/api/playback-sync/notify")
@limiter.limit("30 per minute")
def notify():
    from app.playback_models import PlaybackGroup

    if not authenticated_notification():
        abort(403)
    # Ignore payloads entirely. Coalesce bursts from the same playback session
    # and avoid feedback loops when a server reports our own changes.
    now = utcnow()
    PlaybackGroup.query.filter(
        PlaybackGroup.approved.is_(True),
        PlaybackGroup.enabled.is_(True),
        PlaybackGroup.user_paused.is_(False),
        PlaybackGroup.status == "idle",
        PlaybackGroup.next_run > now,
        PlaybackGroup.last_success <= now - timedelta(minutes=1),
    ).update({"next_run": now}, synchronize_session=False)
    db.session.commit()
    return "", 202
