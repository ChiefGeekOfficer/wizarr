"""Short-lived access to explicitly approved media accounts, separate from admins."""

import hashlib
import json
import logging
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from flask import current_app
from flask_babel import gettext as _

from app.extensions import db
from app.models import User
from app.services import invitation_email
from app.services.branding import member_message, member_name
from app.services.identity_linking import EXPLICIT_LINK_SOURCES

logger = logging.getLogger(__name__)
_TOKEN_TTL = timedelta(minutes=15)
# Bound queued secrets and message bodies even during an SMTP outage.
_mail_slots = BoundedSemaphore(24)
_mailer = ThreadPoolExecutor(max_workers=2, thread_name_prefix="portal-mail")


class PortalToken(db.Model):
    __tablename__ = "portal_token"

    digest = db.Column(db.String(64), primary_key=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    payload = db.Column(db.Text, nullable=False)


class PortalReminder(db.Model):
    __tablename__ = "portal_reminder"

    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    expires_at = db.Column(db.DateTime, primary_key=True)
    state = db.Column(db.String(12), nullable=False)


class PortalGrant(db.Model):
    __tablename__ = "portal_grant"

    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    binding = db.Column(db.String(64), nullable=False)
    nonce = db.Column(db.String(32), nullable=False)
    # Plex owns User.email. A verified portal contact lives only with its grant.
    contact_email = db.Column(db.String(320))
    # Role (primary/alternate) and digest of the exact grants reviewed together.
    shared_binding = db.Column(db.String(65))


def portal_email(user: User) -> str:
    """Return the effective sign-in address, independent of Plex profile edits."""
    if user.server and user.server.server_type == "plex" and user.id is not None:
        grant = db.session.get(PortalGrant, user.id)
        if grant and grant.contact_email:
            return grant.contact_email.strip()
    return (user.email or "").strip()


def _mailbox():
    return db.func.lower(
        db.func.trim(db.func.coalesce(PortalGrant.contact_email, User.email))
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def issue_token(payload: dict) -> str:
    """Commit an opaque, purpose-specific token. Only its digest goes to disk."""
    if not payload.get("purpose"):
        raise ValueError("Token purpose required")
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    PortalToken.query.filter(PortalToken.expires_at <= now).delete(
        synchronize_session=False
    )
    db.session.add(
        PortalToken(
            digest=_digest(token),
            expires_at=now + _TOKEN_TTL,
            payload=json.dumps(payload),
        )
    )
    db.session.commit()
    return token


def consume_token(token: str, purpose: str) -> dict | None:
    """Only the request winning the conditional delete may use this link."""
    if not token or len(token) != 43:
        return None
    digest = _digest(token)
    row = db.session.get(PortalToken, digest)
    if row is None:
        return None
    payload = json.loads(row.payload)
    if payload.get("purpose") != purpose:
        return None
    won = PortalToken.query.filter(
        PortalToken.digest == digest, PortalToken.expires_at > datetime.now(UTC)
    ).delete(synchronize_session=False)
    db.session.commit()
    return payload if won else None


def portal_eligible(user: User) -> bool:
    if (
        not user.server
        or user.server.server_type not in {"emby", "jellyfin", "plex"}
        or user.is_ldap_user is not False
        or user.is_admin is not False
        or user.is_disabled
        or (user.expires and invitation_email._aware(user.expires) <= datetime.now(UTC))
    ):
        return False
    try:
        address = portal_email(user)
        return invitation_email.email_address(address).lower() == address.lower()
    except ValueError:
        return False


def user_binding(user: User) -> str:
    """An edited email, reassignment or server change requires new approval."""
    return _digest(
        json.dumps(
            [
                user.id,
                user.email,
                user.username,
                user.server_id,
                user.identity_id,
                user.remote_server_id,
                user.remote_user_id,
                user.token,
                user.server.server_type,
                user.server.url,
                # Preserve all existing native grants through the upgrade.
                *([portal_email(user)] if user.server.server_type == "plex" else []),
            ]
        )
    )


def refresh_media_uuid(user: User, token: str) -> None:
    """Keep a matching approval when the same media UUID changes spelling.

    Emby Connect requires the current server spelling. Compare the previous
    binding before any other edits and never create or restore a revoked row.
    """

    def compact(value: str) -> str:
        return value.lower().replace("-", "")

    current = user.remote_user_id
    if (
        current
        and re.fullmatch(r"[0-9a-f]{32}", current)
        and compact(user.token) == current == compact(token)
        and user.server.server_type in {"emby", "jellyfin"}
    ):
        previous = user_binding(user)
        user.token = token
        PortalGrant.query.filter_by(user_id=user.id, binding=previous).update(
            {"binding": user_binding(user)}, synchronize_session="evaluate"
        )
    else:
        user.token = token


def portal_grant_state(user: User) -> str:
    """Distinguish a changed account from one the administrator turned off."""
    grant = db.session.get(PortalGrant, user.id)
    if not grant:
        return "off"
    if not user.server or grant.binding != user_binding(user):
        return "stale"
    return "approved"


def portal_granted(user: User) -> bool:
    return portal_grant_state(user) == "approved"


def grant_portal(accounts: list[User], enabled: bool) -> None:
    """Caller commits. Rotating the nonce invalidates old sessions and links."""
    if enabled and not all(portal_eligible(user) for user in accounts):
        raise ValueError(
            "Only active non-admin accounts with an email can be approved."
        )
    for user in accounts:
        grant = db.session.get(PortalGrant, user.id)
        if enabled:
            grant = grant or PortalGrant(user_id=user.id)
            grant.binding = user_binding(user)
            grant.nonce = secrets.token_hex(16)
            grant.shared_binding = None
            db.session.add(grant)
        elif grant:
            db.session.delete(grant)


def _one_person(users: list[User]) -> bool:
    """An email can authorize multiple accounts only after explicit linking."""
    return len(users) <= 1 or (
        users[0].identity_id is not None
        and all(
            user.identity_id == users[0].identity_id
            and user.identity_link_source in EXPLICIT_LINK_SOURCES
            for user in users
        )
        and len({user.server_id for user in users}) == len(users)
    )


def _grant_rows():
    return (
        db.session.query(User, PortalGrant)
        .join(PortalGrant, User.id == PortalGrant.user_id)
        .options(db.joinedload(User.server))
        .order_by(User.id)
    )


def _mailbox_accounts(address: str, *, active_only=True) -> list[User]:
    rows = _grant_rows().filter(_mailbox() == address.lower())
    return [
        user
        for user, grant in rows
        if user.server
        and portal_email(user).lower() == address.lower()
        and grant.binding == user_binding(user)
        and (not active_only or portal_eligible(user))
    ]


def approval_blockers(user: User, *, active_only=False) -> list[User]:
    """Reserve current approvals even during a temporary disable or expiry."""
    if not portal_eligible(user):
        return []
    others = [
        u
        for u in _mailbox_accounts(portal_email(user), active_only=active_only)
        if u.id != user.id
    ]
    return [] if _one_person([user, *others]) else others


def portal_conflicts() -> dict[str, list[User]]:
    """Find blocked mailboxes in one query, independently of Users pagination."""
    mailbox = _mailbox()
    duplicates = (
        db.select(mailbox)
        .select_from(User)
        .join(PortalGrant, User.id == PortalGrant.user_id)
        .group_by(mailbox)
        .having(db.func.count() > 1)
    )
    groups = {}
    for user, grant in _grant_rows().filter(mailbox.in_(duplicates)):
        if portal_eligible(user) and grant.binding == user_binding(user):
            groups.setdefault(portal_email(user).lower(), []).append((user, grant))
    # A resolution is valid only for the exact set of approvals reviewed.
    conflicts = {}
    for rows in groups.values():
        users = [u for u, _ in rows]
        if not _one_person(users):
            revision = _digest(json.dumps([(g.binding, g.nonce) for _, g in rows]))
            conflicts[revision] = users
    return conflicts


def approved_accounts(email: str) -> list[User]:
    """Never guess which person owns an ambiguous legacy approval."""
    try:
        address = invitation_email.email_address(email)
    except ValueError:
        return []
    users = _mailbox_accounts(address)
    if not users or not _one_person(users):
        return []
    # Login codes, re-verification and remembered browsers use the first
    # account. Keep the requested mailbox first even for alternate sign-ins.
    return users + [u for u in shared_accounts(users[0]) if u not in users]


def share_sign_in(accounts: list[User], primary: User) -> None:
    """Apply only after rotating and checking the reviewed portal grants."""
    if (
        primary not in accounts
        or not _one_person(accounts)
        or len({portal_email(u).lower() for u in accounts}) < 2
    ):
        raise ValueError("Select two different approved sign-in addresses.")
    binding = account_binding(accounts)
    for user in accounts:
        grant = db.session.get(PortalGrant, user.id)
        grant.shared_binding = ("P" if user == primary else "A") + binding


def shared_accounts(user: User) -> list[User]:
    """Return the approved group, primary first. Never infer trust from identity alone."""
    if not user.identity_id:
        return []
    grant = db.session.get(PortalGrant, user.id)
    if not grant or not grant.shared_binding:
        return []
    binding = grant.shared_binding[1:]
    rows = _grant_rows().filter(User.identity_id == user.identity_id).all()
    accounts = [
        account
        for account, row in rows
        if portal_eligible(account) and row.binding == user_binding(account)
    ]
    primary = [
        u for u, g in rows if g.shared_binding == "P" + binding and u in accounts
    ]
    if (
        len(primary) != 1
        or user not in accounts
        or not _one_person(accounts)
        or account_binding(accounts) != binding
        or any(
            not g.shared_binding or g.shared_binding[1:] != binding
            for u, g in rows
            if u in accounts
        )
        or any(approval_blockers(u) for u in accounts)
    ):
        return []
    return primary + [u for u in accounts if u != primary[0]]


def communication_email(user: User) -> str:
    """Primary for notices only. Never redirect authentication mail."""
    group = shared_accounts(user)
    return portal_email(group[0] if group else user)


def account_binding(accounts: list[User]) -> str:
    return _digest(
        json.dumps(
            sorted(
                (user_binding(user), db.session.get(PortalGrant, user.id).nonce)
                for user in accounts
            )
        )
    )


def _public_url(config: dict) -> str | None:
    if (
        config.get("enabled") != "true"
        or not config.get("host")
        or not config.get("from_email")
    ):
        return None
    try:
        base = invitation_email.public_base_url(config.get("public_url", ""))
    except ValueError:
        return None
    return base if urlsplit(base).scheme == "https" else None


def portal_available() -> bool:
    return bool(_public_url(invitation_email.settings()))


def _deliver(message, recipient, config, password, app, event_id):
    from app.services import audit

    sent = False
    try:
        result = invitation_email._deliver(message, recipient, config, password)
        sent = result.state == "sent"
        if not sent:
            logger.warning("Portal email could not be confirmed at %s", result.stage)
    finally:
        if event_id:
            with app.app_context():
                audit.mail_result(event_id, sent)


def prepare_mail(
    email: str, path: str, subject: str, introduction: str, footer: str = ""
):
    """Use only the configured HTTPS origin, never the incoming Host header."""
    config = invitation_email.settings()
    base = _public_url(config)
    if not base:
        return None
    try:
        recipient = invitation_email.email_address(email)
        password = (
            invitation_email._cipher().decrypt(config["password"].encode()).decode()
            if config.get("password")
            else ""
        )
        message = member_message(config, recipient, subject)
        message.set_content(
            f"{member_name()}\n\n{introduction}\n\n{base}{path}\n\n{footer}"
        )
        return message, recipient, config, password
    except (InvalidToken, ValueError, KeyError):
        logger.warning("Check portal mail configuration")
        return None


def send_link(
    email: str,
    path: str,
    subject: str,
    introduction: str,
    *,
    code: str | None = None,
    event_id: int | None = None,
) -> bool:
    if code is not None:
        introduction = _(
            "Your sign-in code is %(code)s.\n\n"
            "Enter this code in the browser where you requested it. "
            "To sign in on this device instead, open the link below.",
            code=code,
        )
        footer = _(
            "The code and link expire in 10 minutes. Using either will disable both. "
            "Never share your code or link. If you didn't request this email, ignore it."
        )
    else:
        footer = _(
            "This private link expires in 15 minutes and can be used once. "
            "If you didn't request it, ignore this email."
        )
    mail = prepare_mail(email, path, subject, introduction, footer)
    if not mail:
        return False
    delivery = (*mail, current_app._get_current_object(), event_id)
    # Keep SMTP latency out of the public response to avoid revealing membership.
    if current_app.testing:
        _deliver(*delivery)
    elif _mail_slots.acquire(blocking=False):
        try:
            task = _mailer.submit(_deliver, *delivery)
        except RuntimeError:
            _mail_slots.release()
            logger.warning("Portal mailer is shutting down")
            return False
        else:
            task.add_done_callback(lambda _: _mail_slots.release())
    else:
        logger.warning("Portal mail queue is full")
        return False
    return True
