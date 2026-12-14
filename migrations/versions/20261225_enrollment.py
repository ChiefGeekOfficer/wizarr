"""Hub service enrollment and review history."""

import sqlalchemy as sa
from alembic import op

revision = "20261225_enrollment"
down_revision = "20261224_playback_platform"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "enrollment",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "source_user_id", sa.Integer, sa.ForeignKey("user.id", ondelete="SET NULL")
        ),
        sa.Column(
            "server_id",
            sa.Integer,
            sa.ForeignKey("media_server.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "invitation_id",
            sa.Integer,
            sa.ForeignKey("invitation.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("server_name", sa.String, nullable=False),
        sa.Column("username", sa.String, nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("policy_digest", sa.String(64), nullable=False),
        sa.Column("pending_key", sa.String(64), unique=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("decided_at", sa.DateTime),
    )
    op.create_index("ix_enrollment_state", "enrollment", ["state"])
    op.create_index("ix_enrollment_source_user_id", "enrollment", ["source_user_id"])


def downgrade():
    op.drop_table("enrollment")
