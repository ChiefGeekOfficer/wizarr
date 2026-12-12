"""A single current access request per account, and recent playback devices."""

from datetime import UTC, datetime
from uuid import uuid4

from flask_babel import lazy_gettext as _

from app.extensions import db
from app.models import ActivitySession, Settings, User

REQUEST_TYPES = {
    "extension": _("Extend access"),
    "library": _("Add a library"),
    "server": _("Join another server"),
}


class PortalRequest(db.Model):
    __tablename__ = "portal_request"
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    user = db.relationship(User)
    reference = db.Column(db.String(32), nullable=False, default=lambda: uuid4().hex)
    kind = db.Column(db.String(16), nullable=False)
    details = db.Column(db.String(300), nullable=False)
    status = db.Column(db.String(16), nullable=False, default="pending")
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(UTC)
    )


def requests_enabled():
    setting = Settings.query.filter_by(key="portal_requests_enabled").first()
    return bool(setting and (setting.value or "").lower() == "true")


def pending_requests():
    return (
        PortalRequest.query.filter_by(status="pending")
        .options(db.joinedload(PortalRequest.user).joinedload(User.server))
        .order_by(PortalRequest.created_at)
        .limit(50)
        .all()
    )


def portal_extras(accounts):
    ids = [user.id for user in accounts]
    requests = PortalRequest.query.filter(PortalRequest.user_id.in_(ids)).all()
    # Do not trust usernames, inferred identities or a shared household device.
    activity = ActivitySession
    devices = (
        db.session.query(
            User.username,
            activity.device_name,
            activity.client_name,
            db.func.max(activity.started_at).label("last_seen"),
        )
        .join(User, User.id == activity.wizarr_user_id)
        .filter(
            User.id.in_(ids),
            activity.server_id == User.server_id,
            activity.user_id == User.remote_user_id,
            activity.user_id != "",
            activity.device_name.isnot(None),
            activity.device_name != "",
        )
        .group_by(User.id, User.username, activity.device_name, activity.client_name)
        .order_by(db.desc("last_seen"))
        .limit(8)
        .all()
    )
    return {
        "requests_enabled": requests_enabled(),
        "access_requests": requests,
        "request_types": REQUEST_TYPES,
        "devices": devices,
    }
