from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)
from flask_login import login_required

from app.extensions import db, limiter
from app.models import User, WatchStateLink
from app.services import watchstate, watchstate_discovery, watchstate_events
from app.services.watchstate_client import WatchStateError
from app.services.watchstate_identity import list_plex_candidates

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
    plex_choices = {}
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
            if action == "refresh_export_result":
                if not link_id:
                    abort(400)
                watchstate.refresh_export_result(link)
                return redirect(url_for("watchstate.user", db_id=db_id))
            if action in ("recover", "abandon"):
                if not link_id:
                    abort(400)
                watchstate.queue_recovery(
                    link, action, request.form.get("command_token", "")
                )
                return redirect(url_for("watchstate.user", db_id=db_id))
            if action == "choose_plex":
                if not link_id:
                    abort(400)
                if not watchstate.config()["enabled"]:
                    raise ValueError(
                        "Enable the WatchState integration in Settings first."
                    )
                if link.state in watchstate.ACTIVE or link.phase:
                    raise ValueError(
                        "Wait for the current operation before choosing an account."
                    )
                if not watchstate.can_choose_plex(link):
                    raise ValueError(
                        "This account match is already established and cannot be reassigned here."
                    )
                plex, _emby = watchstate._pair(account, target)
                plex_choices[link.id] = list_plex_candidates(plex)
            else:
                remote_id = request.form.get("plex_remote_id") or None
                if remote_id:
                    plex, _emby = watchstate._pair(account, target)
                    choices = list_plex_candidates(plex)
                    if link_id:
                        plex_choices[link.id] = choices
                    if (
                        not remote_id.isdigit()
                        or sum(row["id"] == remote_id for row in choices) != 1
                    ):
                        raise ValueError(
                            "Choose a valid Plex account from the current account list."
                        )
                watchstate.queue_pair(account, target, action, remote_id)
                return redirect(url_for("watchstate.user", db_id=db_id))
        except (ValueError, WatchStateError) as exc:
            error = str(exc)
    context = watchstate_events.page_context(db_id, error)
    context["plex_choices"] = plex_choices
    if plex_choices:
        # Keep an explicit account selection stable while the admin reviews it.
        # Loading choices is read-only and must not auto-enqueue discovery.
        context["discovery"] = {
            **context["discovery"],
            "needs_check": False,
            "active": False,
        }
    initial = watchstate_events.render_snapshot(context)
    return render_template(
        "watchstate/user.html", version=initial["version"], **context
    )


@watchstate_bp.get("/users/<int:db_id>/watchstate/status")
@login_required
@limiter.limit("60 per minute")
def status(db_id):
    response = jsonify(watchstate_events.snapshot(db_id))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@watchstate_bp.get("/users/<int:db_id>/watchstate/events")
@login_required
@limiter.limit("30 per minute")
def events(db_id):
    # Render before headers: CSRF token generation may modify the session cookie.
    initial = watchstate_events.snapshot(db_id)
    release = watchstate_events.acquire()
    if release is None:
        return (
            "Live update capacity reached; use status polling.",
            503,
            {"Retry-After": "5", "Cache-Control": "private, no-store"},
        )

    def generate():
        try:
            yield from watchstate_events.stream(db_id, initial)
        finally:
            db.session.remove()
            release()

    response = Response(stream_with_context(generate()), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Accel-Buffering"] = "no"
    response.call_on_close(release)
    return response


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
