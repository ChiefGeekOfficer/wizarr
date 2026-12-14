import datetime
import logging
import math
import os
from collections import defaultdict
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import _
from flask_login import login_required
from markupsafe import escape
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import set_committed_value

from app.blueprints.admin import announcements, audit_log
from app.blueprints.admin import inbox as admin_inbox
from app.extensions import db, limiter
from app.jinja_filters import local_to_utc
from app.models import (
    EmbyConnectOnboarding,
    ExpiredUser,
    Invitation,
    LDAPConfiguration,
    Library,
    MediaServer,
    PasswordResetToken,
    Settings,
    User,
    invitation_servers,
    invitation_users,
)
from app.services import audit, invitation_email, portal_auth, user_server_invites
from app.services.emby_admin_status import invitation_status
from app.services.expiry import get_expiring_this_week_users
from app.services.identity_linking import primary_account
from app.services.invites import create_invite
from app.services.media.service import (
    delete_user,
    get_now_playing_all_servers,
    scan_libraries_for_server,
    upsert_scanned_libraries,
)
from app.services.update_check import (
    check_update_available,
    get_manifest_last_fetch,
    get_sponsors,
)
from app.services.user_email import (
    InvalidEmailError,
    current_email,
    editable_email_accounts,
    set_user_email,
)

admin_bp = Blueprint("admin", __name__)

# Number of identity groups (user cards) on one page of the Users table.
USERS_PAGE_SIZE = 50
# Number of invitation rows on one page of the Invitations table.
INVITES_PAGE_SIZE = 50
# Number of rows that the expired-users history loads at one time.
EXPIRED_USERS_PAGE_SIZE = 25

# Invite codes that mean "no invitation".
_PLACEHOLDER_CODES = ("None", "empty")


@admin_bp.get("/admin/inbox")
@login_required
def inbox():
    return admin_inbox.index()


@admin_bp.route("/admin/inbox/<int:request_id>", methods=["GET", "POST"])
@login_required
@limiter.limit("30 per minute", methods=["POST"])
def inbox_detail(request_id):
    return admin_inbox.detail(request_id)


@admin_bp.route("/admin/enrollment", methods=["GET", "POST"])
@login_required
@limiter.limit("15 per minute", methods=["POST"])
def enrollment_settings():
    return admin_inbox.settings()


@admin_bp.route("/admin/announcements", methods=["GET", "POST"])
@login_required
def member_announcements():
    return announcements.compose()


@admin_bp.route("/admin/announcements/<int:notice_id>", methods=["GET", "POST"])
@login_required
def announcement_detail(notice_id):
    return announcements.detail(notice_id)


@admin_bp.route("/admin/seerr", methods=["GET", "POST"])
@login_required
def seerr_settings():
    from app.blueprints.admin import seerr

    return seerr.settings()


@admin_bp.get("/admin/hub/address/<int:server_id>")
@login_required
@limiter.limit("60 per minute")
def hub_address(server_id):
    from app.services.hub_discovery import discover

    server = db.get_or_404(MediaServer, server_id)
    if server.server_type not in ("emby", "jellyfin"):
        abort(404)
    response = jsonify(address=discover(server))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@admin_bp.route("/admin/hub", methods=["GET", "POST"])
@login_required
def hub_settings():
    from app.blueprints.admin import hub

    return hub.settings()


@admin_bp.route("/admin/activity", methods=["GET", "POST"])
@login_required
def activity_log():
    return audit_log.activity_log()


@admin_bp.route("/admin")
@login_required
def dashboard():
    __version__ = os.getenv("APP_VERSION", "dev")
    update_available = check_update_available(__version__)
    banner_setting = Settings.query.filter_by(key="hide_support_banner").first()
    hide_support_banner = bool(
        banner_setting and (banner_setting.value or "").lower() == "true"
    )
    sponsors = [] if hide_support_banner else get_sponsors()
    manifest_last_fetch = get_manifest_last_fetch()

    return render_template(
        "admin.html",
        inbox_count=admin_inbox.pending_count(),
        update_available=update_available,
        sponsors=sponsors,
        hide_support_banner=hide_support_banner,
        version=__version__,
        manifest_last_fetch=manifest_last_fetch,
    )


# New home dashboard with now playing cards
@admin_bp.route("/home")
@login_required
def home():
    if not request.headers.get("HX-Request"):
        return redirect(url_for(".dashboard"))

    servers = MediaServer.query.order_by(MediaServer.name).all()
    return render_template(
        "admin/home.html",
        servers=servers,
    )


# HTMX endpoint for now playing cards
@admin_bp.route("/now-playing-cards")
@login_required
def now_playing_cards():
    try:
        from app.services.image_proxy import ImageProxyService

        sessions = get_now_playing_all_servers()

        # Generate image proxy tokens for all URLs
        for session in sessions:
            server_id = session.get("server_id")

            # Generate token for artwork_url
            if session.get("artwork_url"):
                session["artwork_token"] = ImageProxyService.generate_token(
                    session["artwork_url"], server_id
                )

            # Generate token for thumbnail_url
            if session.get("thumbnail_url"):
                session["thumbnail_token"] = ImageProxyService.generate_token(
                    session["thumbnail_url"], server_id
                )

            # Generate token for fallback_artwork_url
            if session.get("fallback_artwork_url"):
                session["fallback_artwork_token"] = ImageProxyService.generate_token(
                    session["fallback_artwork_url"], server_id
                )

        return render_template("admin/now_playing_cards.html", sessions=sessions)
    except Exception as e:
        logging.error(f"Failed to get now playing data: {e}")
        return render_template(
            "admin/now_playing_cards.html", sessions=[], error=str(e)
        )


