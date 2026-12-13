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
from app.services import playback_sync, portal_devices, portal_login
from app.services import portal_auth as auth
from app.services import portal_sync as sync
from app.services.portal_extras import portal_extras

portal_bp = Blueprint("portal", __name__, url_prefix="/account")


@portal_bp.app_context_processor
def _login_context():
    if has_request_context() and request.endpoint == "auth.login":
        return {"portal_available": auth.portal_available()}
    return {}


@portal_bp.after_request
def _private(response):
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


def _complete_login(payload):
    remember = request.form.get("remember") == "1"
    portal_devices.forget_current(clear_cookie=not remember)
    _clear_portal()
    if remember:
        accounts = _resolve(payload)
        if not accounts:
            abort(403)
        payload["device_id"] = portal_devices.remember(
            accounts[0].id, payload["binding"]
        )
    _start_session(payload)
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
            return accounts
    return []


def portal_accounts(*, fresh=False) -> list[User]:
    accounts = _signed_in()
    if not accounts or (fresh and session["portal"].get("restored")):
        abort(403)
    return accounts


def _home(accounts, *, plan=None, password_results=None):
    return render_template(
        "portal/home.html",
        email=accounts[0].email.strip(),
        fresh_login=not session["portal"].get("restored"),
        trusted_browsers=portal_devices.trusted_browsers(session["portal"]["binding"]),
        current_browser=session["portal"].get("device_id"),
        accounts=accounts,
        password_accounts=sync.password_accounts(accounts),
        sync_available=sync.sync_available(accounts),
        plan=plan,
        password_results=password_results,
        playback=_playback_group(accounts),
        **portal_extras(accounts),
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
            return _home(accounts)
        address = accounts[0].email.strip()
        _end_portal_session()
    else:
        address = _requested_email()
    if request.method == "POST" and auth.portal_available():
        portal_login.begin(address)
        return _login_form(sent=True)
    return _login_form(sent=request.args.get("verify") == "1")


def _finish_challenge(payload):
    portal_login.clear_challenge()
    # Session state must never contain the code verifier or retry counter.
    return _complete_login(
        {key: payload[key] for key in ("purpose", "email", "binding")}
    )


@portal_bp.post("/code")
@limiter.limit("15 per minute")
def verify_code():
    if auth.portal_available():
        payload = portal_login.consume_code(request.form.get("code", ""))
        if payload and _resolve(payload):
            return _finish_challenge(payload)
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
            if payload and _resolve(payload):
                return _finish_challenge(payload)
            if session.get("portal_challenge", {}).get("digest") == auth._digest(token):
                session.pop("portal_challenge")
    return _login_form(invalid=True), 400


@portal_bp.post("/logout")
def logout():
    _end_portal_session()
    return redirect(url_for("portal.index"), code=303)


@portal_bp.post("/devices/<device_id>/remove")
@limiter.limit("20 per minute")
def remove_device(device_id):
    portal_accounts(fresh=True)
    state = session["portal"]
    if not portal_devices.revoke(device_id, state["binding"]):
        abort(404)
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
        flash(str(exc), "portal-error")
        return _home(accounts)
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
        flash(
            _("Access synchronized. Refresh your media app to see the changes."),
            "portal-success",
        )
    except sync.PortalSyncError as exc:
        flash(str(exc), "portal-error")
    return redirect(url_for("portal.index"), code=303)


def _playback_group(accounts):
    """Allow control only for this signed-in person's approved playback group.

    Plex can participate in playback sync, but never grants a portal login.
    All Emby and Jellyfin participants must be authorized by this session.
    """
    identity_id = accounts[0].identity_id
    if not identity_id:
        return None
    group = PlaybackGroup.query.filter_by(
        identity_id=identity_id, approved=True
    ).first()
    if not group:
        return None
    try:
        members = playback_sync.members(group)
    except ValueError:
        return None
    required = {u.id for u in members if u.server.server_type != "plex"}
    if not required or not required.issubset({a.id for a in accounts}):
        return None
    return group


@portal_bp.post("/playback")
@limiter.limit("10 per minute")
def playback_control():
    group = _playback_group(portal_accounts())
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
        flash(message, "portal-success")
    except ValueError:
        flash(
            _("Watch sync has changed or is busy. Check its status and try again."),
            "portal-error",
        )
    return redirect(url_for("portal.index"), code=303)
