"""Add opt-in Emby Connect invitations and a durable redemption journal."""

import sqlalchemy as sa
from alembic import op

revision = "20261207_emby_connect"
down_revision = "20261201_admin_session_token"
branch_labels = None
depends_on = None


def upgrade():
    # Additive: no table rebuild/cascades and no reinterpretation of old invites.
    op.add_column(
        "invitation", sa.Column("emby_account_mode", sa.String(16), nullable=True)
    )
    op.create_table(
        "emby_connect_onboarding",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "invitation_id",
            sa.Integer(),
            sa.ForeignKey("invitation.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "server_id",
            sa.Integer(),
            sa.ForeignKey("media_server.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("slot", sa.String(64), nullable=False),
        sa.Column("owner_hash", sa.String(64), nullable=False),
        sa.Column("username", sa.String(255), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("connect_email", sa.String(320), nullable=False),
        sa.Column("external_user_id", sa.String(64), nullable=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("connect_name", sa.String(255), nullable=True),
        sa.Column("locked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("invitation_id", "slot"),
        sa.UniqueConstraint("server_id", "username"),
    )


def downgrade():
    op.drop_table("emby_connect_onboarding")
    # Native DROP COLUMN avoids rebuilding invitation and cascading its children.
    op.drop_column("invitation", "emby_account_mode")
