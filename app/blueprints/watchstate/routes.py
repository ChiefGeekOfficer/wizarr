from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for
from flask_login import login_required
from sqlalchemy import or_

from app.extensions import db, limiter
from app.models import MediaServer, User, WatchStateLink
from app.services import watchstate, watchstate_discovery
from app.services.watchstate_client import WatchStateError

watchstate_bp = Blueprint("watchstate", __name__)


@watchstate_bp.route("/settings/watchstate", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def settings():
    error = message = None
    if request.method == "POST":
        try:
            if request.form.get("action") == "test":
                version = watchstate.client().check_version()
                message = f"Connected to WatchState {version}. The saved API key works."
            elif request.form.get("action") == "save":
                watchstate.save_config(request.form)
                message = "WatchState settings saved. Existing invitations and mappings were not changed."
            else:
                abort(400)
        except (ValueError, WatchStateError) as exc:
            error = str(exc)
    return render_template(
        "watchstate/settings.html",
        config=watchstate.config(),
        error=error,
        message=message,
    )


@watchstate_bp.route("/users/<int:db_id>/watchstate", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def user(db_id):
    account = db.get_or_404(User, db_id)
    if not account.server or account.server.server_type not in ("plex", "emby"):
        abort(404)
    error = None
    if request.method == "POST":
        try:
            action = request.form.get("action")
            if action in (
                "copy",
                "two_way",
                "pause",
                "abandon",
            ) and not request.form.get("acknowledge"):
                raise ValueError("Confirm the sync changes before continuing.")
            link_id = request.form.get("link_id", type=int)
            if link_id:
                link = db.get_or_404(WatchStateLink, link_id)
                if db_id not in (link.plex_user_id, link.emby_user_id):
                    abort(404)
                target = (
                    link.emby_user if db_id == link.plex_user_id else link.plex_user
                )
            else:
                target_id = request.form.get("target_user_id", type=int)
                if not target_id:
                    raise ValueError("Select the account on the other platform.")
                target = db.get_or_404(User, target_id)
            if action in ("recover", "abandon"):
                if not link_id:
                    abort(400)
                watchstate.queue_recovery(
                    link, action, request.form.get("command_token", "")
                )
                return redirect(url_for("watchstate.user", db_id=db_id))
            watchstate.queue_pair(
                account, target, action, request.form.get("plex_remote_id") or None
            )
            return redirect(url_for("watchstate.user", db_id=db_id))
        except (ValueError, WatchStateError) as exc:
            error = str(exc)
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
    other = "emby" if account.server.server_type == "plex" else "plex"
    candidates = (
        User.query.join(MediaServer)
        .filter(MediaServer.server_type == other, User.is_disabled.is_(False))
        .order_by(User.username)
        .all()
    )
    cfg = watchstate.config()
    return render_template(
        "watchstate/user.html",
        user=account,
        candidates=candidates,
        links=links,
        config=cfg,
        discovery=watchstate_discovery.status(account),
        error=error,
        active=cfg["enabled"]
        and any(link.state in watchstate.ACTIVE for link in links),
    )


@watchstate_bp.post("/users/<int:db_id>/watchstate/discover")
@login_required
@limiter.limit("10 per minute")
def discover(db_id):
    account = db.get_or_404(User, db_id)
    try:
        row = watchstate_discovery.enqueue(
            account, force=request.form.get("force") == "1"
        )
    except ValueError as exc:
        if request.accept_mimetypes.best == "application/json":
            return jsonify(error=str(exc)), 400
        return redirect(url_for("watchstate.user", db_id=db_id))
    if request.accept_mimetypes.best == "application/json":
        return jsonify(state=row.state)
    return redirect(url_for("watchstate.user", db_id=db_id))
