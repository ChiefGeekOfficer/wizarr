"""Native playback groups, durable work queue and verified item changes."""

from uuid import uuid4

from app.extensions import db
from app.native_models import utcnow


def revision():
    return uuid4().hex


class PlaybackGroup(db.Model):
    __tablename__ = "playback_group"
    id = db.Column(db.Integer, primary_key=True)
    identity_id = db.Column(
        db.Integer,
        db.ForeignKey("identity.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    user_ids = db.Column(db.JSON, nullable=False)
    binding = db.Column(db.String(64), nullable=False)
    refs = db.Column(db.JSON, nullable=False, default=dict)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    approved = db.Column(db.Boolean, nullable=False, default=False)
    user_paused = db.Column(db.Boolean, nullable=False, default=False)
    sync_resume = db.Column(db.Boolean, nullable=False, default=False)
    sync_unwatched = db.Column(db.Boolean, nullable=False, default=False)
    interval_minutes = db.Column(db.Integer, nullable=False, default=5)
    status = db.Column(db.String(16), nullable=False, default="queued")
    task = db.Column(db.String(16), nullable=False, default="preview")
    rollback_id = db.Column(db.Integer)
    message = db.Column(db.String(500), nullable=False, default="Preview queued.")
    revision = db.Column(db.String(32), nullable=False, default=revision)
    signature = db.Column(db.String(64))
    lease = db.Column(db.String(32))
    lease_until = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_success = db.Column(db.DateTime)
    next_run = db.Column(db.DateTime)
    counts = db.Column(db.JSON, nullable=False, default=dict)
    preview = db.deferred(db.Column(db.JSON, nullable=False, default=list))
    baseline = db.deferred(db.Column(db.JSON, nullable=False, default=dict))


class PlaybackChange(db.Model):
    __tablename__ = "playback_change"
    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(
        db.Integer,
        db.ForeignKey("playback_group.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(db.Integer, nullable=False)
    item_id = db.Column(db.String(255), nullable=False)
    title = db.Column(db.String(500), nullable=False)
    media_key = db.Column(db.String(64), nullable=False)
    before = db.Column(db.JSON, nullable=False)
    after = db.Column(db.JSON, nullable=False)
    status = db.Column(db.String(16), nullable=False, default="writing")
    reversible = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
