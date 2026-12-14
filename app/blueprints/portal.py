"""Public media account portal. Its session never authenticates a Wizarr admin."""

import hashlib
import time

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    has_request_context,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_babel import gettext as _

from app.extensions import limiter
from app.models import User
from app.playback_models import PlaybackGroup
from app.services import (
    announcements,
    audit,
    enrollment,
    hub,
    hub_guides,
    playback_sync,
    portal_devices,
    portal_login,
    seerr,
)
from app.services import portal_auth as auth
from app.services import portal_sync as sync
from app.services.portal_extras import portal_extras

portal_bp = Blueprint("portal", __name__, url_prefix="/account")


@portal_bp.context_processor
def _hub_context():
    context = {"hub_name": hub.hub_name()}
    if session.get("portal"):
        cfg = seerr.config()
        if cfg.get("enabled") is True:
            context.update(
                seerr_url=hub.public_url(cfg.get("public_url")),
                seerr_passwords=cfg.get("passwords") is True,
            )
    return context


@portal_bp.app_context_processor
def _login_context():
    if has_request_context() and request.endpoint == "auth.login":
        return {"portal_available": auth.portal_available()}
    return {}


@portal_bp.after_request
def _private(response):
    if response.status_code in (403, 429):
        audit.portal(
            "Portal access",
            outcome="Blocked",
            reason="Rate limit" if response.status_code == 429 else "Access denied",
        )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _resolve(state: dict) -> list[User]:
    accounts = auth.approved_accounts(state["email"])
    if accounts and auth.account_binding(accounts) == state["binding"]:
        return accounts
    return []


def _clear_portal():
    session.pop("portal", None)
    session.pop("portal_email_nonce", None)
    session.pop("portal_new_email", None)


def _start_session(state):
    session["portal"] = {**state, "expires": time.time() + 1800}
    regenerate = getattr(current_app.session_interface, "regenerate", None)
    if regenerate:
        regenerate(session)


def _complete_login(payload, accounts):
    remember = request.form.get("remember") == "1"
    portal_devices.forget_current(clear_cookie=not remember)
    _clear_portal()
    if remember:
        payload["device_id"] = portal_devices.remember(
            accounts[0].id, payload["binding"]
        )
    _start_session(payload)
    audit.portal(
        "Code sign-in"
        if request.endpoint == "portal.verify_code"
        else "Magic link sign-in",
        accounts,
    )
    return redirect(url_for("portal.index"), code=303)


def _end_portal_session():
    portal_login.clear_challenge()
    portal_devices.forget_current()
    _clear_portal()


def _signed_in() -> list[User]:
    state = session.get("portal")
    if state and state["expires"] > time.time() and auth.portal_available():
        accounts = _resolve(state)
        if accounts and portal_devices.session_valid(state):
            return accounts
    _clear_portal()
    # Restore only on an intentional visit, never while handling a form or link.
    if (
        request.method == "GET"
        and request.endpoint == "portal.index"
        and request.cookies.get(portal_devices.COOKIE)
        and auth.portal_available()
    ):
        restored = portal_devices.restore()
        if restored:
            accounts, state = restored
            _start_session(state)
            audit.portal("Trusted browser sign-in", accounts)
            return accounts
    return []


def portal_accounts(*, fresh=False) -> list[User]:
    accounts = _signed_in()
    if not accounts or (fresh and session["portal"].get("restored")):
        abort(403)
    return accounts


def _home(accounts, *, plan=None, password_results=None):
    services = {account.id: hub.service_for(account) for account in accounts}
    requests = {}
    for service in services.values():
        for link in service["requests"]:
            requests.setdefault(link["url"].rstrip("/"), link)
    playback, platforms = _playback_group(accounts)
    return render_template(
        "portal/home.html",
        services=services,
        more_services=enrollment.options(accounts),
        request_sites=list(requests.values()),
        discover_enabled=seerr.enabled(),
        resources=hub.resources(),
        platforms=platforms,
        notices=announcements.portal_notices(accounts),
        email=auth.portal_email(accounts[0]),
        fresh_login=not session["portal"].get("restored"),
        trusted_browsers=portal_devices.trusted_browsers(session["portal"]["binding"]),
        current_browser=session["portal"].get("device_id"),
        accounts=accounts,
        password_options=sync.password_options(accounts),
        sync_available=sync.sync_available(accounts),
        plan=plan,
        password_results=password_results,
        playback=playback,
        **portal_extras(accounts),
    )


def _enrollment_return():
    return redirect(url_for("portal.index", _anchor="more-services"), code=303)


