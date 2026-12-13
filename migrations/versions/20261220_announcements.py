"""Private announcement queue and optional portal notices."""

import sqlalchemy as sa
from alembic import op

revision = "20261220_announcements"
down_revision = "20261219_activity_log"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "announcement",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("request_key", sa.String(48), nullable=False, unique=True),
        sa.Column("created", sa.DateTime, nullable=False, index=True),
        sa.Column("subject", sa.String(150), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("audience", sa.String(255), nullable=False),
        sa.Column(
            "server_id",
            sa.Integer,
            sa.ForeignKey("media_server.id", ondelete="SET NULL"),
        ),
        sa.Column("all_servers", sa.Boolean, nullable=False),
        sa.Column("visible_until", sa.DateTime, index=True),
        sa.Column("sender", sa.String(320), nullable=False),
        sa.Column("brand", sa.String(80), nullable=False),
    )
    op.create_table(
        "announcement_delivery",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "notice_id",
            sa.Integer,
            sa.ForeignKey("announcement.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("address", sa.String(320), nullable=False),
        sa.Column("account_ids", sa.JSON, nullable=False),
        sa.Column("state", sa.String(16), nullable=False, index=True),
        sa.Column("changed", sa.DateTime, nullable=False),
        sa.UniqueConstraint("notice_id", "address"),
    )


def downgrade():
    op.drop_table("announcement_delivery")
    op.drop_table("announcement")
