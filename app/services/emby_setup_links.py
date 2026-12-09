"""Issue/revoke owned setup links for an exact existing Emby account.

Fresh read-only Emby checks precede issuance. No account provisioning, permission
changes, or email sends happen here.
"""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import EmbyConnectSetup, EmbyConnectSetupAction, MediaServer, User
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
    original = (
        db.session.get(User, setup.user_id, populate_existing=True)
        if setup.user_id
        else None
    )
    return bool(
        original
        and setup.server_id == user.server_id == original.server_id
        and setup.external_user_id == user.token == original.token
    )


def live_guard(user, *, verification=False):
    """Recheck the exact selected account immediately before issuing/sending."""
    from app.services.emby_account_status import check_user

    target_key(user)
    binding = (user.id, user.server_id, user.token)
    current = db.session.get(User, user.id, populate_existing=True)
    if current is None or (current.id, current.server_id, current.token) != binding:
        raise ValueError(
            "This account changed. Reopen it before creating or sending a link."
        )
    server = db.session.get(MediaServer, user.server_id, populate_existing=True)
    if server is None or server.server_type != "emby":
        raise ValueError("Choose an existing Emby account.")
    try:
        status = check_user(current)
    except Exception:
        raise ValueError(
            "Emby could not confirm this account's status. Try again when the server is available."
        ) from None
    current = db.session.get(User, binding[0], populate_existing=True)
    server = db.session.get(MediaServer, binding[1], populate_existing=True)
    if (
        current is None
        or (current.id, current.server_id, current.token) != binding
        or server is None
        or server.server_type != "emby"
    ):
        raise ValueError(
            "This account changed during the check. Reopen it before continuing."
        )
    _status_guard(status, verification=verification)
    return status


def _status_guard(status, *, verification=False):
    if not isinstance(status, dict):
        raise ValueError(
            "Emby could not confirm this account's status. Try again later."
        )
    if verification:
        if (
            status.get("can_verify") is not True
            or status.get("state") not in ("linked", "pending")
            or not isinstance(status.get("connect_name"), str)
            or not status["connect_name"]
        ):
            raise ValueError(
                "This account is not eligible for Connect verification. Refresh its live status."
            )
    elif (
        status.get("can_setup") is not True
        or status.get("state") != "unlinked"
        or status.get("connect_name")
    ):
        raise ValueError(
            "Emby has not confirmed this account is unlinked. Refresh its live status; use verification for an existing link."
        )


def validate_setup(setup, user, status, *, verification=False):
    """Shared UI/service eligibility; local reads only, no remote requests/writes.

    Callers supply a fresh live status. Raises ValueError with a safe explanation
    when this saved link cannot be exposed or delivered for the chosen action.
    """
    from app.services.emby_existing_connect import available

    _status_guard(status, verification=verification)
    db.session.refresh(setup)
    if not is_current_target(setup, user) or not available(setup):
        raise ValueError(
            "This saved setup is unavailable or its account changed. Revoke it and generate a new link."
        )
    if setup.state == "complete":
        raise ValueError(
            "This setup is already completed. Revoke it before starting another setup."
        )
    if setup.state in ("support", "linking"):
        raise ValueError(
            "This setup needs administrator review. Revoke it before generating a new link."
        )
    if verification:
        if not setup.connect_name or setup.connect_name != status.get("connect_name"):
            raise ValueError(
                "This saved link does not match the current Connect account. Revoke it and generate a verification link."
            )
    elif setup.connect_name:
        raise ValueError(
            "This setup already recorded a Connect link and needs review. Revoke it before generating a new setup link."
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


def create_or_reuse(user, key, recipient_email="", *, verification=False):
    """One durable outcome per form; one unreleased slot per exact remote target."""
    active_key = target_key(user)
    previous = resolve_action(user, key)
    status = live_guard(user, verification=verification)
    if previous is not None:
        validate_setup(previous, user, status, verification=verification)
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
                    state="verify_ready" if verification else "connect_details",
                    connect_name=status["connect_name"] if verification else None,
                    created_at=now,
                    expires_at=now + timedelta(days=7),
                )
                db.session.add(setup)
                db.session.flush()
            else:
                validate_setup(setup, user, status, verification=verification)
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
                status = live_guard(user, verification=verification)
                validate_setup(previous, user, status, verification=verification)
                return previous
            status = live_guard(user, verification=verification)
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