# Invitations – landing page
@admin_bp.route("/invite", methods=["GET", "POST"])
@login_required
@limiter.limit("30 per minute", methods=["POST"])
def invite():
    if not request.headers.get("HX-Request"):
        return redirect(url_for(".dashboard"))

    source_id = (request.form if request.method == "POST" else request.args).get(
        "source_user_id"
    )
    source_user = None
    if source_id is not None:
        if not source_id.isdigit():
            abort(400)
        source_user = db.get_or_404(User, int(source_id))
    servers = (
        user_server_invites.destinations(source_user)
        if source_user
        else MediaServer.query.order_by(MediaServer.name).all()
    )
    first_server = servers[0] if servers else None

    # Determine which server is being targeted (id from form or query)
    if request.method == "POST":
        chosen_ids = request.form.getlist("server_ids") or (
            [request.form.get("server_id")] if request.form.get("server_id") else []
        )
    else:
        chosen_ids = (
            [request.args.get("server_id")] if request.args.get("server_id") else []
        )

    # pick first selected server to drive contextual UI (plex-specific toggles etc.)
    target_server = None
    for sid in chosen_ids:
        if sid:
            target_server = next(
                (server for server in servers if str(server.id) == sid), None
            )
            break
    if not target_server:
        target_server = first_server

    server_type = target_server.server_type if target_server else None
    allow_downloads = bool(getattr(target_server, "allow_downloads", False))
    allow_live_tv = bool(getattr(target_server, "allow_live_tv", False))

    # Check LDAP configuration
    ldap_config = LDAPConfiguration.query.first()
    ldap_enabled = ldap_config and ldap_config.enabled

    creation_token = request.form.get("creation_token") or invitation_email.token(
        "create-user" if source_user else "create",
        source_user.id if source_user else None,
    )
    if request.method == "POST":
        from app.models import WizardBundle

        bundles = WizardBundle.query.order_by(WizardBundle.name).all()

        try:
            key = None
            source_key = None
            reused_pending = False
            if request.form.get("creation_token"):
                key = invitation_email.token_key(
                    request.form["creation_token"],
                    "create-user" if source_user else "create",
                    source_user.id if source_user else None,
                )
            elif source_user or request.form.get("send_email"):
                raise ValueError(
                    "Reopen New Invite before sending an email invitation."
                )
            # Resolve a consumed source action first: retries preserve the first
            # outcome even if permissions, destination accounts, or expiry changed.
            invite = (
                user_server_invites.resolve_action(source_user, key)
                if source_user
                else None
            )
            reused_pending = invite is not None
            if invite is None:
                invite = (
                    Invitation.query.filter_by(creation_key=key).first()
                    if key
                    else None
                )
                if source_user and invite and invite.source_user_id != source_user.id:
                    raise ValueError("Reopen the invitation from the selected user.")
            permitted = set()
            if source_user and invite is None:
                if len(chosen_ids) != 1 or chosen_ids[0] not in {
                    str(server.id) for server in servers
                }:
                    raise ValueError(
                        "Choose one destination where this user does not already have a known account."
                    )
                if request.form.get("unlimited"):
                    raise ValueError(
                        "Invitations from an existing user must be single-use."
                    )
                invite, source_key = user_server_invites.prepare(
                    source_user, int(chosen_ids[0])
                )
                reused_pending = invite is not None
                if "view_invitation" in request.form and (
                    invite is None or request.form["view_invitation"] != str(invite.id)
                ):
                    raise ValueError(
                        "This invitation changed or expired. Reopen the dialog to review the destination."
                    )
                if invite is None:
                    # Never accept source-server, disabled, or fabricated library IDs.
                    libraries = request.form.getlist("libraries")
                    permitted = {
                        str(lib.id)
                        for lib in Library.query.filter_by(
                            server_id=int(chosen_ids[0]), enabled=True
                        ).all()
                    }
                    if any(library not in permitted for library in libraries):
                        raise ValueError(
                            "Choose only enabled libraries on the destination server."
                        )
                    if (
                        target_server.server_type in ("plex", "emby", "jellyfin")
                        and not permitted
                    ):
                        raise ValueError(
                            "Scan and enable at least one library on the destination server before inviting this user."
                        )
            created = invite is None
            if created:
                values = request.form.copy()
                values["_creation_key"] = key
                if (
                    source_user
                    and not values.getlist("libraries")
                    and not values.get("library_picker_used")
                ):
                    # Snapshot this destination's enabled defaults; later settings
                    # changes must not broaden an already issued invitation.
                    values.setlist("libraries", sorted(permitted))
                try:
                    invite = create_invite(
                        values,
                        source_user_id=source_user.id if source_user else None,
                        source_invite_key=source_key,
                    )
                except IntegrityError:
                    db.session.rollback()
                    invite = (
                        Invitation.query.filter_by(creation_key=key).first()
                        if key
                        else None
                    )
                    if invite is None and source_key:
                        invite = Invitation.query.filter_by(
                            source_invite_key=source_key
                        ).first()
                        reused_pending = invite is not None
                    if invite is None:
                        raise
                    created = False
            if source_user:
                invite = user_server_invites.record_action(source_user, key, invite)
        except ValueError as e:
            db.session.rollback()
            # Return user-friendly error message
            error_message = str(e)
            return (
                render_template(
                    "modals/invite.html",
                    error_message=error_message,
                    source_user=source_user,
                    creation_token=creation_token,
                    server_type=server_type,
                    allow_downloads=allow_downloads,
                    allow_live_tv=allow_live_tv,
                    servers=servers,
                    chosen_server_id=target_server.id if target_server else None,
                    bundles=bundles,
                    ldap_enabled=ldap_enabled,
                ),
                400,
                {
                    # Keep the original draft, including library permissions, when
                    # displaying an error. Rerendering the form resets its defaults.
                    "HX-Retarget": "#invite-form-errors",
                    "HX-Reselect": "#invite-form-errors",
                    "HX-Reswap": "outerHTML show:top",
                },
            )

        email_notice = None
        if created and request.form.get("send_email"):
            email_notice = invitation_email.send_invitation(invite, key)
        current_url = request.headers.get("HX-Current-URL") or request.host_url
        parsed_url = urlparse(current_url)
        host_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
        mail_config = invitation_email.settings()
        link = (
            invitation_email.link(invite, mail_config)
            if mail_config.get("public_url")
            else f"{host_url}/j/{invite.code}"
        )
        return render_template(
            "modals/invite.html",
            link=link,
            source_user=source_user,
            reused_pending=reused_pending,
            reused_state=user_server_invites.status(invite) if reused_pending else None,
            created_invite=invite,
            email_notice=email_notice,
            mail_ready=mail_config.get("enabled") == "true",
            email_state=invitation_email.delivery_state(invite),
            email_details=invitation_email.delivery_details(invite),
            email_token=invitation_email.token("email", invite.id),
            server_type=server_type,
            allow_downloads=allow_downloads,
            allow_live_tv=allow_live_tv,
            servers=servers,
            chosen_server_id=target_server.id if target_server else None,
            bundles=bundles,
            ldap_enabled=ldap_enabled,
        )

    # GET → initial render
    from app.models import WizardBundle

    bundles = WizardBundle.query.order_by(WizardBundle.name).all()
    options = {}
    if source_user:
        libraries, pending, blocked = user_server_invites.destination_options(
            source_user, servers
        )
        if not chosen_ids:
            target_server = next(
                (s for s in servers if s.id not in blocked and s.id not in pending),
                next((s for s in servers if s.id not in blocked), first_server),
            )
        try:
            recipient = invitation_email.email_address(source_user.email or "")
        except ValueError:
            recipient = ""
        options = {
            "destination_libraries": libraries,
            "pending": pending,
            "blocked": blocked,
            "recipient": recipient,
            "mail_ready": invitation_email.settings().get("enabled") == "true",
        }
    return render_template(
        "modals/invite.html",
        creation_token=creation_token,
        source_user=source_user,
        **options,
        server_type=server_type,
        allow_downloads=allow_downloads,
        allow_live_tv=allow_live_tv,
        servers=servers,
        chosen_server_id=target_server.id if target_server else None,
        bundles=bundles,
        ldap_enabled=ldap_enabled,
    )


# standalone /invites page (shell around HTMX)
@admin_bp.route("/invites")
@login_required
def invites():
    if not request.headers.get("HX-Request"):
        return redirect(url_for(".dashboard"))
    servers = MediaServer.query.order_by(MediaServer.name).all()
    return render_template("admin/invites.html", servers=servers)


