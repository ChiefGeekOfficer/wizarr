"""Remember a member's browser without extending administrator authentication."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from flask import after_this_request, request, session
from flask_babel import gettext as _

from app.extensions import db
from app.models import User
from app.services import portal_auth as auth

COOKIE = "__Host-wizarr-portal"
LIFETIME = timedelta(days=30)


class PortalDevice(db.Model):
    __tablename__ = "portal_device"

    id = db.Column(db.String(32), primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    binding = db.Column(db.String(64), nullable=False, index=True)
    digest = db.Column(db.String(64), nullable=False, unique=True)
    label = db.Column(db.String(80), nullable=False)
    last_used = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)


def _label():
    # Keep a coarse description only. Never store the full user agent or IP.
    agent = request.user_agent.string.lower()
    names = (
        ("edg/", "Edge"),
        ("firefox/", "Firefox"),
        ("fxios/", "Firefox"),
        ("chrome/", "Chrome"),
        ("crios/", "Chrome"),
        ("safari/", "Safari"),
    )
    systems = (
        ("ipad", "iPad"),
        ("iphone", "iPhone"),
        ("android", "Android"),
        ("windows", "Windows"),
        ("macintosh", "Mac"),
        ("linux", "Linux"),
    )
    name = next((n for k, n in names if k in agent), _("Browser"))
    system = next((n for k, n in systems if k in agent), "")
    return f"{name} · {system}" if system else name


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _cookie(token=None, max_age=0):
    @after_this_request
    def write(response):
        response.set_cookie(
            COOKIE,
            token or "",
            max_age=max_age,
            path="/",
            secure=True,
            httponly=True,
            samesite="Lax",
        )
        return response


def remember(user_id, binding):
    """Replace this browser's credential on explicit opt-in at sign-in."""
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    PortalDevice.query.filter(PortalDevice.expires_at <= now).delete(
        synchronize_session=False
    )
    device = PortalDevice(
        id=secrets.token_hex(16),
        digest=_digest(token),
        user_id=user_id,
        binding=binding,
        label=_label(),
        last_used=now,
        expires_at=now + LIFETIME,
    )
    db.session.add(device)
    db.session.commit()
    _cookie(token, int(LIFETIME.total_seconds()))
    return device.id


def _active(binding):
    return PortalDevice.query.filter(
        PortalDevice.binding == binding, PortalDevice.expires_at > datetime.now(UTC)
    )


def trusted_browsers(binding):
    return _active(binding).order_by(PortalDevice.last_used.desc()).all()


def session_valid(state):
    """Check even an unexpired session so removing a device takes effect now."""
    if "device_id" not in state:
        return True
    return (
        _active(state["binding"]).filter_by(id=state["device_id"]).first() is not None
    )


def restore():
    """Rotate once when restoring a session, preserving the original expiry."""
    token = request.cookies.get(COOKIE)
    if not token or len(token) != 43:
        return None
    digest = _digest(token)
    now = datetime.now(UTC)
    device = PortalDevice.query.filter(
        PortalDevice.digest == digest, PortalDevice.expires_at > now
    ).first()
    if not device:
        return None
    user = db.session.get(User, device.user_id)
    accounts = auth.approved_accounts(auth.portal_email(user)) if user else []
    if not accounts or device.binding != auth.account_binding(accounts):
        return None

    replacement = secrets.token_urlsafe(32)
    remaining = int((device.expires_at.replace(tzinfo=UTC) - now).total_seconds())
    # A concurrent logout, revocation or restore must win over a stale read.
    state = {
        "email": auth.portal_email(user),
        "binding": device.binding,
        "device_id": device.id,
        "restored": True,
    }
    won = (
        _active(device.binding)
        .filter_by(id=device.id, digest=digest)
        .update(
            {"digest": _digest(replacement), "last_used": now},
            synchronize_session=False,
        )
    )
    db.session.commit()
    if not won:
        return None
    _cookie(replacement, remaining)
    return accounts, state


def revoke(device_id, binding):
    removed = _active(binding).filter_by(id=device_id).delete(synchronize_session=False)
    db.session.commit()
    return bool(removed)


def forget_current(*, clear_cookie=True):
    """Sign out even if the short-lived session expired before the POST."""
    state = session.get("portal") or {}
    if state.get("device_id"):
        PortalDevice.query.filter_by(
            id=state["device_id"], binding=state["binding"]
        ).delete(synchronize_session=False)
    token = request.cookies.get(COOKIE)
    if token:
        PortalDevice.query.filter_by(digest=_digest(token)).delete(
            synchronize_session=False
        )
        if clear_cookie:
            _cookie()
    if token or state.get("device_id"):
        db.session.commit()
