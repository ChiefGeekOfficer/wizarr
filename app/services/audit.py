"""Structured admin history. Never pass request bodies, URLs, or exception text."""

import contextlib
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

from flask import current_app, has_request_context, request
from flask_login import current_user
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Settings, User

subjects = db.Table(
    "audit_subject",
    db.Column(
        "event_id",
        db.ForeignKey("audit_event.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    db.Column(
        "user_id",
        db.ForeignKey("user.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    ),
)


class Event(db.Model):
    __tablename__ = "audit_event"
    id = db.Column(db.Integer, primary_key=True)
    occurred = db.Column(db.DateTime, nullable=False, index=True)
    category = db.Column(db.String(24), nullable=False)
    action = db.Column(db.String(80), nullable=False)
    outcome = db.Column(db.String(16), nullable=False)
    reason = db.Column(db.String(96), nullable=False)
    actor = db.Column(db.String(128), nullable=False)
    subject = db.Column(db.String(256), nullable=False)
    ip = db.Column(db.String(45))
    browser = db.Column(db.String(80))
    users = db.relationship(User, secondary=subjects, passive_deletes=True)


RETENTION_KEY = "audit_retention_days"
PERIODS = (7, 30, 60, 90, 180, 365)
CATEGORIES = ("Portal", "Administration", "Invitations", "Playback", "Announcements")
OUTCOMES = ("Success", "Failed", "Blocked", "Queued")


def retention():
    setting = Settings.query.filter_by(key=RETENTION_KEY).first()
    if setting and setting.value in {str(n) for n in PERIODS}:
        return int(setting.value)
    return 90


def prune(app):
    with app.app_context():
        from app.services.announcements import Notice

        cutoff = datetime.now(UTC) - timedelta(days=retention())
        Notice.query.filter(Notice.created < cutoff).delete(synchronize_session=False)
        Event.query.filter(Event.occurred < cutoff).delete(synchronize_session=False)
        db.session.commit()


def record(
    category,
    action,
    users=(),
    *,
    outcome="Success",
    reason="",
    actor=None,
    reference="",
    staged=False,
):
    """Stage with an existing mutation, or isolate a standalone observation."""
    try:
        ip = browser = None
        if has_request_context():
            from app.services.portal_devices import _label

            browser = _label()
            with contextlib.suppress(ValueError):
                ip = str(ip_address(request.remote_addr))
            if (
                actor is None
                and request.blueprint != "portal"
                and current_user.is_authenticated
            ):
                actor = f"Admin · {current_user.username}"
        names = ", ".join(
            f"{u.username} ({u.server.name})" if u.server else u.username for u in users
        )
        subject = " · ".join(filter(None, (reference, names)))
        event = Event(
            occurred=datetime.now(UTC),
            category=category,
            action=action,
            outcome=outcome,
            reason=reason,
            actor=(actor or ("Visitor" if has_request_context() else "System"))[:128],
            subject=subject[:256],
            ip=ip,
            browser=browser,
        )
        if staged:
            event.users = list(users)
            db.session.add(event)
            return None
        ids = [u.id for u in users]
        with Session(db.engine) as writer:
            if ids:
                event.users = list(
                    writer.scalars(db.select(User).where(User.id.in_(ids)))
                )
            writer.add(event)
            writer.flush()
            event_id = event.id
            writer.commit()
            return event_id
    except Exception:
        # Authentication and mail delivery must not depend on telemetry.
        current_app.logger.warning("Could not record activity event")


def mail_result(event_id, sent):
    if event_id:
        try:
            with Session(db.engine) as writer:
                writer.execute(
                    db.update(Event)
                    .where(Event.id == event_id, Event.outcome == "Queued")
                    .values(
                        outcome="Success" if sent else "Failed",
                        reason="Accepted by mail server"
                        if sent
                        else "Mail delivery unconfirmed",
                    )
                )
                writer.commit()
        except Exception:
            current_app.logger.warning("Could not record mail status")


def portal(action, users=(), **kwargs):
    record("Portal", action, users, actor="Member" if users else "Visitor", **kwargs)


def denied(address):
    """Match for diagnostics only. Do not persist arbitrary visitor input."""
    matches = (
        User.query.filter(
            db.func.lower(db.func.trim(User.email)) == address.lower()
        ).all()
        if address
        else []
    )
    reason = "Email not recognized"
    if matches:
        from app.services.portal_auth import _mailbox_accounts

        reason = (
            "Conflicting approvals"
            if len(_mailbox_accounts(address)) > 1
            else "No active approval"
        )
    record(
        "Portal",
        "Sign-in requested",
        matches,
        outcome="Blocked",
        reason=reason,
        actor="Visitor",
    )
