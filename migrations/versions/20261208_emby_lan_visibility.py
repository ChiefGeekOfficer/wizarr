"""Snapshot LAN visibility for new Emby invitations; preserve existing users."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_emby_lan_visibility"
down_revision = "20261208_user_server_invites"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "media_server",
        sa.Column(
            "emby_hide_users_from_lan",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
    )
    op.add_column(
        "invitation", sa.Column("emby_lan_visibility", sa.JSON(), nullable=True)
    )


def downgrade():
    op.drop_column("invitation", "emby_lan_visibility")
    op.drop_column("media_server", "emby_hide_users_from_lan")
