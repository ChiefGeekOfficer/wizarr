"""Remember a platform for each approved Seerr link."""

import sqlalchemy as sa
from alembic import op

revision = "20261224_playback_platform"
down_revision = "20261223_seerr"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("seerr_link", sa.Column("playback_platform", sa.String(16)))


def downgrade():
    with op.batch_alter_table("seerr_link") as batch:
        batch.drop_column("playback_platform")
