"""Explicit delivery of existing-account setup links through the saved SMTP transport."""

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from urllib.parse import quote

from cryptography.fernet import InvalidToken
from flask import url_for
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import EmbyConnectSetup, EmbyConnectSetupMail
from app.services import invitation_email

MAIL_LEASE = timedelta(minutes=10)
COOLDOWN = timedelta(seconds=60)


def link(setup, config=None):
    config = invitation_email.settings() if config is None else config
    if config.get("public_url"):
        return (
            invitation_email.public_base_url(config["public_url"])
            + "/emby/setup/"
            + quote(setup.code, safe="")
        )
    return url_for("emby.existing_connect", code=setup.code, _external=True)


def delivery_state(setup):
    if (
        setup.email_status == "sending"
        and setup.email_attempted_at
        and invitation_email._aware(setup.email_attempted_at)
        < datetime.now(UTC) - MAIL_LEASE
    ):
        return "unknown"
    return setup.email_status


def delivery_details(setup):
    return (
        db.session.get(EmbyConnectSetupMail, setup.email_request_key)
        if setup.email_request_key
        else None
    )


def _message(setup, config, key, *, verification=False):
    message = EmailMessage()
    message["From"] = formataddr(
        (config.get("from_name") or "Wizarr", config["from_email"])
    )
    message["To"] = setup.recipient_email
    message["Subject"] = (
        "Verify Emby Connect for your existing account"
        if verification
        else "Set up Emby Connect for your existing account"
    )
    message["Date"] = format_datetime(datetime.now(UTC))
    domain = config["from_email"].rsplit("@", 1)[1]
    message["Message-ID"] = f"<wizarr-connect-{setup.id}-{key}@{domain}>"
    expires = invitation_email._aware(setup.expires_at).strftime(
        "%Y-%m-%d at %H:%M UTC"
    )
    introduction = (
        "Your existing Emby account already has a Connect link. Use this link to verify access with that Connect account; it will not replace the link.\n\n"
        if verification
        else "You can add Emby Connect to your existing Emby account for easier TV sign-in.\n\n"
    )
    next_steps = (
        "Sign in with the linked Connect account on Emby's PIN page. If Emby sent a server-access confirmation email, accept it first. "
        if verification
        else "Connect is a separate optional account and may require signup, email confirmation and PIN verification. "
    )
    message.set_content(
        introduction
        + "Open your personal link on your phone or computer:\n"
        + link(setup, config)
        + "\n\nThis does not create another server account or change your password or library access. "
        + next_steps
        + "Wizarr never asks for your Connect password.\n\n"
        + f"This personal link expires on {expires}. Keep it private. "
        "After starting, continue in the same browser.\n"
    )
    return message


def send_setup(setup, key, *, verification=False):
    """Consume each send action once, including interrupted and superseded actions."""
    from app.services.emby_existing_connect import available, safe_target
    from app.services.emby_setup_links import live_guard, validate_setup

    if db.session.get(EmbyConnectSetupMail, key) is not None:
        return "This send was already handled. Use Send again only for an intentional resend."
    if not available(setup) or setup.state == "complete":
        return "This setup link is unavailable or already completed."
    config = invitation_email.settings()
    if config.get("enabled") != "true" or not config.get("public_url"):
        return "Configure and enable invitation email with a public Wizarr URL in Settings first."
    if not setup.recipient_email:
        return "A recipient email is required before sending this setup link."
    try:
        recipient = invitation_email.email_address(setup.recipient_email)
        if recipient != setup.recipient_email:
            return "Check the recipient email before sending."
        message = _message(setup, config, key, verification=verification)
        password = (
            invitation_email._cipher().decrypt(config["password"].encode()).decode()
            if config.get("password")
            else ""
        )
        receipt = EmbyConnectSetupMail(
            request_key=key,
            setup_id=setup.id,
            sender=config["from_email"],
            recipient=recipient,
            message_id=str(message["Message-ID"]),
            smtp_host=config["host"],
            smtp_port=int(config["port"]),
            smtp_security=config["security"],
        )
    except (ValueError, KeyError, InvalidToken, UnicodeError):
        return "Check the recipient and saved SMTP settings; re-enter the SMTP password if the server secret changed."
    # UI rendering is not authorization: the remote link can change before send.
    try:
        user, _server = safe_target(setup)
        status = live_guard(user, verification=verification)
        validate_setup(setup, user, status, verification=verification)
    except ValueError as exc:
        return str(exc)
    now = datetime.now(UTC).replace(tzinfo=None)
    claimed = db.session.execute(
        db.update(EmbyConnectSetup)
        .where(
            EmbyConnectSetup.id == setup.id,
            EmbyConnectSetup.revoked_at.is_(None),
            EmbyConnectSetup.expires_at > now,
            EmbyConnectSetup.state != "complete",
            EmbyConnectSetup.user_id == user.id,
            EmbyConnectSetup.server_id == user.server_id,
            EmbyConnectSetup.external_user_id == user.token,
            EmbyConnectSetup.connect_name == status["connect_name"]
            if verification
            else db.or_(
                EmbyConnectSetup.connect_name.is_(None),
                EmbyConnectSetup.connect_name == "",
            ),
            db.or_(
                EmbyConnectSetup.locked_at.is_(None),
                EmbyConnectSetup.locked_at < now - MAIL_LEASE,
            ),
            db.or_(
                EmbyConnectSetup.email_status.is_(None),
                EmbyConnectSetup.email_status != "sending",
                EmbyConnectSetup.email_attempted_at < now - MAIL_LEASE,
            ),
            db.or_(
                EmbyConnectSetup.email_attempted_at.is_(None),
                EmbyConnectSetup.email_attempted_at < now - COOLDOWN,
            ),
        )
        .values(
            email_status="sending",
            email_request_key=key,
            email_attempted_at=now,
            email_error=None,
        )
        .returning(EmbyConnectSetup.id)
    ).scalar_one_or_none()
    if claimed:
        db.session.add(receipt)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if db.session.get(EmbyConnectSetupMail, key) is None:
                raise
            claimed = False
    else:
        db.session.rollback()
    if not claimed:
        return "A send is in progress, was recently handled, or this link is unavailable. Wait before an intentional resend."
    try:
        result = invitation_email._deliver(message, recipient, config, password)
    except Exception:
        result = invitation_email.DeliveryResult(
            "unknown",
            "Delivery could not be confirmed. Check with the recipient before sending again.",
            "unknown",
            None,
        )
    receipt.state = result.state
    receipt.stage = result.stage
    receipt.smtp_code = result.smtp_code
    receipt.error = result.error
    values = {"email_status": result.state, "email_error": result.error}
    if result.state == "sent":
        values["email_sent_at"] = datetime.now(UTC).replace(tzinfo=None)
    db.session.execute(
        db.update(EmbyConnectSetup)
        .where(
            EmbyConnectSetup.id == setup.id, EmbyConnectSetup.email_request_key == key
        )
        .values(**values)
    )
    db.session.commit()
    db.session.refresh(setup)
    return result.error
