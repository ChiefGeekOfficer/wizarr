import hashlib
import json
import time

from flask import (
    Blueprint,
    Response,
    abort,
    redirect,
    render_template,
    request,
    stream_with_context,
    url_for,
)
from flask_login import login_required
from sqlalchemy import case, or_

from app.extensions import db, limiter
from app.models import MediaServer, User
from app.native_models import NativeMigrationItem, NativeMigrationJob
from app.services import native_migration as service
from app.services.identity_linking import link_user_accounts
from app.services.native_media_state import NativeStateError, safe_error_message
from app.services.status_streams import acquire

native_migration_bp = Blueprint("native_migration", __name__)


def context(db_id, error=None):
    account = db.get_or_404(User, db_id)
    if not account.server or account.server.server_type not in (
        "plex",
        "emby",
        "jellyfin",
    ):
        abort(404)
    other = ("emby", "jellyfin") if account.server.server_type == "plex" else ("plex",)
    candidates = (
        User.query.join(MediaServer)
        .filter(MediaServer.server_type.in_(other), User.is_disabled.is_(False))
        .order_by(User.username)
        .all()
    )
    jobs = (
        NativeMigrationJob.query.filter(
            or_(
                NativeMigrationJob.source_user_id == db_id,
                NativeMigrationJob.target_user_id == db_id,
            )
        )
        .order_by(NativeMigrationJob.created_at.desc())
        .limit(5)
        .all()
    )
    return {
        "user": account,
        "candidates": candidates,
        "jobs": jobs,
        "counts": {j.id: service.summary(j) for j in jobs},
        "items": {
            j.id: NativeMigrationItem.query.filter_by(job_id=j.id)
            .order_by(
                case(
                    (NativeMigrationItem.state.in_(("uncertain", "writing")), 0),
                    (NativeMigrationItem.state.in_(("failed", "stale")), 1),
                    (NativeMigrationItem.state == "ambiguous", 2),
                    else_=3,
                ),
                NativeMigrationItem.id,
            )
            .limit(100)
            .all()
            for j in jobs
        },
        "resume_errors": {
            j.id: service.resume_reason(j) for j in jobs if j.state == "review"
        },
        "labels": service.LABELS,
        "error": error,
        "active": any(j.state in (*service.ACTIVE, "rechecking") for j in jobs),
    }


@native_migration_bp.route("/users/<int:db_id>/migration", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def user(db_id):
    account = db.get_or_404(User, db_id)
    error = None
    if request.method == "POST":
        try:
            action = request.form.get("action")
            if action == "preview":
                if request.form.get("same_person") != "yes":
                    raise ValueError(
                        "Confirm these accounts belong to the same person."
                    )
                target = db.get_or_404(User, request.form.get("target_id", type=int))
                if not account.server or not target.server:
                    abort(400)
                source, destination = (
                    (account, target)
                    if account.server.server_type == "plex"
                    else (target, account)
                )
                if (
                    source.server.server_type != "plex"
                    or destination.server.server_type not in ("emby", "jellyfin")
                ):
                    abort(400)
                if not link_user_accounts([source.id, destination.id]):
                    raise ValueError(
                        "These account groups conflict. Review their person associations in Users first."
                    )
                service.queue_preview(source, destination)
            else:
                job = db.get_or_404(
                    NativeMigrationJob, request.form.get("job_id", type=int)
                )
                if db_id not in (job.source_user_id, job.target_user_id):
                    abort(404)
                if action in ("apply", "resume"):
                    if request.form.get("other_sync_paused") != "yes":
                        raise ValueError(
                            "Confirm other watch-history sync tools are paused for these accounts."
                        )
                    if action == "resume":
                        service.resume(job)
                    else:
                        service.approve(job)
                elif action == "discard":
                    service.discard(job)
                elif action == "recheck":
                    service.recheck(job)
                else:
                    abort(400)
            return redirect(url_for("native_migration.user", db_id=db_id))
        except NativeStateError as exc:
            error = safe_error_message(exc)
        except ValueError as exc:
            error = str(exc)
    return render_template("native_migration/user.html", **context(db_id, error))


def snapshot(db_id):
    data = context(db_id)
    html = render_template("native_migration/_results.html", **data)
    result = {
        "html": html,
        "version": hashlib.sha256(html.encode()).hexdigest(),
        "active": data["active"],
    }
    db.session.remove()
    return result


@native_migration_bp.get("/users/<int:db_id>/migration/status")
@login_required
@limiter.limit("60 per minute")
def status(db_id):
    return snapshot(db_id), {"Cache-Control": "private, no-store"}


@native_migration_bp.get("/users/<int:db_id>/migration/events")
@login_required
@limiter.limit("30 per minute")
def events(db_id):
    first = snapshot(db_id)
    release = acquire()
    if release is None:
        return "Live updates are busy; polling will continue.", 503

    def generate():
        current = first
        start = time.monotonic()
        try:
            yield "event: status\ndata: " + json.dumps(current) + "\n\n"
            while current["active"] and time.monotonic() - start < 20:
                time.sleep(2)
                newer = snapshot(db_id)
                if newer["version"] != current["version"]:
                    current = newer
                    yield "event: status\ndata: " + json.dumps(current) + "\n\n"
                else:
                    yield ": heartbeat\n\n"
            if current["active"]:
                yield "event: renew\ndata: {}\n\n"
        finally:
            db.session.remove()
            release()

    response = Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )
    response.call_on_close(release)
    return response
