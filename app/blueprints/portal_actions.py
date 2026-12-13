"""Portal access administration, requests and verified address changes."""

from uuid import uuid4

from flask import (
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_babel import _
from flask_login import login_required
from sqlalchemy.exc import IntegrityError

from app.blueprints.admin.routes import admin_bp
from app.blueprints.portal import _end_portal_session, portal_accounts, portal_bp
from app.extensions import db, limiter
from app.models import PasswordResetToken, User
from app.services import portal_auth as auth
from app.services.invitation_email import email_address
from app.services.portal_extras import (
    REQUEST_TYPES,
    PortalRequest,
    pending_requests,
    requests_enabled,
)


@admin_bp.route("/user/<int:user_id>/portal", methods=["GET", "POST"])
@login_required
def portal_grant(user_id):
    if request.method == "POST" and db.engine.dialect.name == "sqlite":
        # Serialize the approval check with other writers, including merge reviews.
        db.session.execute(
            db.update(auth.PortalGrant)
            .where(db.false())
            .values(nonce=auth.PortalGrant.nonce)
        )
    user = db.get_or_404(User, user_id)
    if not user.server or user.server.server_type not in {"emby", "jellyfin"}:
        abort(404)
    blocked = False
    if request.method == "POST":
        if request.form.get("binding") != auth.user_binding(user):
            abort(409)
        action = request.form.get("action")
        if action not in ("enable", "revoke"):
            abort(400)
        if action == "enable" and not auth.portal_eligible(user):
            abort(400)
        resolving = action == "revoke" and request.form.get("resolve") == "1"
        if resolving and user not in auth.portal_conflicts().get(
            request.form.get("revision"), []
        ):
            abort(409)
        blocked = action == "enable" and bool(auth.approval_blockers(user))
        if not blocked:
            auth.grant_portal([user], action == "enable")
            if action == "revoke":
                PortalRequest.query.filter_by(user_id=user.id).delete()
            db.session.commit()
            if resolving:
                return redirect(url_for("admin.merge_accounts", conflicts=1), code=303)
    response = make_response(
        render_template(
            "portal/_grant.html",
            account=user,
            binding=auth.user_binding(user),
            portal_auth=auth,
            eligible=auth.portal_eligible(user),
            ready=auth.portal_available(),
        )
    )
    if blocked and not request.headers.get("HX-Request"):
        response.status_code = 409
    if request.method == "POST":
        response.headers["HX-Trigger"] = "refreshUserTable"
    return response


@admin_bp.post("/users/requests/<int:user_id>")
@login_required
def resolve_request(user_id):
    resolution = request.form.get("status")
    if resolution not in ("completed", "declined"):
        abort(400)
    # This records a decision. Only the standard admin forms may change access.
    changed = PortalRequest.query.filter_by(
        user_id=user_id, reference=request.form.get("reference"), status="pending"
    ).update({"status": resolution})
    if not changed:
        abort(409)
    db.session.commit()
    return render_template(
        "portal/_requests.html",
        pending_requests=pending_requests(),
        request_types=REQUEST_TYPES,
    )


def _home(message, success=False):
    flash(message, "portal-success" if success else "portal-error")
    return redirect(url_for("portal.index"), code=303)


@portal_bp.post("/request")
@limiter.limit("10 per hour")
def request_access():
    accounts = portal_accounts()
    if not requests_enabled():
        abort(
            403,
            description=_("Access requests are disabled. Contact your administrator."),
        )
    uid = request.form.get("user_id", type=int)
    if uid not in {account.id for account in accounts}:
        abort(403)
    kind = request.form.get("kind")
    details = request.form.get("details", "").strip()
    if kind not in REQUEST_TYPES or not 1 <= len(details) <= 300:
        return _home(_("Choose a request type and include up to 300 characters."))
    # Only replace a previously resolved request. A concurrent submission hits
    # the primary key and cannot overwrite a pending request.
    PortalRequest.query.filter(
        PortalRequest.user_id == uid, PortalRequest.status != "pending"
    ).delete()
    db.session.add(PortalRequest(user_id=uid, kind=kind, details=details))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _home(_("A request is already pending for that account."))
    return _home(_("Your request is waiting for administrator review."), True)


def _in_use(address):
    return (
        User.query.filter(
            db.func.lower(db.func.trim(User.email)) == address.lower()
        ).first()
        is not None
    )


@portal_bp.post("/email")
@limiter.limit("5 per hour")
def change_email():
    accounts = portal_accounts(fresh=True)
    try:
        address = email_address(request.form.get("email", ""))
    except ValueError:
        return _home(_("Enter a valid email address."))
    if not auth.portal_available():
        return _home(_("Email changes are unavailable. Contact your administrator."))
    if not _in_use(address):
        nonce = uuid4().hex
        session["portal_email_nonce"] = nonce
        session["portal_new_email"] = address
        token = auth.issue_token(
            {
                "purpose": "email",
                "address": address,
                "binding": auth.account_binding(accounts),
                "nonce": nonce,
            }
        )
        auth.send_link(
            address,
            url_for("portal.confirm_email", token=token),
            _("Confirm your new email address"),
            _("Open this link in the browser where you requested the change."),
        )
    return _home(
        _("If the address is available, open the confirmation link in this browser."),
        True,
    )


@portal_bp.route("/email-confirm", methods=["GET", "POST"])
@limiter.limit("20 per hour")
def confirm_email():
    accounts = portal_accounts(fresh=True)
    if request.method == "GET":
        if (
            not session.get("portal_new_email")
            or len(request.args.get("token", "")) != 43
        ):
            return _home(
                _("Open the verification link in the browser that requested it.")
            )
        return render_template(
            "portal/email_confirm.html",
            new_email=session.get("portal_new_email"),
            token=request.args.get("token", ""),
        )
    payload = auth.consume_token(request.form.get("token", ""), "email")
    if (
        not payload
        or payload["nonce"] != session.get("portal_email_nonce")
        or payload["address"] != session.get("portal_new_email")
        or payload["binding"] != auth.account_binding(accounts)
        or _in_use(payload["address"])
    ):
        return _home(_("This link is invalid or expired. Request a new email change."))
    address = payload["address"]
    for account in accounts:
        account.email = address
        PasswordResetToken.query.filter_by(user_id=account.id, used=False).update(
            {"used": True}
        )
    identity = accounts[0].identity
    if identity and {a.id for a in identity.accounts} == {a.id for a in accounts}:
        identity.primary_email = address
    auth.grant_portal(accounts, True)
    db.session.commit()
    _end_portal_session()
    return _home(_("Email updated. Sign in with your new address."), True)
