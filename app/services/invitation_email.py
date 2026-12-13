"""Targeted invitation delivery. No broadcast agents, secrets in logs or automatic resend."""

import base64
import contextlib
import hashlib
import secrets
import smtplib
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from urllib.parse import quote, urlsplit

from cryptography.fernet import Fernet, InvalidToken
from email_validator import EmailNotValidError, validate_email
from flask import current_app, session
from flask_login import current_user
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Invitation, InvitationEmailAttempt, InvitationEmailTest, Settings
from app.services.branding import member_message, member_name
from app.services.invites import is_invite_valid

PREFIX = "invitation_mail_"
LEASE = timedelta(minutes=2)
COOLDOWN = timedelta(seconds=60)


def email_address(value):
    try:
        return validate_email(
            value.strip(), check_deliverability=False, allow_smtputf8=False
        ).ascii_email
    except (EmailNotValidError, AttributeError):
        raise ValueError("Enter a valid email address.") from None


def public_base_url(value):
    value = value.strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "\\" in value
        or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        raise ValueError(
            "Enter a public Wizarr URL starting with https:// or http://, without credentials, a query or a fragment."
        )
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("The public Wizarr URL has an invalid port.") from None
    return value


def settings():
    return {
        row.key.removeprefix(PREFIX): row.value or ""
        for row in Settings.query.filter(Settings.key.startswith(PREFIX)).all()
    }


