"""Admin activity history, independent of playback sessions."""

import sqlalchemy as sa
from alembic import op

revision = "20261219_activity_log"
down_revision = "20261218_portal_devices"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "audit_event",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("occurred", sa.DateTime, nullable=False, index=True),
        sa.Column("category", sa.String(24), nullable=False),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(96), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("subject", sa.String(256), nullable=False),
        sa.Column("ip", sa.String(45)),
        sa.Column("browser", sa.String(80)),
    )
    op.create_table(
        "audit_subject",
        sa.Column(
            "event_id",
            sa.Integer,
            sa.ForeignKey("audit_event.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
            index=True,
        ),
    )


def downgrade():
    op.drop_table("audit_subject")
    op.drop_table("audit_event")
