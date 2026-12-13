"""Optional remembered member browsers. Existing sessions are not enrolled."""

import sqlalchemy as sa
from alembic import op

revision = "20261218_portal_devices"
down_revision = "20261217_playback_sync"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "portal_device",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("binding", sa.String(64), nullable=False, index=True),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("last_used", sa.DateTime, nullable=False),
        sa.Column("expires_at", sa.DateTime, nullable=False, index=True),
    )


def downgrade():
    op.drop_table("portal_device")
