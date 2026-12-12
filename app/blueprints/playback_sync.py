"""Admin controls for the native playback journal. Remote I/O runs in the worker."""

from datetime import UTC, datetime

from flask import Blueprint, abort, redirect, render_template, request, url_for
from flask_babel import gettext as _
from flask_login import login_required

from app.extensions import db, limiter, scheduler_disabled_by_env
from app.models import Identity, MediaServer, User
from app.native_models import utcnow
from app.playback_models import PlaybackChange, PlaybackGroup
from app.services import playback_sync as service
from app.services.identity_linking import EXPLICIT_LINK_SOURCES

playback_sync_bp = Blueprint("playback_sync", __name__, url_prefix="/playback-sync")


@playback_sync_bp.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _accounts(groups):
    ids = {uid for group in groups for uid in group.user_ids}
    if not ids:
        return {}
    rows = User.query.options(db.joinedload(User.server)).filter(User.id.in_(ids))
    return {row.id: row for row in rows}


def _eligible():
    return User.query.join(MediaServer).filter(
        MediaServer.server_type.in_(["plex", "emby", "jellyfin"]),
        User.identity_link_source.in_(EXPLICIT_LINK_SOURCES),
        User.identity_id.isnot(None),
        User.is_admin.is_(False),
        User.is_disabled.is_(False),
        User.remote_user_id.isnot(None),
        User.remote_user_id != "",
        db.or_(User.expires.is_(None), User.expires > datetime.now(UTC)),
    )


@playback_sync_bp.get("")
@login_required
def index():
    page = db.paginate(
        db.select(PlaybackGroup).order_by(
            PlaybackGroup.created_at.desc(), PlaybackGroup.id.desc()
        ),
        per_page=30,
    )
    eligible_people = (
        _eligible()
        .with_entities(User.identity_id)
        .group_by(User.identity_id)
        .having(db.func.count(db.distinct(MediaServer.server_type)) >= 2)
    )
    people = (
        Identity.query.filter(
            Identity.id.in_(eligible_people),
            ~db.exists().where(PlaybackGroup.identity_id == Identity.id),
        )
        .order_by(Identity.primary_username, Identity.id)
        .all()
    )
    return render_template(
        "playback_sync/_index.html"
        if request.headers.get("HX-Request")
        else "playback_sync/index.html",
        page=page,
        people=people,
        accounts=_accounts(page.items),
    )


@playback_sync_bp.route("/new", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def setup():
    values = request.form if request.method == "POST" else request.args
    identity_id = values.get("identity_id", type=int)
    if not identity_id:
        abort(400)
    person = db.get_or_404(Identity, identity_id)
    existing = PlaybackGroup.query.filter_by(identity_id=person.id).first()
    if existing:
        return redirect(url_for(".detail", group_id=existing.id), code=303)
    accounts = (
        _eligible()
        .filter(User.identity_id == person.id)
        .options(db.joinedload(User.server))
        .order_by(MediaServer.name)
        .all()
    )
    error = None
    if request.method == "POST":
        ids = request.form.getlist("user_ids")
        selected = [u for u in accounts if str(u.id) in ids]
        minutes = request.form.get("minutes", type=int)
        try:
            if (
                len(ids) != len(selected)
                or not 2 <= len(ids) <= 3
                or len({u.server.server_type for u in selected}) != len(ids)
            ):
                raise ValueError(
                    _("Choose two or three eligible accounts on different platforms.")
                )
            if minutes is None or not 5 <= minutes <= 1440:
                raise ValueError(_("Choose an interval between 5 and 1440 minutes."))
            group = service.create_group(
                selected,
                sync_resume=request.form.get("sync_resume") == "yes",
                sync_unwatched=request.form.get("sync_unwatched") == "yes",
                interval_minutes=minutes,
            )
            return redirect(url_for(".detail", group_id=group.id), code=303)
        except ValueError as exc:
            db.session.rollback()
            error = str(exc)
    return render_template(
        "playback_sync/setup.html", person=person, accounts=accounts, error=error
    )


def _render(group, *, partial=False, error=None):
    # Bulk imports can contain thousands of changes. Keep busy polls off the
    # deferred snapshot and cap the number of review rows in each response.
    preview = [] if group.status in ("queued", "running") else group.preview
    per_page = 50
    pages = max(1, (len(preview) + per_page - 1) // per_page)
    page = min(pages, max(1, request.args.get("review", default=1, type=int)))
    history = db.paginate(
        db.select(PlaybackChange)
        .filter_by(group_id=group.id)
        .order_by(PlaybackChange.id.desc()),
        per_page=25,
        error_out=False,
    )
    return render_template(
        "playback_sync/_status.html" if partial else "playback_sync/detail.html",
        group=group,
        accounts=_accounts([group]),
        history=history,
        preview=preview[(page - 1) * per_page : page * per_page],
        review_page=page,
        review_pages=pages,
        error=error,
        disabled=scheduler_disabled_by_env(),
        due=group.enabled
        and not group.user_paused
        and group.next_run
        and group.next_run <= utcnow(),
    )


@playback_sync_bp.route("/<int:group_id>", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def detail(group_id):
    group = db.get_or_404(PlaybackGroup, group_id)
    if request.method == "GET":
        return _render(group, partial=bool(request.headers.get("HX-Request")))
    action = request.form.get("action")
    revision = request.form.get("revision")
    try:
        if not revision or revision != group.revision:
            raise ValueError(
                _(
                    "This sync has changed. Review the latest status before trying again."
                )
            )
        if (
            action in ("approve", "enable", "rollback", "remove")
            and request.form.get("confirm") != "yes"
        ):
            raise ValueError(_("Confirm this action before continuing."))
        if action == "preview":
            service.queue_preview(group)
        elif action == "approve":
            service.approve(group, revision)
        elif action in ("enable", "pause"):
            service.set_enabled(group, action == "enable")
        elif action == "sync":
            service.request_sync(group)
        elif action == "rollback":
            change_id = request.form.get("change_id", type=int)
            if not PlaybackChange.query.filter_by(
                group_id=group.id, id=change_id
            ).first():
                abort(404)
            service.rollback(group, change_id)
        elif action == "remove":
            service.remove_group(group)
            return redirect(url_for(".index"), code=303)
        else:
            abort(400)
    except ValueError as exc:
        db.session.rollback()
        return _render(group, error=str(exc))
    return redirect(url_for(".detail", group_id=group.id), code=303)
