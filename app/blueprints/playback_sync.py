"""Admin controls for the native playback journal. Remote I/O runs in the worker."""

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    get_flashed_messages,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext as _
from flask_login import login_required
from itsdangerous import BadData, URLSafeTimedSerializer

from app.extensions import db, limiter, scheduler_disabled_by_env
from app.models import Identity, MediaServer, User
from app.native_models import utcnow
from app.playback_models import PlaybackChange, PlaybackGroup
from app.services import audit
from app.services import playback_sync as service
from app.services.identity_linking import EXPLICIT_LINK_SOURCES, canonical_remote_id
from app.services.media.service import sync_users

playback_sync_bp = Blueprint("playback_sync", __name__, url_prefix="/playback-sync")


@playback_sync_bp.after_request
def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _accounts(groups):
    ids = {uid for group in groups for uid in group.user_ids}
    if not ids:
        return {}
    rows = User.query.options(
        db.joinedload(User.server), db.joinedload(User.identity)
    ).filter(User.id.in_(ids))
    return {row.id: row for row in rows}


PLATFORMS = ("plex", "emby", "jellyfin")


def _blocked_reason(user):
    """Keep accounts visible when they need attention."""
    if not user.server or user.server.server_type not in PLATFORMS:
        return _("Playback sync supports Plex, Emby and Jellyfin.")
    if user.is_admin:
        return _("Administrator accounts cannot participate. Choose a regular user.")
    if user.is_disabled:
        return _("Account disabled. Enable it on the server and refresh.")
    if user.expires and user.expires.replace(tzinfo=UTC) <= datetime.now(UTC):
        return _("Access expired. Extend access in Users.")
    if not user.server.api_key:
        return _("Check the connection in Settings → Servers.")
    if user.is_admin is None:
        return _("Account permissions unknown. Refresh server users.")
    platform = user.server.server_type
    remote_id = canonical_remote_id(user.remote_user_id, platform)
    if not remote_id:
        return _("Missing server user ID. Refresh server users.")
    if platform != "plex" and remote_id != canonical_remote_id(user.token, platform):
        return _("Server user ID changed. Refresh server users and verify the account.")
    return None


def _pairing_signature():
    return URLSafeTimedSerializer(current_app.secret_key, salt="playback-pairing-v1")


def _snapshot(accounts):
    # Sign a digest, never account identifiers or credentials in the page token.
    data = sorted(
        (
            u.id,
            u.identity_id,
            u.username,
            u.server_id,
            u.server.name,
            u.server.server_type,
            u.server.url,
            u.remote_server_id,
            u.remote_user_id,
            u.email,
            u.identity_link_source,
        )
        for u in accounts
        if u.server
    )
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _confirm(selected, unconfirmed, accounts):
    pending = [u for u in selected if u.id in unconfirmed]
    token = request.form.get("pairing_token")
    if pending and request.form.get("confirm_pair") != "yes":
        raise ValueError(
            _("Confirm that the selected accounts belong to the same person.")
        )
    if pending or token:
        try:
            valid = _pairing_signature().loads(token or "", max_age=1800) == _snapshot(
                accounts
            )
        except BadData:
            valid = False
        if not valid:
            raise ValueError(
                _(
                    "Account details changed or the form expired. Review the accounts and try again."
                )
            )
    # These rows already belong to this person. Never merge other groups or
    # confirm an unselected sibling. create_group commits both changes together.
    for user in pending:
        user.identity_link_source = "manual"