@admin_bp.route("/invite/table", methods=["POST"])
@login_required
def invite_table():
    """
    HTMX partial with status counts and compact, searchable invitation rows.

    Accepts:
      - server filter via POST form data (preferred) or querystring (?server=ID)
      - delete action via querystring (?delete_id=ID)

    Returns the 'tables/invite_card.html' partial.
    """
    # ------------------------------------------------------------------
    # 1. Handle server filter + optional delete action
    # ------------------------------------------------------------------
    server_filter = request.values.get("server", "")
    status_filter = request.values.get("status", "active")
    if status_filter not in ("active", "used", "expired", "all"):
        status_filter = "active"
    query_text = request.values.get("q", "").strip()[:200]
    now = datetime.datetime.now(datetime.UTC)

    if raw_delete_id := request.args.get("delete_id"):
        # Delete by primary key. Deleting by code broke when a code contained a
        # trailing space: the browser strips it from the query string, so the
        # exact-match lookup never matched and the invitation became undeletable.
        #
        # Use an explicit ?delete_id= parameter rather than reusing the old
        # ?delete= (which carried an invite *code*): a stale numeric code from a
        # cached page could otherwise be read as an unrelated invitation *id* and
        # delete the wrong row. Old cached ?delete= requests now simply no-op.
        #
        # Parse defensively — str.isdigit() accepts values int() rejects (e.g.
        # "²") and over-long digit strings hit Python's int-conversion limit,
        # so an unguarded int() would raise and 500. Treat anything unparseable as
        # a no-op.
        try:
            delete_pk = int(raw_delete_id)
        except (TypeError, ValueError):
            delete_pk = None
        if delete_pk is not None:
            invitation = db.session.get(Invitation, delete_pk)
            if invitation:
                # CASCADE handles association-table cleanup
                audit.record(
                    "Invitations",
                    "Invitation deleted",
                    reference=f"Invite #{invitation.id}",
                    staged=True,
                )
                db.session.delete(invitation)
                db.session.commit()

    # ------------------------------------------------------------------
    # 2. Base query (libraries + servers)
    # ------------------------------------------------------------------
    # Use selectinload for the collections. A joinedload of three collections
    # in one SELECT gives a cartesian product (libraries x servers x users).
    query = Invitation.query.options(
        db.selectinload(Invitation.libraries).joinedload(Library.server),
        db.selectinload(Invitation.servers).selectinload(MediaServer.libraries),
        db.selectinload(Invitation.users),
        db.selectinload(Invitation.wizard_bundle),
        db.joinedload(Invitation.used_by),
        db.joinedload(Invitation.server),
    ).order_by(Invitation.created.desc(), Invitation.id.desc())

    # NOTE: If an invitation can point to *multiple* servers,
    # Invitation.server_id won’t filter correctly.
    # Instead join through the association table.
    if server_filter:
        try:
            server_id = int(server_filter)
        except ValueError:
            server_id = None
        if server_id:
            # Restrict to invitations linked to the selected server. Multi-server
            # invites match through the association table (Invitation.servers).
            # Legacy single-server invites have no association rows and carry the
            # server on Invitation.server_id; the rest of the app treats those as
            # `servers or [server]`, so include them here too — but only when they
            # have no association rows, so a stale legacy server_id can't broaden a
            # genuine multi-server invite.
            query = query.filter(
                db.or_(
                    Invitation.servers.any(MediaServer.id == server_id),
                    db.and_(
                        ~Invitation.servers.any(),
                        Invitation.server_id == server_id,
                    ),
                )
            )

            srv = db.session.get(MediaServer, server_id)
            server_type = srv.server_type if srv else None
        else:
            server_type = None
    else:
        server_type = None

    # fallback: default settings when no filter
    if server_type is None:
        server_type_setting = Settings.query.filter_by(key="server_type").first()
        server_type = server_type_setting.value if server_type_setting else None

    if query_text:
        # Literal substring search: SQL wildcard characters in codes/usernames
        # must not silently broaden a search. Include legacy recipients too.
        pattern = (
            "%"
            + query_text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            + "%"
        )
        query = query.filter(
            db.or_(
                Invitation.code.ilike(pattern, escape="\\"),
                Invitation.recipient_name.ilike(pattern, escape="\\"),
                Invitation.recipient_email.ilike(pattern, escape="\\"),
                Invitation.private_note.ilike(pattern, escape="\\"),
                Invitation.users.any(User.username.ilike(pattern, escape="\\")),
                Invitation.used_by.has(User.username.ilike(pattern, escape="\\")),
                db.session.query(EmbyConnectOnboarding.id)
                .filter(
                    EmbyConnectOnboarding.invitation_id == Invitation.id,
                    EmbyConnectOnboarding.username.ilike(pattern, escape="\\"),
                )
                .exists(),
            )
        )

    # Match redemption rules: expiry takes precedence; unlimited links remain
    # usable after redemption. Counts use the same server/search scope as rows.
    expired = db.and_(Invitation.expires.is_not(None), Invitation.expires <= now)
    not_expired = db.or_(Invitation.expires.is_(None), Invitation.expires > now)
    consumed = db.and_(Invitation.used.is_(True), Invitation.unlimited.is_not(True))
    filters = {
        "active": db.and_(not_expired, ~consumed),
        "used": db.and_(not_expired, consumed),
        "expired": expired,
    }
    status_counts = {
        key: query.filter(condition).order_by(None).count()
        for key, condition in filters.items()
    }
    status_counts["all"] = sum(status_counts.values())
    if status_filter != "all":
        query = query.filter(filters[status_filter])

    # Paginate in SQL. The page number comes from the form (hx-vals) or the URL.
    page = max(request.values.get("page", default=1, type=int) or 1, 1)
    total = status_counts[status_filter]
    total_pages = max(math.ceil(total / INVITES_PAGE_SIZE), 1)
    page = min(page, total_pages)
    offset = (page - 1) * INVITES_PAGE_SIZE
    invites = query.offset(offset).limit(INVITES_PAGE_SIZE).all()

    # ------------------------------------------------------------------
    # 3. Build quick lookup: (invite_id, server_id) -> used bool
    # ------------------------------------------------------------------
    # Load only the rows for the invitations on this page.
    flags = {}
    if invites:
        raw_flags = db.session.execute(
            invitation_servers.select().where(
                invitation_servers.c.invite_id.in_([inv.id for inv in invites])
            )
        ).fetchall()
        flags = {(r.invite_id, r.server_id): bool(r.used) for r in raw_flags}

    # Batch saved journals for the visible page; no Emby API calls here.
    setup_attempts = defaultdict(list)
    if invites:
        for attempt in EmbyConnectOnboarding.query.filter(
            EmbyConnectOnboarding.invitation_id.in_([inv.id for inv in invites])
        ).order_by(EmbyConnectOnboarding.id):
            setup_attempts[attempt.invitation_id].append(attempt)

    # ------------------------------------------------------------------
    # 5. Annotate invitations for the template (view-model enrichment)
    # ------------------------------------------------------------------
    mail_config = invitation_email.settings()
    for inv in invites:
        inv.public_invitation_link = (
            invitation_email.link(inv, mail_config)
            if mail_config.get("public_url")
            else ""
        )
        # ---- expiry / expired ----
        if inv.expires:
            if isinstance(inv.expires, str):
                # Try a couple of formats; adjust as needed.
                expires_str = inv.expires  # Store as string for type safety
                for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
                    try:
                        inv.expires = datetime.datetime.strptime(
                            expires_str, fmt
                        ).replace(tzinfo=datetime.UTC)
                        break
                    except ValueError:
                        continue
            # ensure we have a datetime before comparing
            if isinstance(inv.expires, datetime.datetime):
                # Ensure timezone-aware comparison
                expires_aware = (
                    inv.expires
                    if inv.expires.tzinfo
                    else inv.expires.replace(tzinfo=datetime.UTC)
                )
                inv.expired = expires_aware <= now
                inv.rel_expiry = _rel_string(expires_aware, now)  # NEW
            else:
                inv.expired = False
                inv.rel_expiry = _("Unknown")
        else:
            inv.expired = False
            inv.rel_expiry = _("Never")

        # ---- group libraries by server ID (not name, to handle unique lookups) ----
        server_libs: dict[int, list[str]] = {}
        for lib in inv.libraries:
            if not lib.server:  # orphan guard
                continue
            server_libs.setdefault(lib.server.id, []).append(lib.name)
        # Sort names inside each group
        for lst in server_libs.values():
            lst.sort()

        # Store library mapping on invitation (not on shared server objects!)
        inv.server_library_map = server_libs
        inv.display_libraries = sorted(
            {lib.name for lib in inv.libraries if lib.server}
        )

        inv.display_servers = inv.servers or ([inv.server] if inv.server else [])
        inv.display_users = inv.users or ([inv.used_by] if inv.used_by else [])
        inv.has_usage = inv.used or any(
            flags.get((inv.id, srv.id), False) for srv in inv.display_servers
        )
        inv.list_status = (
            "expired"
            if inv.expired
            else "used"
            if inv.used and not inv.unlimited
            else "active"
        )
        inv.emby_setup_status = invitation_status(inv, setup_attempts[inv.id])
        inv.delivery_state = invitation_email.delivery_state(inv)
        inv.delivery_details = invitation_email.delivery_details(inv)
        inv.delivery_token = (
            invitation_email.token("email", inv.id) if inv.recipient_email else None
        )

    # ------------------------------------------------------------------
    # 6. Render partial
    # ------------------------------------------------------------------
    return render_template(
        "tables/invite_card.html",
        server_type=server_type,
        invitations=invites,
        rightnow=now,
        server_filter=server_filter,
        status_filter=status_filter,
        status_counts=status_counts,
        query_text=query_text,
        page=page,
        total=total,
        total_pages=total_pages,
        start_index=offset + 1 if invites else 0,
        end_index=offset + len(invites),
    )


# ----------------------------------------------------------------------
# Helper: tiny relative time formatting
# ----------------------------------------------------------------------
def _rel_string(target: datetime.datetime, now: datetime.datetime) -> str:
    """Return a short relative expiry string: 'in 3d', 'in 5h', 'Expired', etc."""
    if target <= now:
        return _("Expired")
    delta = target - now
    secs = int(delta.total_seconds())
    mins = secs // 60
    hours = mins // 60
    days = hours // 24

    if days >= 2:
        return _("in %(n)d d", n=days)  # e.g. in 3 d
    if days == 1:
        return _("in 1 d")
    if hours >= 1:
        return _("in %(n)d h", n=hours)  # in 5 h
    if mins >= 1:
        return _("in %(n)d m", n=mins)  # in 45 m
    return _("soon")


@admin_bp.post("/invite/<int:invite_id>/email")
@login_required
@limiter.limit("10 per minute")
def email_invitation(invite_id):
    invitation = db.get_or_404(Invitation, invite_id)
    try:
        key = invitation_email.token_key(
            request.form.get("email_token"), "email", invite_id
        )
        notice = invitation_email.send_invitation(invitation, key)
    except ValueError as exc:
        notice = str(exc)
    response = Response(
        render_template(
            "partials/invitation_delivery.html",
            created_invite=invitation,
            email_notice=notice,
            email_state=invitation_email.delivery_state(invitation),
            email_details=invitation_email.delivery_details(invitation),
            email_token=invitation_email.token("email", invite_id),
            delivery_context="modal"
            if request.form.get("delivery_context") == "modal"
            else "list",
        )
    )
    if notice is None:
        response.headers["HX-Trigger-After-Swap"] = "invitationEmailUpdated"
    return response


@admin_bp.get("/invite/<int:invite_id>/delete-modal")
@login_required
def delete_invite_modal(invite_id: int):
    """Show the delete invitation confirmation modal."""
    invitation = db.get_or_404(Invitation, invite_id)
    return render_template("_partials/delete_invite_modal.html", invitation=invitation)


# Users
@admin_bp.route("/users")
@login_required
def users():
    if not request.headers.get("HX-Request"):
        return redirect(url_for(".dashboard"))

    servers = MediaServer.query.order_by(MediaServer.name).all()
    expiring_users = get_expiring_this_week_users()

    # The expired-users history loads lazily from /expired-users/table.
    return render_template(
        "admin/users.html",
        servers=servers,
        expiring_users=expiring_users,
    )


def _display_group_key(identity_id, user_id) -> str:
    """Match the membership used by Manage. Email is only a suggestion."""
    return f"id:{identity_id}" if identity_id else f"user:{user_id}"


