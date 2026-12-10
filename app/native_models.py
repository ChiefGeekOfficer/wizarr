"""Local migration journals. These never participate in media-server login."""

from datetime import UTC, datetime

from app.extensions import db


def utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


class NativeMigrationJob(db.Model):
    __tablename__ = "native_migration_job"
    id = db.Column(db.Integer, primary_key=True)
    source_user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    target_user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    identity_id = db.Column(db.Integer, nullable=False)
    source_ref = db.Column(db.JSON, nullable=False)
    target_ref = db.Column(db.JSON, nullable=False)
    source_config = db.Column(db.String(64), nullable=False)
    target_config = db.Column(db.String(64), nullable=False)
    active_key = db.Column(db.String(512), unique=True, nullable=True)
    state = db.Column(db.String(24), nullable=False, default="preparing")
    message = db.Column(db.String(500), nullable=True)
    lease = db.Column(db.String(64), nullable=True)
    lease_until = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    preview_at = db.Column(db.DateTime, nullable=True)
    recheck_cursor = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    source_user = db.relationship("User", foreign_keys=[source_user_id])
    target_user = db.relationship("User", foreign_keys=[target_user_id])
    items = db.relationship(
        "NativeMigrationItem", cascade="all, delete-orphan", passive_deletes=True
    )


class NativeMigrationItem(db.Model):
    __tablename__ = "native_migration_item"
    id = db.Column(db.Integer, primary_key=True)
    job_id = db.Column(
        db.Integer,
        db.ForeignKey("native_migration_job.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_id = db.Column(db.String(255), nullable=False)
    target_id = db.Column(db.String(255), nullable=True)
    title = db.Column(db.String(500), nullable=False)
    kind = db.Column(db.String(16), nullable=False)
    source_fingerprint = db.Column(db.JSON, nullable=False)
    target_fingerprint = db.Column(db.JSON, nullable=True)
    state = db.Column(db.String(24), nullable=False)
    message = db.Column(db.String(300), nullable=True)
    __table_args__ = (db.UniqueConstraint("job_id", "source_id"),)