@playback_sync_bp.get("")
@login_required
def index():
    page = db.paginate(
        db.select(PlaybackGroup).order_by(
            PlaybackGroup.created_at.desc(), PlaybackGroup.id.desc()
        ),
        per_page=30,
        error_out=False,
    )
    stats = {"total": page.total, "automatic": 0, "attention": 0, "pending": 0}
    for status, enabled, paused, counts in db.session.query(
        PlaybackGroup.status,
        PlaybackGroup.enabled,
        PlaybackGroup.user_paused,
        PlaybackGroup.counts,
    ):
        stats["automatic"] += int(enabled and not paused)
        stats["attention"] += int(
            status in ("error", "preview") or bool(counts.get("conflict"))
        )
        stats["pending"] += int(status in ("queued", "running"))
    context = {
        "page": page,
        "stats": stats,
        "accounts": _accounts(page.items),
        "queue": service.queue_info(page.items),
    }
    if request.args.get("partial") == "groups":
        return render_template("playback_sync/_groups.html", **context)
    # Automatic email matches are suggestions until explicitly reviewed.
    candidates = (
        db.session.query(Identity, MediaServer.server_type)
        .join(User, User.identity_id == Identity.id)
        .join(MediaServer, MediaServer.id == User.server_id)
        .filter(
            MediaServer.server_type.in_(PLATFORMS),
            ~db.exists().where(PlaybackGroup.identity_id == Identity.id),
        )
        .distinct()
        .order_by(Identity.primary_username, Identity.id, MediaServer.server_type)
    )
    platforms = defaultdict(list)
    people = {}
    for person, platform in candidates:
        platforms[person.id].append(platform)
        if len(platforms[person.id]) == 2:
            people[person.id] = person
    return render_template(
        "playback_sync/_index.html"
        if request.headers.get("HX-Request")
        else "playback_sync/index.html",
        people=list(people.values()),
        platforms=platforms,
        **context,
    )


@playback_sync_bp.post("/<int:identity_id>/refresh")
@login_required
@limiter.limit("5 per minute")
def refresh(identity_id):
    db.get_or_404(Identity, identity_id)
    servers = (
        MediaServer.query.join(User, User.server_id == MediaServer.id)
        .filter(User.identity_id == identity_id, MediaServer.server_type.in_(PLATFORMS))
        .distinct()
        .all()
    )
    missed = [server.name for server in servers if not sync_users(server, force=True)]
    if missed:
        notice = _(
            "Could not confirm a fresh user list from %(servers)s. Check the server connection.",
            servers=", ".join(missed),
        )
    elif servers:
        notice = _("Server users refreshed. Review the accounts below.")
    else:
        notice = _("No supported servers are linked to this person.")
    flash(notice, "playback-refresh")
    return redirect(url_for(".setup", identity_id=identity_id), code=303)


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
        User.query.filter_by(identity_id=person.id)
        .options(db.joinedload(User.server))
        .outerjoin(MediaServer, MediaServer.id == User.server_id)
        .order_by(MediaServer.name, User.id)
        .all()
    )
    reasons = {u.id: reason for u in accounts if (reason := _blocked_reason(u))}
    eligible = [u for u in accounts if u.id not in reasons]
    unconfirmed = {
        u.id for u in eligible if u.identity_link_source not in EXPLICIT_LINK_SOURCES
    }
    platforms = [u.server.server_type for u in eligible]
    selected_ids = {
        u.id for u in eligible if platforms.count(u.server.server_type) == 1
    }
    error = None
    if request.method == "POST":
        ids = request.form.getlist("user_ids")
        selected = [u for u in eligible if str(u.id) in ids]
        selected_ids = {u.id for u in selected}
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
            _confirm(selected, unconfirmed, accounts)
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
    messages = get_flashed_messages(category_filter=["playback-refresh"])
    return render_template(
        "playback_sync/setup.html",
        person=person,
        accounts=accounts,
        error=error,
        unconfirmed=unconfirmed,
        reasons=reasons,
        selected_ids=selected_ids,
        can_preview=len(set(platforms)) >= 2,
        pairing_token=_pairing_signature().dumps(_snapshot(accounts)),
        notice=messages[-1] if messages else None,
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
        queue=service.queue_info([group]),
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
    accounts = User.query.filter(User.id.in_(group.user_ids)).all()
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
            action in ("approve", "enable", "rollback", "remove", "cancel")
            and request.form.get("confirm") != "yes"
        ):
            raise ValueError(_("Confirm this action before continuing."))
        if action == "preview":
            service.queue_preview(group)
        elif action == "cancel":
            service.cancel_queued(group)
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
            audit.record(
                "Playback", "Sync removed", accounts, reference=f"Sync #{group_id}"
            )
            return redirect(url_for(".index"), code=303)
        else:
            abort(400)
    except ValueError as exc:
        db.session.rollback()
        return _render(group, error=str(exc))
    audit.record(
        "Playback", f"Sync · {action}", accounts, reference=f"Sync #{group_id}"
    )
    return redirect(url_for(".detail", group_id=group.id), code=303)