def _sort_groups_by_expiry(keys, order, earliest):
    """Sort group keys by the earliest expiry of each group.

    Linked/multi-account identities collapse into one card, so the cards are
    sorted by their earliest expiry. Then the position does not depend on
    which account row the raw query gave first. "Never expires" (None) cards
    go last when ascending and first when descending. The sort is stable.
    """
    if order == "expires_asc":
        return sorted(keys, key=lambda k: (earliest.get(k) is None, earliest.get(k)))
    if order == "expires_desc":
        with_expiry = [k for k in keys if earliest.get(k) is not None]
        without_expiry = [k for k in keys if earliest.get(k) is None]
        with_expiry.sort(key=lambda k: earliest[k], reverse=True)
        return without_expiry + with_expiry
    return keys


@admin_bp.route("/users/table")
@login_required
def users_table():
    server_id = request.args.get("server")
    order = request.args.get("order", "name_asc")
    query_text = request.args.get("q", "").lower()
    page = max(request.args.get("page", default=1, type=int) or 1, 1)

    # 1. Get only the columns that grouping and sorting need, for all users
    #    that match the filters. This is cheap also for thousands of users.
    q = db.session.query(User.id, User.identity_id, User.expires)
    if order in ("invited_asc", "invited_desc"):
        # Join with Invitation to get the invited date for sorting
        q = q.outerjoin(Invitation, User.code == Invitation.code)
    if server_id:
        q = q.filter(User.server_id == int(server_id))
    if query_text:
        like_pattern = f"%{query_text}%"
        q = q.filter(
            db.or_(User.username.ilike(like_pattern), User.email.ilike(like_pattern))
        )

    # sorting (User.id is a tie-breaker, so that pages are stable)
    if order == "name_desc":
        q = q.order_by(db.func.lower(User.username).desc(), User.id)
    elif order == "invited_asc":
        q = q.order_by(Invitation.created.asc().nullslast(), User.id)
    elif order == "invited_desc":
        q = q.order_by(Invitation.created.desc().nullslast(), User.id)
    elif order == "expires_asc":
        q = q.order_by(User.expires.asc().nullslast(), User.id)
    elif order == "expires_desc":
        q = q.order_by(User.expires.desc().nullsfirst(), User.id)
    else:
        q = q.order_by(db.func.lower(User.username), User.id)

    # 2. Group the rows into cards. A card keeps the position of its first row.
    position: dict[int, int] = {}
    groups: dict[str, list[int]] = {}
    earliest: dict[str, datetime.datetime] = {}
    for row in q.all():
        if row.id in position:
            continue  # the outer join can give a user two times
        position[row.id] = len(position)
        key = _display_group_key(row.identity_id, row.id)
        groups.setdefault(key, []).append(row.id)
        if row.expires is not None and (
            key not in earliest or row.expires < earliest[key]
        ):
            earliest[key] = row.expires

    keys = _sort_groups_by_expiry(list(groups), order, earliest)

    # 3. Paginate the cards, not the rows.
    total = len(keys)
    total_pages = max(math.ceil(total / USERS_PAGE_SIZE), 1)
    page = min(page, total_pages)
    offset = (page - 1) * USERS_PAGE_SIZE
    page_keys = keys[offset : offset + USERS_PAGE_SIZE]
    page_ids = [uid for key in page_keys for uid in groups[key]]

    # 4. Load the full rows only for this page. Eager-load the relations that
    #    the cards show, so that the template does not run one query per card.
    users = []
    if page_ids:
        # A filter finds a person. Keep all badges and actions on that person's card.
        identity_ids = [int(key[3:]) for key in page_keys if key.startswith("id:")]
        users = (
            User.query.options(db.joinedload(User.server), db.joinedload(User.identity))
            .filter(db.or_(User.id.in_(page_ids), User.identity_id.in_(identity_ids)))
            .all()
        )
        users.sort(key=lambda u: (position.get(u.id, len(position)), u.id))

    from .account_merge import suggestion_count

    grouped = _group_users_for_display(users)
    rank = {key: idx for idx, key in enumerate(page_keys)}
    grouped.sort(key=lambda u: rank.get(_display_group_key(u.identity_id, u.id), 0))

    return render_template(
        "tables/user_card.html",
        users=grouped,
        suggestion_count=suggestion_count(),
        conflict_count=len(portal_auth.portal_conflicts()),
        page=page,
        total=total,
        total_pages=total_pages,
        start_index=offset + 1 if grouped else 0,
        end_index=offset + len(grouped),
    )


@admin_bp.route("/user/<int:db_id>", methods=["GET", "POST"])
@login_required
def user_detail(db_id: int):
    """Edit a person in the shared account dialog or save a single field."""
    user = db.get_or_404(User, db_id)

    if request.method == "POST":
        # Handle per-server expiry updates
        # Only update fields that are actually present in the form to avoid
        # clearing fields that weren't submitted

        # Update the e-mail only if present in form. Wizarr keeps it and does
        # not send it to the media server.
        if "email" in request.form:
            try:
                editable = editable_email_accounts(user)
                previous = {u.id: u.email for u in editable}
                set_user_email(user, request.form["email"])
                # Changing back to a previously approved email must not revive
                # a stale grant and block the mailbox's current owner.
                for u in editable:
                    if previous[u.id] != u.email and portal_auth.portal_granted(u):
                        portal_auth.grant_portal([u], False)
                        audit.record(
                            "Administration",
                            "Portal revoked",
                            [u],
                            reason="Email changed",
                            staged=True,
                        )
            except InvalidEmailError:
                return _invalid_email_response()

        # Update expiry only if present in form
        if "expires" in request.form:
            raw_expires = request.form.get("expires")
            if raw_expires:
                # The datetime-local input is rendered in local time, so read
                # it back as local time and store UTC.
                user.expires = local_to_utc(
                    datetime.datetime.fromisoformat(raw_expires)
                )
            else:
                user.expires = None

        # Update notes only if present in form
        if "notes" in request.form:
            user.notes = request.form.get("notes", "")

        # NOTE: We intentionally do NOT update server-specific expiry here.
        # Server-specific expiry in invitation_servers is meant for multi-server invitations
        # where the same user has different expiry dates on different servers.
        # When editing a user's expiry from the UI, we only want to affect this specific
        # user, not future users who might be created from the same invitation code.
        # The server-specific expiry should only be set during invitation creation,
        # not during individual user editing.

        audit.record("Administration", "User edited", [user], staged=True)
        db.session.commit()

        response = Response("")
        if "email" in request.form:
            from .account_merge import matches_for

            if matches_for(user):
                response.headers["X-Merge-Review"] = url_for(
                    "admin.merge_accounts", uids=user.id
                )
        response.headers["HX-Trigger"] = (
            "refreshUserTable"
            if request.form.get("inline") == "1"
            else "closeModal, refreshUserTable"
        )
        return response

    related_users = list(user.identity.accounts) if user.identity else [user]

    # Pre-load libraries for each user to avoid client-side fetching
    user_libraries_map = {}
    for related_user in related_users:
        if related_user.server:
            libraries = (
                Library.query.filter_by(server_id=related_user.server.id, enabled=True)
                .order_by(Library.name)
                .all()
            )
            accessible_libraries = related_user.get_accessible_libraries()
            user_libraries_map[related_user.id] = {
                "libraries": libraries,
                "accessible_libraries": accessible_libraries or [],
            }
        else:
            user_libraries_map[related_user.id] = {
                "libraries": [],
                "accessible_libraries": [],
            }

    return render_template(
        "admin/user_details_modal.html",
        editing=True,
        join_date=user.identity.created_at if user.identity else None,
        user=user,
        related_users=related_users,
        user_libraries_map=user_libraries_map,
        email_editable=bool(editable_email_accounts(user)),
        email_value=current_email(user),
    )


def _invalid_email_response() -> Response:
    """Show the e-mail error in the user modal and keep the modal open."""
    message = escape(_("Enter a valid email address, or leave the field empty."))
    response = Response(message)
    response.headers["HX-Retarget"] = "#user-email-error"
    response.headers["HX-Reswap"] = "innerHTML"
    return response


@admin_bp.route("/user/<int:db_id>/libraries", methods=["GET"])
@login_required
def user_libraries(db_id: int):
    """Return available libraries for the user's server as JSON."""
    user = db.get_or_404(User, db_id)

    if not user.server:
        return jsonify({"libraries": [], "accessible_libraries": []}), 200

    try:
        # Get all enabled libraries for this server
        libraries = (
            Library.query.filter_by(server_id=user.server.id, enabled=True)
            .order_by(Library.name)
            .all()
        )

        # Get user's current accessible libraries
        # If accessible_libraries column is NULL, user has access to all libraries
        accessible_libraries = user.get_accessible_libraries()

        # Return empty list if None (meaning all libraries accessible)
        if accessible_libraries is None:
            accessible_libraries = []

        logging.info(
            f"Loading libraries for user {user.username} (ID: {db_id}): "
            f"{len(libraries)} total libraries, "
            f"accessible: {accessible_libraries or 'all'}"
        )

        return jsonify(
            {
                "libraries": [{"id": lib.id, "name": lib.name} for lib in libraries],
                "accessible_libraries": accessible_libraries,
            }
        ), 200
    except Exception as exc:
        logging.error(f"Failed to load libraries for user {db_id}: {exc}")
        return jsonify({"error": str(exc)}), 500


