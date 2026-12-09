"""Add opt-in WatchState mapping and operation journal."""

import sqlalchemy as sa
from alembic import op

revision = "20261209_watchstate"
down_revision = "20261208_existing_connect"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "invitation", sa.Column("watchstate_mode", sa.String(16), nullable=True)
    )
    op.add_column(
        "invitation",
        sa.Column("watchstate_source_email", sa.String(320), nullable=True),
    )
    op.create_table(
        "watchstate_link",
        sa.Column("automatic", sa.Boolean(), nullable=False),
        sa.Column("command_submitted_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "plex_user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "emby_user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        *[
            sa.Column(name, sa.String(128), nullable=True)
            for name in (
                "identity",
                "plex_backend",
                "emby_backend",
                "plex_remote_id",
                "emby_remote_id",
                "plex_server_uuid",
                "emby_server_uuid",
                "command_token",
            )
        ],
        sa.Column("instance_url", sa.String(2048), nullable=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("message", sa.String(500), nullable=True),
        sa.Column("command", sa.String(512), nullable=True),
        sa.Column("phase", sa.String(24), nullable=True),
        sa.Column("original_flags", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("plex_user_id", "emby_user_id", name="uq_watchstate_pair"),
    )
    op.create_index("ix_watchstate_link_state", "watchstate_link", ["state"])


def downgrade():
    op.drop_table("watchstate_link")
    op.drop_column("invitation", "watchstate_source_email")
    op.drop_column("invitation", "watchstate_mode")