@portal_bp.post("/services/<int:server_id>/enroll")
@limiter.limit("10 per 15 minutes")
def enroll_service(server_id):
    accounts = portal_accounts(fresh=True)
    try:
        row = enrollment.enroll(
            accounts, server_id, expected_mode=request.form.get("mode", "")
        )
        if row.state in ("self", "approved"):
            invite = enrollment.ready_invite(accounts, row.id)
            return redirect(url_for("public.invite", code=invite.code), code=303)
    except enrollment.EnrollmentError as exc:
        flash(str(exc), "portal-error")
        return _enrollment_return()
    flash(
        _("Request received. Check More services for the decision."), "portal-success"
    )
    return _enrollment_return()


@portal_bp.post("/services/<int:request_id>/continue")
@limiter.limit("15 per 15 minutes")
def continue_enrollment(request_id):
    accounts = portal_accounts(fresh=True)
    try:
        invite = enrollment.ready_invite(accounts, request_id)
    except enrollment.EnrollmentError as exc:
        flash(str(exc), "portal-error")
        return _enrollment_return()
    return redirect(url_for("public.invite", code=invite.code), code=303)


@portal_bp.get("/guide/<int:account_id>")
def guide(account_id):
    accounts = portal_accounts()
    account = next((user for user in accounts if user.id == account_id), None)
    if account is None:
        abort(404)
    service = hub.service_for(account)
    steps = hub_guides.guides_for(account, service["url"] or "")
    return render_template(
        "portal/guide.html",
        accounts=accounts,
        account=account,
        service=service,
        steps=steps,
    )


def _requested_email():
    if request.form.get("action") == "verify_again":
        return session.get("portal", {}).get("email", "")
    if request.form.get("resend") == "1":
        return session.get("portal_challenge", {}).get("address", "")
    return request.form.get("email", "").strip()


def _email_key():
    return hashlib.sha256(_requested_email().lower().encode()).hexdigest()


def _login_form(*, sent=False, invalid=False, invalid_code=False):
    challenge = session.get("portal_challenge") if sent else None
    return render_template(
        "portal/login.html",
        available=auth.portal_available(),
        sent=bool(challenge),
        invalid=invalid,
        invalid_code=invalid_code,
        resend_after=portal_login.resend_after(challenge) if challenge else 0,
    )


@portal_bp.route("", methods=["GET", "POST"], strict_slashes=False)
@limiter.limit("10 per minute", methods=["POST"])
@limiter.limit("3 per 15 minutes", methods=["POST"], key_func=_email_key)
def index():
    if accounts := _signed_in():
        if request.method != "POST" or request.form.get("action") != "verify_again":
            audit.portal("Portal opened", accounts)
            return _home(accounts)
        address = auth.portal_email(accounts[0])
        _end_portal_session()
    else:
        address = _requested_email()
    if request.method == "POST" and auth.portal_available():
        portal_login.begin(address)
        return _login_form(sent=True)
    if request.method == "POST":
        audit.portal(
            "Sign-in requested", outcome="Blocked", reason="Portal unavailable"
        )
    return _login_form(sent=request.args.get("verify") == "1")


def _finish_challenge(payload, accounts):
    portal_login.clear_challenge()
    # Session state must never contain the code verifier or retry counter.
    return _complete_login(
        {key: payload[key] for key in ("purpose", "email", "binding")}, accounts
    )


@portal_bp.post("/code")
@limiter.limit("15 per minute")
def verify_code():
    payload = None
    if auth.portal_available():
        payload = portal_login.consume_code(request.form.get("code", ""))
        if payload and (accounts := _resolve(payload)):
            return _finish_challenge(payload, accounts)
    address = session.get("portal_challenge", {}).get("address", "")
    audit.record(
        "Portal",
        "Code sign-in",
        auth.approved_accounts(address) if address else [],
        actor="Visitor",
        outcome="Failed",
        reason="Approval changed" if payload else "Invalid or expired code",
    )
    return _login_form(sent=True, invalid_code=True), 400


@portal_bp.route("/confirm", methods=["GET", "POST"])
@limiter.limit("20 per minute")
def confirm():
    # A mail scanner following the URL must not consume it or sign in.
    if auth.portal_available():
        if request.method != "POST":
            token = request.args.get("token", "")
            if len(token) == 43:
                return render_template("portal/confirm.html", token=token)
        else:
            token = request.form.get("token", "")
            payload = auth.consume_token(token, "login")
            if payload and (accounts := _resolve(payload)):
                return _finish_challenge(payload, accounts)
            if session.get("portal_challenge", {}).get("digest") == auth._digest(token):
                session.pop("portal_challenge")
    if request.method == "POST":
        audit.portal(
            "Magic link sign-in",
            outcome="Failed",
            reason="Invalid, expired or already used link",
        )
    return _login_form(invalid=True), 400