@admin_bp.route("/user/<int:db_id>/permissions", methods=["POST"])
@login_required
def update_user_permissions(db_id: int):
    """Save only permissions supported by this server's adapter."""
    user = db.get_or_404(User, db_id)
    permission = request.form.get("permission_type")
    value = request.form.get("enabled")
    supported = {
        "allow_downloads": {"plex", "emby", "jellyfin", "audiobookshelf"},
        "allow_live_tv": {"plex", "emby", "jellyfin"},
        "allow_camera_upload": {"plex"},
    }
    if (
        not user.server
        or user.server.server_type not in supported.get(permission, ())
        or value not in ("true", "false")
    ):
        return Response(_("Invalid permission or value."), 400, mimetype="text/plain")

    permissions = {key: bool(getattr(user, key)) for key in supported}
    permissions[permission] = value == "true"
    return _save_server_access(
        user,
        lambda client, identifier: client.update_user_permissions(
            identifier, permissions
        ),
        lambda: setattr(user, permission, permissions[permission]),
    )


@admin_bp.route("/user/<int:db_id>/libraries", methods=["POST"])
@login_required
def update_user_libraries(db_id: int):
    """Only an explicit 'all' may expand access to every library."""
    user = db.get_or_404(User, db_id)
    if not user.server:
        return Response(_("No server linked."), 400, mimetype="text/plain")

    mode = request.form.get("access_mode", "selected")
    names = None
    if mode == "selected":
        try:
            ids = {int(value) for value in request.form.getlist("library_ids[]")}
        except ValueError:
            ids = set()
        if not ids or any(not 0 < value < 2**63 for value in ids):
            return Response(
                _("Choose at least one library."), 400, mimetype="text/plain"
            )

        # Adapters look up libraries by name. Reject duplicate names, including
        # disabled matches, because a single checkbox would grant both.
        libraries = Library.query.filter_by(server_id=user.server_id).all()
        names = sorted(lib.name for lib in libraries if lib.id in ids and lib.enabled)
        if len(names) != len(ids) or any(
            lib.name in names and lib.id not in ids for lib in libraries
        ):
            return Response(
                _(
                    "Library selection is invalid or ambiguous. Refresh libraries and try again."
                ),
                400,
                mimetype="text/plain",
            )
    elif mode != "all":
        return Response(_("Invalid library access mode."), 400, mimetype="text/plain")

    return _save_server_access(
        user,
        lambda client, identifier: client.update_user_libraries(identifier, names),
        lambda: user.set_accessible_libraries(names),
    )


