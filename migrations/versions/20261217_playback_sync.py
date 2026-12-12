"""Native playback groups and write journal. Existing users are not enrolled."""

import sqlalchemy as sa
from alembic import op

revision = "20261217_playback_sync"
down_revision = "20261216_portal_reminders"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "playback_group",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "identity_id",
            sa.Integer,
            sa.ForeignKey("identity.id", ondelete="CASCADE"),
            unique=True,
            nullable=False,
        ),
        sa.Column("user_ids", sa.JSON, nullable=False),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("refs", sa.JSON, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("approved", sa.Boolean, nullable=False),
        sa.Column("user_paused", sa.Boolean, nullable=False),
        sa.Column("sync_resume", sa.Boolean, nullable=False),
        sa.Column("sync_unwatched", sa.Boolean, nullable=False),
        sa.Column("interval_minutes", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("task", sa.String(16), nullable=False),
        sa.Column("rollback_id", sa.Integer),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Column("revision", sa.String(32), nullable=False),
        sa.Column("signature", sa.String(64)),
        sa.Column("lease", sa.String(32)),
        sa.Column("lease_until", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("last_success", sa.DateTime),
        sa.Column("next_run", sa.DateTime),
        sa.Column("counts", sa.JSON, nullable=False),
        sa.Column("preview", sa.JSON, nullable=False),
        sa.Column("baseline", sa.JSON, nullable=False),
    )
    op.create_table(
        "playback_change",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "group_id",
            sa.Integer,
            sa.ForeignKey("playback_group.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("item_id", sa.String(255), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("media_key", sa.String(64), nullable=False),
        sa.Column("before", sa.JSON, nullable=False),
        sa.Column("after", sa.JSON, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reversible", sa.Boolean, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_playback_change_group_id", "playback_change", ["group_id"])


def downgrade():
    op.drop_table("playback_change")
    op.drop_table("playback_group")
