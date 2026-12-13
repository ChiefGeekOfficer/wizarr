"""One advance notice for each approved media account and expiration time."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import User
from app.services import invitation_email, portal_auth
from app.services.portal_auth import PortalGrant, PortalReminder

logger = logging.getLogger(__name__)


def send_expiry_reminders(app):
    if not app.config.get("PORTAL_EXPIRY_REMINDERS"):
        return
    with app.app_context():
        if not portal_auth.portal_available():
            return
        now = datetime.now(UTC)
        candidates = (
            db.session.query(User.id, User.expires)
            .join(PortalGrant, PortalGrant.user_id == User.id)
            .outerjoin(
                PortalReminder,
                (PortalReminder.user_id == User.id)
                & (PortalReminder.expires_at == User.expires),
            )
            .filter(
                PortalReminder.user_id.is_(None),
                User.expires > now,
                User.expires <= now + timedelta(days=7),
            )
            .order_by(User.expires)
            .all()
        )
        for user_id, expires in candidates:
            _send_once(user_id, expires)


def _send_once(user_id, expires):
    user = db.session.get(User, user_id)
    if (
        not user
        or user.expires != expires
        or user not in portal_auth.approved_accounts(portal_auth.portal_email(user))
    ):
        return
    date = invitation_email._aware(expires).strftime("%Y-%m-%d at %H:%M UTC")
    mail = portal_auth.prepare_mail(
        portal_auth.communication_email(user),
        "/account",
        "Your media access expires soon",
        f"Access to {user.server.name} expires on {date}. "
        "Contact your administrator if you need more time.",
    )
    if not mail:
        return
    # Commit the unique claim before SMTP. An interrupted submission may have
    # reached the recipient, so subsequent runs must not repeat it.
    reminder = PortalReminder(user_id=user_id, expires_at=expires, state="claimed")
    db.session.add(reminder)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return
    result = invitation_email._deliver(*mail)
    reminder.state = result.state
    db.session.commit()
    if result.state != "sent":
        logger.warning(
            "Portal expiry reminder could not be confirmed at %s", result.stage
        )