def _save_server_access(user, update_remote, update_local):
    """Publish to the server first so a rejected change never enters the cache."""
    from app.services.media.service import get_client_for_media_server

    identifier = user.email if user.server.server_type == "plex" else user.token
    if not identifier:
        return Response(
            _("Refresh the server account before editing access."),
            400,
            mimetype="text/plain",
        )
    try:
        saved = update_remote(get_client_for_media_server(user.server), identifier)
    except Exception:
        logging.warning("Could not confirm server access update for user %s", user.id)
        saved = False
    if not saved:
        db.session.rollback()
        return Response(
            _(
                "The media server did not confirm this change. Check the server and try again."
            ),
            502,
            mimetype="text/plain",
        )

    try:
        update_local()
        audit.record(
            "Administration",
            "Libraries updated"
            if request.endpoint == "admin.update_user_libraries"
            else "Permissions updated",
            [user],
            staged=True,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        return Response(
            _(
                "The server updated access, but Wizarr could not save it. Refresh server users."
            ),
            500,
            mimetype="text/plain",
        )
    return Response("", headers={"HX-Trigger": "refreshUserTable"})


@admin_bp.post("/invite/scan-libraries")
@login_required
def invite_scan_libraries():
    """Scan libraries for one or multiple selected servers and return grouped checkboxes."""

    from app.models import Library, MediaServer

    # Accept either multi-select checkboxes (server_ids) or legacy single server_id
    ids = request.form.getlist("server_ids") or []
    if not ids and request.form.get("server_id"):
        ids = [request.form.get("server_id")]

    if not ids:
        return '<div class="text-red-500">No server selected</div>', 400

    servers = MediaServer.query.filter(MediaServer.id.in_(ids)).all()
    if not servers:
        return '<div class="text-red-500">Invalid server(s)</div>', 400

    server_libs: dict[int, list[Library]] = {}
    single_destination = request.form.get("destination_picker") == "1"
    if single_destination and len(servers) != 1:
        abort(400)

    for server in servers:
        try:
            raw, authoritative = scan_libraries_for_server(server)
        except Exception as exc:
            logging.warning("Library scan failed for %s: %s", server.name, exc)
            raw, authoritative = [], False

        # Upsert scanned libraries, preserving each row's enabled flag (the admin's
        # saved default, rendered by the checkbox partial) and invite associations.
        upsert_scanned_libraries(server, raw, authoritative=authoritative)

        # Flush so the temporary changes are visible for listing
        db.session.flush()
        library_query = Library.query.filter_by(server_id=server.id)
        if single_destination or request.form.get("enabled_only") == "true":
            library_query = library_query.filter_by(enabled=True)
        server_libs[server.id] = library_query.order_by(Library.name).all()

    db.session.commit()

    if single_destination:
        server = servers[0]
        return render_template(
            "partials/destination_libraries.html",
            s=server,
            libs=server_libs[server.id],
            selected=set(request.form.getlist("libraries"))
            if request.form.get("library_picker_used")
            else None,
            refreshed=True,
            scan_available=bool(raw),
        )
    return render_template(
        "partials/server_library_picker.html", servers=servers, server_libs=server_libs
    )


@admin_bp.route("/users/merge", methods=["GET", "POST"])
@login_required
def merge_accounts():
    from .account_merge import manage_accounts

    return manage_accounts()


@admin_bp.post("/users/bulk-delete")
@login_required
def bulk_delete_users():
    ids = request.form.getlist("uids")
    for uid in ids:
        delete_user(int(uid))

    # Trigger user table refresh to preserve filters/sorting
    response = Response("")
    response.headers["HX-Trigger"] = "refreshUserTable"
    return response


@admin_bp.post("/users/<int:user_id>/remove-from-server/<int:server_id>")
@login_required
def remove_user_from_server_endpoint(user_id: int, server_id: int):
    """Remove a user from a specific server while preserving other server accounts."""
    from app.services.media.service import remove_user_from_server

    success = remove_user_from_server(user_id, server_id)

    if success:
        # Trigger user table refresh to show updated server badges
        response = Response("")
        response.headers["HX-Trigger"] = "refreshUserTable"
        return response
    # Return error response
    return Response("User or server not found", status=404)


@admin_bp.get("/users/<int:user_id>/delete-modal")
@login_required
def delete_user_modal(user_id: int):
    """Show the delete user confirmation modal."""
    # Find the user and all their accounts (if grouped by identity)
    user = db.get_or_404(User, user_id)

    # Get all accounts for this user (via identity or just the user itself)
    if user.identity_id:
        # User is part of an identity - get all accounts for this identity
        accounts = User.query.filter_by(identity_id=user.identity_id).all()
        display_name = user.identity.primary_username or user.username
        user_email = user.identity.primary_email or user.email
    else:
        # Standalone user
        accounts = [user]
        display_name = user.username
        user_email = user.email

    return render_template(
        "_partials/delete_user_modal.html",
        accounts=accounts,
        display_name=display_name,
        user_email=user_email,
    )


@admin_bp.post("/users/process-deletion")
@login_required
def process_user_deletion():
    """Process the user deletion based on selected server accounts."""
    selected_accounts = request.form.getlist("server_accounts")

    if not selected_accounts:
        return Response("No accounts selected", status=400)

    # Remove users from their respective servers
    for account_id in selected_accounts:
        delete_user(int(account_id))

    # Trigger user table refresh
    response = Response("")
    response.headers["HX-Trigger"] = "refreshUserTable,closeModal"
    return response


@admin_bp.get("/users/<int:user_id>/reset-password-modal")
@login_required
def reset_password_modal(user_id: int):
    """Show the password reset link modal with option to generate or view existing token."""
    from datetime import UTC, datetime

    user = db.get_or_404(User, user_id)

    # Check for existing valid (unused and not expired) tokens
    existing_token = (
        PasswordResetToken.query.filter_by(user_id=user.id, used=False)
        .filter(PasswordResetToken.expires_at > datetime.now(UTC))
        .order_by(PasswordResetToken.created_at.desc())
        .first()
    )

    # Validate the token is still valid
    if existing_token and existing_token.is_valid():
        # Token exists and is valid - show it
        reset_path = f"/reset/{existing_token.code}"
        reset_url = request.url_root.rstrip("/") + reset_path
        expires_at = existing_token.expires_at.strftime("%Y-%m-%d %H:%M UTC")

        return render_template(
            "modals/password-reset-link.html",
            username=user.username,
            reset_url=reset_url,
            code=existing_token.code,
            expires_at=expires_at,
            has_token=True,
        )
    # No valid token - show generate button
    return render_template(
        "modals/password-reset-link.html",
        username=user.username,
        user_id=user.id,
        has_token=False,
    )


@admin_bp.post("/users/<int:user_id>/generate-reset-link")
@login_required
def generate_reset_link(user_id: int):
    """Generate a new password reset token and return the updated modal."""
    import traceback

    from app.services.password_reset import create_reset_token

    user = db.get_or_404(User, user_id)

    try:
        token = create_reset_token(user.id)
        if not token:
            return render_template(
                "modals/password-reset-link.html",
                error="Failed to create password reset token",
                username=user.username,
                user_id=user.id,
                has_token=False,
            ), 500

        audit.record("Administration", "Password reset link created", [user])
        # Generate the full reset URL
        reset_path = f"/reset/{token.code}"
        reset_url = request.url_root.rstrip("/") + reset_path

        # Format expiry time
        expires_at = token.expires_at.strftime("%Y-%m-%d %H:%M UTC")

        return render_template(
            "modals/password-reset-link.html",
            username=user.username,
            reset_url=reset_url,
            code=token.code,
            expires_at=expires_at,
            has_token=True,
        )

    except Exception as e:
        logging.error("Error creating reset token for user %s: %s", user_id, str(e))
        logging.error(
            "Traceback for user %s (username: %s):\n%s",
            user_id,
            user.username,
            traceback.format_exc(),
        )
        return render_template(
            "modals/password-reset-link.html",
            error="Internal server error",
            username=user.username,
            user_id=user.id,
            has_token=False,
        ), 500


# Helper: group and enrich users for display
def _group_users_for_display(user_list):
    """Collapse multiple User rows into primary cards.

    The grouping rules are in `_display_group_key`. The cards keep the order
    of the first row of each group in `user_list`.
    """

    groups: dict[str, list] = {}
    for u in user_list:
        groups.setdefault(_display_group_key(u.identity_id, u.id), []).append(u)

    # Get the invitation dates for all invite codes in one query, not one
    # query per user. For a code that more than one invitation has, use the
    # first invitation (lowest id), as the old per-user .first() lookup did.
    codes = {u.code for u in user_list if u.code and u.code not in _PLACEHOLDER_CODES}
    invited_by_code: dict[str, datetime.datetime] = {}
    if codes:
        rows = (
            db.session.query(Invitation.code, Invitation.created)
            .filter(Invitation.code.in_(codes))
            .order_by(Invitation.id)
        )
        for inv_code, created in rows:
            invited_by_code.setdefault(inv_code, created)

    cards = []
    for lst in groups.values():
        primary = primary_account(lst)
        photo = next((a.photo for a in lst if a.photo), None)
        expire_dates = [a.expires for a in lst if a.expires]
        expires = min(expire_dates) if expire_dates else None
        code = next(
            (a.code for a in lst if a.code and a.code not in _PLACEHOLDER_CODES), ""
        )
        allow_sync = any(getattr(a, "allowSync", False) for a in lst)

        # Get the invitation date from the earliest invite code
        invited_dates = [
            invited_by_code[a.code] for a in lst if invited_by_code.get(a.code)
        ]
        invited_date = min(invited_dates) if invited_dates else None

        primary.accounts = lst
        # photo and code are mapped columns. Set them as committed values, so
        # that the session does not see a change and never writes them back
        # (an autoflush would send an UPDATE and lock the SQLite database).
        set_committed_value(primary, "photo", photo or primary.photo)
        set_committed_value(primary, "code", code)
        primary.earliest_expires = expires
        primary.allowSync = allow_sync
        primary.invited_date = invited_date
        # Note: allow_downloads and allow_live_tv are properties - no need to set them
        cards.append(primary)
    return cards


@admin_bp.route("/user/<int:db_id>/details")
@login_required
def user_details_modal(db_id: int):
    """Show the linked accounts and their individual portal controls."""
    from app.services.user_details import UserDetailsService

    service = UserDetailsService()
    details = service.get_user_details(db_id)

    return render_template(
        "admin/user_details_modal.html",
        user=details.user,
        join_date=details.join_date,
        editing=False,
        accounts_info=details.accounts_info,
        recent_activity=audit_log.person_events(details.user).limit(5).all(),
        portal_auth=portal_auth,
        source_invites=user_server_invites.history(details.user),
        source_invite_status=user_server_invites.status,
    )


# ──────────────────────────────────────────────────────────────────────
# Identity nickname editor


@admin_bp.route("/identity/<int:identity_id>", methods=["GET", "POST"])
@login_required
def edit_identity(identity_id):
    """Create / update a nickname for an Identity row via HTMX modal."""
    from app.models import Identity

    identity = db.get_or_404(Identity, identity_id)
    return _nickname_editor(
        identity, url_for("admin.edit_identity", identity_id=identity.id)
    )


@admin_bp.route("/user/<int:user_id>/nickname", methods=["GET", "POST"])
@login_required
def edit_user_nickname(user_id):
    """Nickname editor for any user, including one with no Identity yet.

    A standalone account may have no identity to keep a nickname on.
    Saving a nickname gives that user an Identity; opening the editor or
    saving an empty name does not.
    """
    from app.models import Identity

    user = db.get_or_404(User, user_id)
    identity = user.identity or Identity(
        primary_email=user.email, primary_username=user.username
    )
    return _nickname_editor(
        identity,
        url_for("admin.edit_user_nickname", user_id=user.id),
        user=user,
    )


def _nickname_editor(identity, form_action, user=None):
    if request.method == "POST":
        nickname = request.form.get("nickname", "").strip() or None
        if identity.id is not None or nickname:
            identity.nickname = nickname
            if user is not None and user.identity is None:
                user.identity = identity
                db.session.add(identity)
            audit.record(
                "Administration", "Nickname updated", identity.accounts, staged=True
            )
            db.session.commit()

        # Close the modal and refresh the user table to preserve filters/sorting
        response = Response("")
        response.headers["HX-Trigger"] = "closeModal, refreshUserTable"
        return response

    # GET → return modal form
    return render_template(
        "modals/edit-identity.html", identity=identity, form_action=form_action
    )


# HTMX endpoint for latest accepted invitations card
@admin_bp.route("/accepted-invites-card")
@login_required
def accepted_invites_card():
    """Return a paginated card with the most recent accepted invitations."""

    page = request.args.get("page", default=1, type=int) or 1
    page = max(page, 1)

    server_count = MediaServer.query.count()
    per_page = max(server_count * 3, 3)

    # --- build a sub-query that also covers multi-server invites -------------
    # For invites that target multiple servers, the ``Invitation.used`` flag
    # reflects the *primary* invite only.  To catch per-server acceptances we
    # fall back to the association table and treat any row with
    # ``invitation_servers.used = True`` as an acceptance.
    from sqlalchemy import or_, select

    # ``Invitation.used`` covers the common case.  For the association table we
    # gather the *invite_id* values that are marked used.
    # Build a *select()* of invite IDs that were accepted via the
    # ``invitation_servers`` association table.  Using an explicit *select()*
    # avoids SQLAlchemy 2.x warnings about implicit coercion of Subquery
    # objects when used inside ``IN ( ... )`` clauses.
    used_invite_ids = select(invitation_servers.c.invite_id).where(
        invitation_servers.c.used.is_(True)
    )

    # Query user-invitation pairs with proper timestamp ordering
    # This ensures pagination counts actual displayed entries, not just invitations
    # Use the invitation_users.used_at timestamp (individual user's acceptance time)
    # instead of Invitation.used_at (first acceptance time) to properly handle
    # unlimited invitations where multiple users can use the same invite code

    user_invite_pairs = (
        db.session.query(
            User.id,
            invitation_users.c.used_at.label("joined_at"),
        )
        .join(invitation_users, User.id == invitation_users.c.user_id)
        .join(Invitation, Invitation.id == invitation_users.c.invite_id)
        .filter(or_(Invitation.used.is_(True), Invitation.id.in_(used_invite_ids)))
    )

    # Count in SQL and load only the rows of the current page.
    total = user_invite_pairs.count()

    if total == 0:
        page = 1
        total_pages = 1
        offset = 0
        recent_users = []
    else:
        total_pages = max(math.ceil(total / per_page), 1)
        page = min(page, total_pages)
        offset = (page - 1) * per_page
        paginated_pairs = (
            user_invite_pairs.order_by(
                invitation_users.c.used_at.desc(), User.id.desc()
            )
            .offset(offset)
            .limit(per_page)
            .all()
        )

        # Load full User objects for the paginated results
        user_ids = [pair.id for pair in paginated_pairs]
        recent_users = (
            User.query.filter(User.id.in_(user_ids))
            .options(db.joinedload(User.server))
            .all()
        )

        # Create a dict to attach timestamps and sort users to match the pagination order
        timestamps = {pair.id: pair.joined_at for pair in paginated_pairs}
        user_order = {pair.id: idx for idx, pair in enumerate(paginated_pairs)}
        recent_users.sort(key=lambda u: user_order.get(u.id, 999))
        for user in recent_users:
            user.joined_at = timestamps.get(user.id)

    start_index = offset + 1 if total else 0
    end_index = offset + len(recent_users)

    return render_template(
        "admin/accepted_invites_card.html",
        recent_users=recent_users,
        page=page,
        per_page=per_page,
        total=total,
        total_pages=total_pages,
        start_index=start_index,
        end_index=end_index,
        server_count=server_count,
    )


# HTMX endpoint for server health card
@admin_bp.route("/server-health-card")
@login_required
def server_health_card():
    """Return a card showing health status of all media servers."""
    try:
        # Get the health data in-process. An HTTP request back to this server
        # used a second worker thread, and it kept running after a timeout.
        from app.services.media.service import get_all_server_health

        all_stats = get_all_server_health()
        sessions = get_now_playing_all_servers()

        # The health dict has int server ids as keys. Use string keys for the
        # session counts, so that int and str ids give the same key.
        active_counts = defaultdict(int)
        transcoding_counts = defaultdict(int)
        for session in sessions:
            server_key = session.get("server_id")
            if server_key is None:
                continue
            key = str(server_key)
            active_counts[key] += 1
            transcoding_info = session.get("transcoding_info") or {}
            if isinstance(transcoding_info, dict) and transcoding_info.get(
                "is_transcoding"
            ):
                transcoding_counts[key] += 1

        server_health = []

        for server_id, stats in all_stats.items():
            # ----------------------
            # Improved offline detection: even if no explicit "error" key
            # an unreachable REST backend returns *empty* server_stats.  We
            # therefore mark the server online only when we have *some*
            # server_stats content in addition to the absence of "error".
            # ----------------------

            server_stats = stats.get("server_stats", {}) or {}
            user_stats = stats.get("user_stats", {}) or {}

            is_online = ("error" not in stats) and bool(server_stats)
            server_key = str(server_id)

            server_info = {
                "id": server_id,
                "name": stats.get("server_name", "Unknown"),
                "type": stats.get("server_type", "unknown"),
                "online": is_online,
                "error": stats.get("error", None),
            }

            if is_online:
                active_sessions = active_counts.get(
                    server_key, user_stats.get("active_sessions", 0)
                )
                transcoding_sessions = transcoding_counts.get(
                    server_key, server_stats.get("transcoding_sessions", 0)
                )

                server_info.update(
                    {
                        "version": server_stats.get("version", "Unknown"),
                        "active_sessions": active_sessions,
                        "transcoding": transcoding_sessions,
                        "total_users": user_stats.get("total_users", 0),
                    }
                )

            server_health.append(server_info)

        # Sort by online status and name
        server_health.sort(key=lambda x: (not x["online"], x["name"]))

        return render_template(
            "admin/server_health_card.html", servers=server_health, success=True
        )

    except Exception as e:
        return render_template(
            "admin/server_health_card.html", success=False, error=f"Error: {e!s}"
        )


@admin_bp.route("/expired-users/table")
@login_required
def expired_users_table():
    """Return the expired-users history, one chunk at a time.

    Without ``offset`` (or with 0) the route returns the full card with the
    first chunk. With a positive ``offset`` it returns only the next rows and
    a new "show more" button, which the old button replaces.
    """
    offset = max(request.args.get("offset", default=0, type=int) or 0, 0)
    rows_only = offset > 0
    try:
        total = ExpiredUser.query.count()
        expired_users = (
            ExpiredUser.query.options(db.joinedload(ExpiredUser.server))
            .order_by(ExpiredUser.deleted_at.desc(), ExpiredUser.id.desc())
            .offset(offset)
            .limit(EXPIRED_USERS_PAGE_SIZE)
            .all()
        )
        next_offset = offset + len(expired_users)
        return render_template(
            "tables/expired_user_card.html",
            expired_users=expired_users,
            total=total,
            next_offset=next_offset if next_offset < total else None,
            rows_only=rows_only,
        )
    except Exception as e:
        logging.error(f"Failed to get expired users: {e}")
        return render_template(
            "tables/expired_user_card.html",
            expired_users=[],
            total=0,
            next_offset=None,
            rows_only=rows_only,
            error=str(e),
        )


@admin_bp.route("/expiring-users/table")
@login_required
def expiring_users_table():
    """Return a table of users expiring within the next week."""
    try:
        expiring_users = get_expiring_this_week_users()
        return render_template(
            "tables/expiring_user_card.html", expiring_users=expiring_users
        )
    except Exception as e:
        logging.error(f"Failed to get expiring users: {e}")
        return render_template(
            "tables/expiring_user_card.html", expiring_users=[], error=str(e)
        )


@admin_bp.post("/hx/users/sync")
@login_required
def sync_users():
    """Sync users from media servers when the local copy is old.

    The Users page calls this route on each visit (a POST, because a sync
    writes to the database). The service syncs a server only when its last
    sync is older than the maximum age, or when the request has ``force=1``
    (the "Sync" button). The response sends the ``refreshUserTable`` trigger
    only when a sync ran, so the table does not render again when nothing
    changed.
    """
    from app.services.media.service import sync_users as sync_media_users

    force = request.values.get("force", "").lower() in ("1", "true", "yes", "on")
    try:
        server_id = request.values.get("server")

        if server_id:
            srv = db.session.get(MediaServer, int(server_id))
            synced = bool(srv) and sync_media_users(srv, force=force)
        else:
            synced = sync_media_users(force=force)

        response = Response("", status=200)
        if synced:
            response.headers["HX-Trigger"] = "refreshUserTable"
        return response
    except Exception as exc:
        logging.error("sync users failed: %s", exc)
        return (
            '{"status": "error", "message": "Sync failed"}',
            500,
            {"Content-Type": "application/json"},
        )


@admin_bp.route("/activity")
@login_required
def activity():
    return redirect(url_for("activity.activity_dashboard"))


@admin_bp.route("/user/<int:db_id>/emby-lan-visibility", methods=["GET", "POST"])
@login_required
@limiter.limit("30 per minute", methods=["POST"])
def emby_lan_visibility(db_id: int):
    """Read back the exact Emby account before claiming a visibility change."""
    from app.services.emby_visibility import EmbyVisibilityError, visibility

    user = db.get_or_404(User, db_id)
    if not user.server or user.server.server_type != "emby":
        abort(400)
    hidden = None
    error = None
    saved = False
    try:
        desired = None
        if request.method == "POST":
            value = request.form.get("hidden")
            if value not in ("true", "false"):
                raise EmbyVisibilityError("Choose Hidden or Visible before saving.")
            desired = value == "true"
        hidden = visibility(user, desired)
        saved = request.method == "POST"
    except EmbyVisibilityError as exc:
        error = str(exc)
    return render_template(
        "admin/emby_lan_visibility.html",
        visibility_user=user,
        hidden=hidden,
        visibility_error=error,
        visibility_saved=saved,
    )


@admin_bp.route("/invitation/<int:invite_id>/emby-diagnostics", methods=["GET", "POST"])
@login_required
@limiter.limit("10 per minute", methods=["POST"])
def emby_diagnostics(invite_id: int):
    """Inspect setup journals and optionally probe API access without retrying setup."""
    from app.services.emby_connect import emby_server
    from app.services.emby_diagnostics import (
        probe_server,
        safe_description,
        safe_http_status,
        stage_description,
    )

    invite = db.get_or_404(Invitation, invite_id)
    attempts = (
        EmbyConnectOnboarding.query.filter_by(invitation_id=invite.id)
        .order_by(EmbyConnectOnboarding.id.desc())
        .all()
    )
    target = None
    target_error = None
    try:
        target = emby_server(invite)
    except ValueError:
        target_error = (
            "Connection checks require an invitation for one Emby server without LDAP."
        )
    if target and any(attempt.server_id != target.id for attempt in attempts):
        target_error = "A saved setup belongs to a different server. Review the invitation configuration before checking or retrying setup."
    diagnostics = [
        {
            "reference": f"EC-{attempt.id}",
            "state": attempt.state,
            "has_local_id": bool(attempt.external_user_id),
            "link_pending": attempt.link_is_pending,
            "new_connect_invitation": attempt.link_is_new_user_invitation,
            "stage": stage_description(attempt.diagnostic_stage),
            "failure": safe_description(
                attempt.diagnostic_code, attempt.diagnostic_http_status
            )
            if attempt.diagnostic_code
            else None,
            "http_status": safe_http_status(attempt.diagnostic_http_status),
            "failed_at": attempt.diagnostic_at,
            "last_checked_at": attempt.last_checked_at,
        }
        for attempt in attempts
    ]
    probe = (
        probe_server(target) if request.method == "POST" and not target_error else None
    )
    return render_template(
        "admin/emby_diagnostics.html",
        diagnostics_invite=invite,
        diagnostics=diagnostics,
        diagnostics_target_error=target_error,
        diagnostics_probe=probe,
    )


@admin_bp.get("/invitation/<int:invite_id>/emby-status")
@login_required
def emby_setup_status(invite_id: int):
    """Refresh saved invitation progress without contacting a media server."""
    invite = db.get_or_404(Invitation, invite_id)
    attempts = (
        EmbyConnectOnboarding.query.filter_by(invitation_id=invite.id)
        .order_by(EmbyConnectOnboarding.id)
        .all()
    )
    status = invitation_status(invite, attempts)
    if status is None:
        abort(404)
    response = Response(
        render_template(
            "admin/emby_setup_status.html",
            status_invite=invite,
            setup_status=status,
            status_refresh=True,
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _emby_status_subject(db_id, binding):
    """Do not render controls for a deleted or rebound account after a live read."""
    from sqlalchemy.orm.exc import ObjectDeletedError

    try:
        user = db.session.get(User, db_id, populate_existing=True)
        if user is None:
            abort(404)
        server = (
            db.session.get(MediaServer, user.server_id, populate_existing=True)
            if user.server_id
            else None
        )
        if (
            (user.server_id, user.token) != binding
            or not server
            or server.server_type != "emby"
        ):
            abort(400)
        return user
    except ObjectDeletedError:
        abort(404)


@admin_bp.route("/user/<int:db_id>/emby-connect-setup", methods=["GET", "POST"])
@login_required
@limiter.limit("20 per minute", methods=["POST"])
def emby_connect_setup(db_id: int):
    """Explicit setup issuance, mail, and revocation for an existing Emby user."""
    from app.models import EmbyConnectSetup
    from app.services import emby_setup_email, emby_setup_links
    from app.services.emby_account_status import check_user
    from app.services.emby_admin_status import attempt_status
    from app.services.emby_diagnostics import (
        safe_description,
        safe_http_status,
        stage_description,
    )

    user = db.get_or_404(User, db_id)
    binding = (user.server_id, user.token)
    try:
        current_key = emby_setup_links.target_key(user)
    except ValueError:
        abort(400)
    error = None
    notice = None
    selected = None
    recipient = request.form.get("recipient_email", user.email or "")
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action in {"generate", "generate_verify"}:
                verification = action == "generate_verify"
                purpose = (
                    "emby-setup-verify-create" if verification else "emby-setup-create"
                )
                key = invitation_email.token_key(
                    request.form.get("action_token"), purpose, user.id
                )
                selected = emby_setup_links.create_or_reuse(
                    user, key, recipient, verification=verification
                )
                notice = "Setup record shown below. Existing account permissions and password are unchanged."
            elif action in {"send", "send_verify", "revoke"}:
                selected = db.get_or_404(
                    EmbyConnectSetup, request.form.get("setup_id", type=int)
                )
                if selected not in emby_setup_links.history(user):
                    abort(404)
                purpose = {
                    "send": "emby-setup-email",
                    "send_verify": "emby-setup-verify-email",
                    "revoke": "emby-setup-revoke",
                }[action]
                key = invitation_email.token_key(
                    request.form.get("action_token"), purpose, selected.id
                )
                if action in {"send", "send_verify"}:
                    if (
                        selected.active_key != current_key
                        or selected.revoked_at
                        or not emby_setup_links.is_current_target(selected, user)
                    ):
                        raise ValueError(
                            "This setup link is no longer active for the selected account."
                        )
                    error = emby_setup_email.send_setup(
                        selected, key, verification=action == "send_verify"
                    )
                    if not error:
                        notice = "Email submission finished. Check the delivery status below; SMTP acceptance does not confirm inbox delivery."
                else:
                    emby_setup_links.revoke(selected)
                    notice = "Setup link revoked. The Emby account and its Connect link were not changed."
            else:
                abort(400)
        except ValueError as exc:
            error = str(exc)
    live_status = check_user(user)
    user = _emby_status_subject(db_id, binding)
    entries = []
    verification_mode = not live_status["can_setup"] and live_status["can_verify"]
    generation_allowed = live_status["can_setup"] or live_status["can_verify"]
    generation_error = None
    for setup in emby_setup_links.history(user):
        normal_allowed = verification_allowed = False
        eligibility_errors = {}
        if setup.active_key == current_key:
            for verification in (False, True):
                try:
                    emby_setup_links.validate_setup(
                        setup, user, live_status, verification=verification
                    )
                except ValueError as exc:
                    eligibility_errors[verification] = str(exc)
                    continue
                if verification:
                    verification_allowed = True
                else:
                    normal_allowed = True
        if setup.active_key == current_key and generation_allowed:
            generation_allowed = (
                verification_allowed if verification_mode else normal_allowed
            )
            if not generation_allowed:
                generation_error = eligibility_errors.get(verification_mode)
        progress = attempt_status(setup)
        progress["reference"] = f"ECS-{setup.id}"
        target_valid = emby_setup_links.is_current_target(setup, user)
        if not target_valid:
            progress["label"] = "Account changed — review"
            progress["detail"] = (
                "This setup no longer matches an existing account record. Revoke this link before generating a replacement."
            )
        elif setup.state == "complete":
            progress["detail"] = (
                "Connect access was verified for this existing Emby account."
            )
        expired = setup.expires_at and setup.expires_at.replace(
            tzinfo=datetime.UTC
        ) <= datetime.datetime.now(datetime.UTC)
        active = normal_allowed or verification_allowed
        entries.append(
            {
                "setup": setup,
                "progress": progress,
                "diagnostic_stage": stage_description(setup.diagnostic_stage),
                "diagnostic_code": setup.diagnostic_code
                if setup.diagnostic_code
                in {
                    "tls",
                    "timeout",
                    "connection",
                    "http",
                    "database",
                    "invalid_response",
                    "unexpected",
                    "account_mismatch",
                    "pin_verification",
                }
                else "unexpected",
                "diagnostic_message": safe_description(
                    setup.diagnostic_code, setup.diagnostic_http_status
                )
                if setup.diagnostic_code
                else None,
                "diagnostic_http_status": safe_http_status(
                    setup.diagnostic_http_status
                ),
                "active": active,
                "expired": expired,
                "verification": verification_allowed,
                "send_allowed": active,
                "url": emby_setup_email.link(setup) if active else None,
                "mail_state": emby_setup_email.delivery_state(setup),
                "mail_details": emby_setup_email.delivery_details(setup),
                "email_token": invitation_email.token(
                    "emby-setup-verify-email"
                    if verification_allowed
                    else "emby-setup-email",
                    setup.id,
                ),
                "revoke_token": invitation_email.token("emby-setup-revoke", setup.id),
            }
        )
    response = Response(
        render_template(
            "admin/emby_connect_setup.html",
            setup_user=user,
            live_status=live_status,
            live_error=safe_description(
                live_status["diagnostic_code"], live_status["http_status"]
            )
            if live_status["state"] == "unavailable"
            else None,
            verification_mode=verification_mode,
            generation_allowed=generation_allowed,
            generation_error=generation_error,
            entries=entries,
            recipient_email=recipient,
            setup_error=error,
            setup_notice=notice,
            create_token=invitation_email.token(
                "emby-setup-verify-create"
                if not live_status["can_setup"] and live_status["can_verify"]
                else "emby-setup-create",
                user.id,
            ),
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@admin_bp.get("/user/<int:db_id>/emby-connect-status")
@login_required
def emby_connect_account_status(db_id: int):
    """Read the selected account's current Emby Connect status, without caching."""
    from app.services.emby_account_status import check_user
    from app.services.emby_diagnostics import safe_description
    from app.services.emby_setup_links import target_key

    user = db.get_or_404(User, db_id)
    binding = (user.server_id, user.token)
    try:
        target_key(user)
    except ValueError:
        abort(400)
    live_status = check_user(user)
    user = _emby_status_subject(db_id, binding)
    response = Response(
        render_template(
            "admin/emby_connect_status.html",
            status_user=user,
            live_status=live_status,
            live_error=safe_description(
                live_status["diagnostic_code"], live_status["http_status"]
            )
            if live_status["state"] == "unavailable"
            else None,
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
