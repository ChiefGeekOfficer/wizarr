"""Opt in to exact-account Seerr imports for Jellyfin and Emby."""

import sqlalchemy as sa
from alembic import op

revision = "20261214_seerr_media_users"
down_revision = "20261213_native_migration"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("ombi_connection") as batch:
        batch.add_column(
            sa.Column(
                "provision_media_users",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade():
    with op.batch_alter_table("ombi_connection") as batch:
        batch.drop_column("provision_media_users")