@portal_bp.post("/logout")
def logout():
    if accounts := _signed_in():
        audit.portal("Sign-out", accounts)
    _end_portal_session()
    return redirect(url_for("portal.index"), code=303)


@portal_bp.post("/devices/<device_id>/remove")
@limiter.limit("20 per minute")
def remove_device(device_id):
    accounts = portal_accounts(fresh=True)
    state = session["portal"]
    if not portal_devices.revoke(device_id, state["binding"]):
        abort(404)
    audit.portal("Trusted browser removed", accounts)
    if state.get("device_id") == device_id:
        _end_portal_session()
    else:
        flash(_("Browser removed."), "portal-success")
    return redirect(url_for("portal.index"), code=303)


@portal_bp.post("/password")
@limiter.limit("5 per 15 minutes")
def password():
    accounts = portal_accounts(fresh=True)
    password = request.form.get("password", "")
    selected = request.form.getlist("account_ids")
    try:
        if password != request.form.get("confirm_password"):
            raise sync.PortalSyncError(_("The passwords do not match."))
        if not all(
            value.isascii() and value.isdecimal() and len(value) <= 20
            for value in selected
        ):
            raise sync.PortalSyncError(_("Select valid accounts."))
        results = sync.change_password(
            accounts, [int(value) for value in selected], password
        )
    except sync.PortalSyncError as exc:
        audit.portal(
            "Password change", accounts, outcome="Failed", reason="Validation failed"
        )
        flash(str(exc), "portal-error")
        return _home(accounts)
    for result in results:
        audit.portal(
            "Password change",
            [result.user],
            outcome="Success" if result.success else "Failed",
            reason="" if result.success else "Server did not confirm",
        )
    return _home(accounts, password_results=results)


@portal_bp.post("/sync/preview")
@limiter.limit("10 per minute")
def preview():
    accounts = portal_accounts(fresh=True)
    try:
        plan = sync.preview_sync(accounts)
    except sync.PortalSyncError as exc:
        flash(str(exc), "portal-error")
        return _home(accounts)
    return _home(accounts, plan=plan)


@portal_bp.post("/sync/apply")
@limiter.limit("5 per minute")
def apply():
    accounts = portal_accounts(fresh=True)
    try:
        sync.apply_sync(accounts, request.form.get("token", ""))
        audit.portal("Access sync", accounts)
        flash(
            _("Access synchronized. Refresh your media app to see the changes."),
            "portal-success",
        )
    except sync.PortalSyncError as exc:
        audit.portal("Access sync", accounts, outcome="Failed")
        flash(str(exc), "portal-error")
    return redirect(url_for("portal.index"), code=303)


def _playback_group(accounts):
    """Allow control only for this signed-in person's approved playback group.

    A Plex grant alone cannot authorize controls for a linked native account.
    All Emby and Jellyfin participants must be authorized by this session.
    """
    identity_id = accounts[0].identity_id
    if not identity_id:
        return None, []
    group = PlaybackGroup.query.filter_by(
        identity_id=identity_id, approved=True
    ).first()
    if not group:
        return None, []
    try:
        members = playback_sync.members(group)
    except ValueError:
        return None, []
    required = {u.id for u in members if u.server.server_type != "plex"}
    if not required or not required.issubset({a.id for a in accounts}):
        return None, []
    return group, [user.server.server_type for user in members]


@portal_bp.post("/playback")
@limiter.limit("10 per minute")
def playback_control():
    accounts = portal_accounts()
    group, _platforms = _playback_group(accounts)
    if group is None or group.id != request.form.get("group_id", type=int):
        abort(403)
    action = request.form.get("action")
    try:
        if request.form.get("revision") != group.revision:
            raise ValueError
        if action == "check":
            playback_sync.request_sync(group)
            message = _("Watch history check requested.")
        elif action in {"pause", "resume"}:
            playback_sync.set_paused(group, action == "pause")
            message = _("Watch history preference saved.")
        else:
            abort(400)
        audit.record("Playback", f"Watch history · {action}", accounts, actor="Member")
        flash(message, "portal-success")
    except ValueError:
        flash(
            _("Watch sync has changed or is busy. Check its status and try again."),
            "portal-error",
        )
    return redirect(url_for("portal.index"), code=303)
