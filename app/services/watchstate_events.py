"""Bounded, read-only SSE of durable WatchState status; never proxy command logs."""

import hashlib
import json
import os
import threading
import time

from flask import abort, render_template
from sqlalchemy import or_

from app.extensions import db
from app.models import MediaServer, User, WatchStateLink
from app.services import watchstate, watchstate_discovery

STREAM_SECONDS = 20
POLL_SECONDS = 1
# Reserve at least two gthread workers for ordinary requests/mutations. Small
# deployments use the JSON fallback instead. The default has four threads.
_slots = threading.BoundedSemaphore(
    max(0, min(2, int(os.getenv("GUNICORN_THREADS", "4")) - 2))
)


def page_context(db_id, error=None):
    account = db.get_or_404(User, db_id)
    if not account.server or account.server.server_type not in ("plex", "emby"):
        abort(404)
    links = (
        WatchStateLink.query.filter(
            or_(
                WatchStateLink.plex_user_id == db_id,
                WatchStateLink.emby_user_id == db_id,
            )
        )
        .order_by(WatchStateLink.updated_at.desc())
        .all()
    )
    cfg = watchstate.config()
    discovery = watchstate_discovery.status(account)
    active = cfg["enabled"] and any(link.state in watchstate.ACTIVE for link in links)
    candidates = []
    if not active and not discovery["active"] and not discovery["needs_check"]:
        other = "emby" if account.server.server_type == "plex" else "plex"
        candidates = (
            User.query.join(MediaServer)
            .filter(MediaServer.server_type == other, User.is_disabled.is_(False))
            .order_by(User.username)
            .all()
        )
    return {
        "user": account,
        "links": links,
        "results": {link.id: watchstate.result_view(link) for link in links},
        "plex_selectable": {
            link.id: watchstate.can_choose_plex(link) for link in links
        },
        "candidates": candidates,
        "config": cfg,
        "discovery": discovery,
        "error": error,
        "active": active,
    }


def render_snapshot(context):
    html = render_template("watchstate/_content.html", **context)
    discovery = context["discovery"]
    return {
        "html": html,
        "version": hashlib.sha256(html.encode()).hexdigest(),
        "active": bool(
            context["active"] or discovery["active"] or discovery["needs_check"]
        ),
        "job_active": bool(context["active"]),
        "needs_check": discovery["needs_check"],
        "retry_after": discovery["retry_after"],
    }


def snapshot(db_id):
    try:
        return render_snapshot(page_context(db_id))
    finally:
        # Never hold a SQLite read transaction or ORM session across a wait.
        db.session.remove()


def stream(db_id, initial):
    current = initial
    started = heartbeat = time.monotonic()
    db.session.remove()
    yield "event: status\ndata: " + json.dumps(current) + "\n\n"
    while current["active"] and time.monotonic() - started < STREAM_SECONDS:
        time.sleep(POLL_SECONDS)
        updated = snapshot(db_id)
        if updated["version"] != current["version"]:
            current = updated
            yield "event: status\ndata: " + json.dumps(current) + "\n\n"
        if time.monotonic() - heartbeat >= 5:
            heartbeat = time.monotonic()
            yield ": heartbeat\n\n"
    if current["active"]:
        yield "event: renew\ndata: {}\n\n"


def acquire():
    if not _slots.acquire(blocking=False):
        return None
    released = False

    def release():
        nonlocal released
        if not released:
            released = True
            _slots.release()

    return release