def _cipher():
    secret = current_app.config["SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode()
    key = hashlib.sha256(b"wizarr-invitation-smtp-v1\0" + secret).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def save_settings(form):
    current = settings()
    values = {
        key: (form.get(key) or "").strip()
        for key in (
            "host",
            "port",
            "security",
            "username",
            "from_email",
            "from_name",
            "public_url",
        )
    }
    values["enabled"] = "true" if form.get("enabled") else "false"
    values["port"] = values["port"] or "587"
    values["security"] = values["security"] or "starttls"
    if values["security"] not in ("starttls", "ssl", "none"):
        raise ValueError("Choose STARTTLS, TLS, or a trusted unencrypted relay.")
    if not values["port"].isdigit() or not 1 <= int(values["port"]) <= 65535:
        raise ValueError("SMTP port must be between 1 and 65535.")
    limits = {
        "host": 253,
        "username": 320,
        "from_email": 320,
        "from_name": 120,
        "public_url": 2048,
    }
    if any(
        len(values[key]) > limit or "\r" in values[key] or "\n" in values[key]
        for key, limit in limits.items()
    ):
        raise ValueError("Mail settings contain a line break or an overlong value.")
    if values["host"] and any(c.isspace() or c in "/@\\" for c in values["host"]):
        raise ValueError(
            "Enter an SMTP hostname or IP address, without a URL or credentials."
        )
    if values["from_email"]:
        values["from_email"] = email_address(values["from_email"])
    if values["public_url"]:
        values["public_url"] = public_base_url(values["public_url"])
    password = form.get("password") or ""
    if len(password) > 4096:
        raise ValueError("SMTP password is too long.")
    encrypted = current.get("password", "")
    if form.get("clear_password"):
        encrypted = ""
    if password:
        encrypted = _cipher().encrypt(password.encode()).decode()
    values["password"] = encrypted
    if values["enabled"] == "true":
        if not all(values[key] for key in ("host", "from_email", "public_url")):
            raise ValueError(
                "SMTP host, sender email and public Wizarr URL are required before enabling email."
            )
        if values["username"] and not encrypted:
            raise ValueError("Enter an SMTP password for the configured username.")
        if values["security"] == "none" and values["username"]:
            raise ValueError(
                "Use TLS when authenticating to SMTP. Unencrypted mode is only for a trusted relay without credentials."
            )
    for key, value in values.items():
        row = Settings.query.filter_by(key=PREFIX + key).first()
        if row is None:
            row = Settings(key=PREFIX + key)
            db.session.add(row)
        row.value = value
    db.session.commit()


def token(kind, invitation_id=None):
    # Bound to the current admin session as well as purpose; never mail this token.
    owner = session.setdefault("invitation_admin_nonce", secrets.token_hex(24))
    return URLSafeTimedSerializer(
        current_app.config["SECRET_KEY"], salt="invitation-actions-v1"
    ).dumps(
        {
            "kind": kind,
            "invite": invitation_id,
            "admin": current_user.get_id(),
            "owner": owner,
            "key": secrets.token_hex(24),
        }
    )


def token_key(value, kind, invitation_id=None):
    try:
        data = URLSafeTimedSerializer(
            current_app.config["SECRET_KEY"], salt="invitation-actions-v1"
        ).loads(value, max_age=86400)
        if (
            data["kind"] != kind
            or data["invite"] != invitation_id
            or data["admin"] != current_user.get_id()
            or data["owner"] != session.get("invitation_admin_nonce")
        ):
            raise ValueError
        return data["key"]
    except (BadSignature, KeyError, TypeError, ValueError):
        raise ValueError(
            "This action expired. Reopen the invitation and try again."
        ) from None


def _aware(value):
    return value.replace(tzinfo=UTC) if value and not value.tzinfo else value


def delivery_state(invitation):
    if (
        invitation.email_status == "sending"
        and invitation.email_attempted_at
        and _aware(invitation.email_attempted_at) < datetime.now(UTC) - LEASE
    ):
        return "unknown"
    return invitation.email_status or "not_sent"


def link(invitation, config=None):
    config = config if config is not None else settings()
    return (
        public_base_url(config.get("public_url", ""))
        + "/j/"
        + quote(invitation.code, safe="")
    )


def _message(invitation, config, key):
    # Deliberately exclude recipient_name/private_note and any account password.
    message = member_message(
        config, invitation.recipient_email, "Your media server invitation"
    )
    message["Date"] = format_datetime(datetime.now(UTC))
    domain = config["from_email"].rsplit("@", 1)[1]
    message["Message-ID"] = f"<wizarr-{invitation.id}-{key}@{domain}>"
    expiry = (
        "This invitation expires on "
        + _aware(invitation.expires).strftime("%Y-%m-%d at %H:%M UTC")
        + "."
        if invitation.expires
        else "This invitation has no expiry date."
    )
    body = (
        f"{member_name()}\n\nYou've been invited to join a media server.\n\nOpen your personal invitation on your phone or computer:\n"
        + link(invitation, config)
    )
    body += (
        "\n\n"
        + expiry
        + "\nKeep this link private. It grants access to your invitation.\n"
    )
    if invitation.emby_account_mode in ("connect", "optional"):
        body += "\nDuring setup, you can confirm the email for your separate Emby Connect account. Connect may require signup and email confirmation. We will never ask for your Emby Connect password.\n"
    message.set_content(body)
    return message


@dataclass(frozen=True)
class DeliveryResult:
    state: str
    error: str | None
    stage: str
    smtp_code: int | None = None


def _smtp_code(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def _deliver(message, recipient, config, password):
    """Shared SMTP path for real invitations and explicit diagnostic messages."""
    smtp = None
    submitting = False
    stage = "connection"
    smtp_code = None
    state, error = (
        "failed",
        "The SMTP connection failed before message submission. Check the host, port and security settings.",
    )
    try:
        context = ssl.create_default_context()
        if config["security"] == "ssl":
            stage = "tls"
            smtp = smtplib.SMTP_SSL(
                config["host"], int(config["port"]), timeout=10, context=context
            )
        else:
            smtp = smtplib.SMTP(config["host"], int(config["port"]), timeout=10)
            smtp.ehlo()
            if config["security"] == "starttls":
                stage = "tls"
                smtp.starttls(context=context)
                smtp.ehlo()
        if config.get("username"):
            stage = "authentication"
            smtp.login(config["username"], password)
        stage = "submission"
        submitting = True
        smtp.send_message(
            message,
            from_addr=config["from_email"],
            to_addrs=[recipient],
        )
        state, error, stage = "sent", None, "accepted"
    except UnicodeError:
        error = "SMTP could not encode the configured credentials or message. Check your provider's SMTP username and app password."
    except ssl.SSLError:
        if submitting:
            state, error = (
                "unknown",
                "The secure connection ended before acceptance could be confirmed. Check with the recipient before sending another message; the message may already have arrived.",
            )
        else:
            error = "TLS negotiation or certificate verification failed. Check the SMTP hostname, port and security mode."
    except smtplib.SMTPAuthenticationError as exc:
        smtp_code = _smtp_code(exc.smtp_code)
        error = (
            "SMTP authentication failed. Check the username and password in Settings."
        )
    except (
        smtplib.SMTPRecipientsRefused,
        smtplib.SMTPSenderRefused,
        smtplib.SMTPDataError,
    ) as exc:
        smtp_code = _smtp_code(getattr(exc, "smtp_code", None))
        if isinstance(exc, smtplib.SMTPRecipientsRefused):
            replies = list(exc.recipients.values())
            smtp_code = _smtp_code(replies[0][0]) if len(replies) == 1 else None
        error = "The mail server rejected the message. Check the sender, recipient and provider restrictions."
    except smtplib.SMTPNotSupportedError:
        error = "The SMTP server does not support the selected security or login method. Check the port and security settings."
    except (smtplib.SMTPException, OSError) as exc:
        smtp_code = _smtp_code(getattr(exc, "smtp_code", None))
        if submitting:
            state, error = (
                "unknown",
                "The connection ended before delivery could be confirmed. Check with the recipient before resending; they may already have the email.",
            )
    finally:
        # QUIT/close failure cannot turn an already accepted message into a retry.
        if smtp:
            with contextlib.suppress(Exception):
                smtp.quit()
            with contextlib.suppress(Exception):
                smtp.close()
    return DeliveryResult(state, error, stage, smtp_code)


def send_invitation(invitation, key):
    """Claim once, then send. Ambiguous interruptions require an explicit resend."""
    now = datetime.now(UTC)
    config = settings()
    if config.get("enabled") != "true":
        return "Configure and enable invitation email in Settings → Invitation email first."
    if not invitation.recipient_email or invitation.unlimited:
        return (
            "Email invitations require a recipient email and a single-use invitation."
        )
    if not is_invite_valid(invitation.code)[0]:
        return (
            "This invitation has expired or been used. Create a new invitation instead."
        )
    try:
        message = _message(invitation, config, key)
        password = (
            _cipher().decrypt(config["password"].encode()).decode()
            if config.get("password")
            else ""
        )
    except (ValueError, KeyError, InvalidToken, UnicodeError):
        return "Check invitation email settings and re-enter the SMTP password if the server secret changed."
    if db.session.get(InvitationEmailAttempt, key) is not None:
        return "This send was already handled. Use a new action only for an intentional resend."
    claimed = Invitation.query.filter(
        Invitation.id == invitation.id,
        db.or_(
            Invitation.email_request_key.is_(None), Invitation.email_request_key != key
        ),
        db.or_(
            Invitation.email_status.is_(None),
            Invitation.email_status != "sending",
            Invitation.email_attempted_at < now - LEASE,
        ),
        db.or_(
            Invitation.email_attempted_at.is_(None),
            Invitation.email_attempted_at < now - COOLDOWN,
        ),
    ).update(
        {
            Invitation.email_status: "sending",
            Invitation.email_request_key: key,
            Invitation.email_attempted_at: now,
            Invitation.email_error: None,
        },
        synchronize_session=False,
    )
    if claimed:
        db.session.add(
            InvitationEmailAttempt(
                request_key=key,
                invitation_id=invitation.id,
                sender=config["from_email"],
                message_id=str(message["Message-ID"]),
            )
        )
        try:
            db.session.commit()
        except IntegrityError:
            # Roll back the claim too: an older action may be replayed after a
            # newer successful resend. Every consumed key remains single-use.
            db.session.rollback()
            if db.session.get(InvitationEmailAttempt, key) is None:
                raise
            claimed = False
    else:
        db.session.rollback()
    if not claimed:
        db.session.refresh(invitation)
        return "This send was already handled or another send is in progress. Wait at least a minute before an intentional resend."

    result = _deliver(message, invitation.recipient_email, config, password)
    state, error = result.state, result.error
    values = {Invitation.email_status: state, Invitation.email_error: error}
    if state == "sent":
        values[Invitation.email_sent_at] = datetime.now(UTC)
    Invitation.query.filter_by(id=invitation.id, email_request_key=key).update(
        values, synchronize_session=False
    )
    from app.services import audit

    audit.record(
        "Invitations",
        "Invitation email",
        outcome="Success" if state == "sent" else "Failed",
        reference=f"Invite #{invitation.id}",
        staged=True,
    )
    db.session.commit()
    db.session.refresh(invitation)
    return error


def delivery_details(invitation):
    return (
        db.session.get(InvitationEmailAttempt, invitation.email_request_key)
        if invitation.email_request_key
        else None
    )


def send_test(recipient, key):
    """Send once per signed action; replay returns the original result."""
    existing = db.session.get(InvitationEmailTest, key)
    if existing is not None:
        return existing
    recipient = email_address(recipient)
    config = settings()
    if config.get("enabled") != "true":
        raise ValueError(
            "Save and enable invitation email settings before sending a test."
        )
    try:
        sender = email_address(config["from_email"])
        if not config["host"] or config["security"] not in ("starttls", "ssl", "none"):
            raise ValueError
        port = int(config["port"])
        if not 1 <= port <= 65535 or (
            config["security"] == "none" and config.get("username")
        ):
            raise ValueError
        password = (
            _cipher().decrypt(config["password"].encode()).decode()
            if config.get("password")
            else ""
        )
    except (KeyError, ValueError, InvalidToken, UnicodeError):
        raise ValueError(
            "Check saved SMTP settings and re-enter the password if the server secret changed."
        ) from None
    now = datetime.now(UTC)
    message = EmailMessage()
    message["From"] = formataddr((config.get("from_name") or "Wizarr", sender))
    message["To"] = recipient
    message["Subject"] = "Wizarr test email"
    message["Date"] = format_datetime(now)
    message["Message-ID"] = f"<wizarr-test-{key}@{sender.rsplit('@', 1)[1]}>"
    message.set_content(
        "This is the test email you requested from Wizarr.\n\nReceiving this message confirms delivery to this mailbox for this test. It does not guarantee future messages will reach the inbox. No invitation or media account was created.\n\nTest reference: "
        + str(message["Message-ID"])
        + "\n"
    )
    receipt = InvitationEmailTest(
        request_key=key,
        created_at=now,
        recipient=recipient,
        sender=sender,
        message_id=str(message["Message-ID"]),
        state="sending",
        stage="connection",
        smtp_host=config["host"],
        smtp_port=port,
        smtp_security=config["security"],
    )
    db.session.add(receipt)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = db.session.get(InvitationEmailTest, key)
        if existing is None:
            raise
        return existing
    result = _deliver(message, recipient, config, password)
    receipt.state, receipt.error, receipt.stage, receipt.smtp_code = (
        result.state,
        result.error,
        result.stage,
        result.smtp_code,
    )
    db.session.commit()
    return receipt


def test_state(receipt):
    if (
        receipt.state == "sending"
        and _aware(receipt.created_at) < datetime.now(UTC) - LEASE
    ):
        return "unknown"
    return receipt.state
