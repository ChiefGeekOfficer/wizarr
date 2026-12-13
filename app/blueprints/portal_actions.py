"""Portal access administration and verified address changes."""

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

from app.blueprints.admin.routes import admin_bp
from app.blueprints.portal import _end_portal_session, portal_accounts, portal_bp
from app.extensions import db, limiter
from app.models import PasswordResetToken, User
from app.services import audit
from app.services import portal_auth as auth
from app.services.invitation_email import email_address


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
    if not user.server or user.server.server_type not in {"emby", "jellyfin", "plex"}:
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
        if blocked:
            audit.record(
                "Administration",
                "Enable portal access",
                [user],
                outcome="Blocked",
                reason="Conflicting approvals",
                staged=True,
            )
            db.session.commit()
        else:
            audit.record(
                "Administration",
                "Portal enabled" if action == "enable" else "Portal revoked",
                [user],
                staged=True,
            )
            auth.grant_portal([user], action == "enable")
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


def _home(message, success=False):
    flash(message, "portal-success" if success else "portal-error")
    return redirect(url_for("portal.index"), code=303)


def _in_use(address, accounts):
    # Allow returning to this member's own Plex email. Never take another
    # account's contact, even when the grant is temporarily inactive.
    ids = [user.id for user in accounts]
    return bool(
        any(auth.portal_email(user).lower() == address.lower() for user in accounts)
        or User.query.filter(
            User.id.notin_(ids),
            db.func.lower(db.func.trim(User.email)) == address.lower(),
        ).first()
        or auth.PortalGrant.query.filter(
            auth.PortalGrant.user_id.notin_(ids),
            db.func.lower(auth.PortalGrant.contact_email) == address.lower(),
        ).first()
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
    if not _in_use(address, accounts):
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
    # Token consumption commits. Keep the next approval check and change
    # together, even when a second member is verifying the same address.
    if payload and db.engine.dialect.name == "sqlite":
        db.session.execute(
            db.update(auth.PortalGrant)
            .where(db.false())
            .values(nonce=auth.PortalGrant.nonce)
        )
    if (
        not payload
        or payload["nonce"] != session.get("portal_email_nonce")
        or payload["address"] != session.get("portal_new_email")
        or accounts != auth.approved_accounts(session["portal"]["email"])
        or payload["binding"] != auth.account_binding(accounts)
        or _in_use(payload["address"], accounts)
    ):
        return _home(_("This link is invalid or expired. Request a new email change."))
    address = payload["address"]
    # A verified change to one mailbox must never replace other approved
    # sign-ins. Rotating these grants also invalidates shared access.
    accounts = [
        user
        for user in accounts
        if auth.portal_email(user).lower() == session["portal"]["email"].lower()
    ]
    for account in accounts:
        if account.server.server_type == "plex":
            grant = db.session.get(auth.PortalGrant, account.id)
            grant.contact_email = (
                None
                if address.lower() == (account.email or "").strip().lower()
                else address
            )
            continue
        account.email = address
        PasswordResetToken.query.filter_by(user_id=account.id, used=False).update(
            {"used": True}
        )
    identity = accounts[0].identity
    if (
        identity
        and not any(a.server.server_type == "plex" for a in accounts)
        and {a.id for a in identity.accounts} == {a.id for a in accounts}
    ):
        identity.primary_email = address
    audit.portal("Email updated", accounts, staged=True)
    auth.grant_portal(accounts, True)
    db.session.commit()
    _end_portal_session()
    return _home(_("Email updated. Sign in with your new address."), True)
