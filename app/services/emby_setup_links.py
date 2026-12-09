"""Issue/revoke owned setup links for an exact existing Emby account.

No remote requests, account provisioning, permission changes, or email sends.
"""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import EmbyConnectSetup, EmbyConnectSetupAction, User
from app.services.invitation_email import email_address

LEASE = timedelta(minutes=10)


def target_key(user):
    if (
        not user.id
        or not user.server_id
        or not user.server
        or user.server.server_type != "emby"
        or not isinstance(user.token, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", user.token or "")
    ):
        raise ValueError("Choose an existing Emby user with a valid server account ID.")
    return hashlib.sha256(f"{user.server_id}:{user.token}".encode()).hexdigest()


def history(user):
    key = target_key(user)
    return (
        EmbyConnectSetup.query.filter(
            or_(
                EmbyConnectSetup.user_id == user.id,
                EmbyConnectSetup.active_key == key,
                and_(
                    EmbyConnectSetup.server_id == user.server_id,
                    EmbyConnectSetup.external_user_id == user.token,
                ),
            )
        )
        .order_by(EmbyConnectSetup.created_at.desc(), EmbyConnectSetup.id.desc())
        .all()
    )


def is_current_target(setup, user):
    """Orphaned or rebound snapshots are history, never usable account links."""
    original = db.session.get(User, setup.user_id) if setup.user_id else None
    return bool(
        original
        and setup.server_id == user.server_id == original.server_id
        and setup.external_user_id == user.token == original.token
    )


def resolve_action(user, key):
    action = db.session.get(EmbyConnectSetupAction, key)
    if action is None:
        return None
    if action.user_id != user.id:
        raise ValueError("Reopen setup from the selected user.")
    setup = (
        db.session.get(EmbyConnectSetup, action.setup_id) if action.setup_id else None
    )
    if setup is None:
        raise ValueError(
            "This action referred to a removed setup link. Reopen the user to start a new action."
        )
    return setup


def create_or_reuse(user, key, recipient_email=""):
    """One durable outcome per form; one unreleased slot per exact remote target."""
    active_key = target_key(user)
    previous = resolve_action(user, key)
    if previous is not None:
        return previous
    recipient = email_address(recipient_email) if recipient_email.strip() else ""
    for _ in range(2):
        try:
            setup = EmbyConnectSetup.query.filter_by(active_key=active_key).first()
            if setup is None:
                now = datetime.now(UTC).replace(tzinfo=None)
                setup = EmbyConnectSetup(
                    code=secrets.token_hex(32),
                    user_id=user.id,
                    server_id=user.server_id,
                    external_user_id=user.token,
                    username=user.username,
                    email=user.email or "",
                    recipient_email=recipient,
                    active_key=active_key,
                    state="connect_details",
                    created_at=now,
                    expires_at=now + timedelta(days=7),
                )
                db.session.add(setup)
                db.session.flush()
            db.session.add(
                EmbyConnectSetupAction(
                    request_key=key, user_id=user.id, setup_id=setup.id
                )
            )
            db.session.commit()
            return setup
        except IntegrityError:
            db.session.rollback()
            previous = resolve_action(user, key)
            if previous is not None:
                return previous
    raise ValueError(
        "Another request changed this setup. Refresh its history and try again."
    )


def revoke(setup):
    """Invalidate only this link, without unlinking or changing any Emby user."""
    if setup.revoked_at:
        return
    now = datetime.now(UTC).replace(tzinfo=None)
    updated = db.session.execute(
        db.update(EmbyConnectSetup)
        .where(
            EmbyConnectSetup.id == setup.id,
            EmbyConnectSetup.revoked_at.is_(None),
            or_(
                EmbyConnectSetup.locked_at.is_(None),
                EmbyConnectSetup.locked_at < now - LEASE,
            ),
            or_(
                EmbyConnectSetup.email_status.is_(None),
                EmbyConnectSetup.email_status != "sending",
                EmbyConnectSetup.email_attempted_at < now - LEASE,
            ),
        )
        .values(
            revoked_at=now,
            active_key=None,
            connect_pin_secret=None,
            connect_pin_created_at=None,
        )
    ).rowcount
    db.session.commit()
    db.session.refresh(setup)
    if not updated and not setup.revoked_at:
        raise ValueError(
            "Setup or email delivery is running. Wait for it to finish before revoking this link."
        )
