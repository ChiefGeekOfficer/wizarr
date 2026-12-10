"""Persist safe phase outcomes and import counters for WatchState syncs."""

import sqlalchemy as sa
from alembic import op

revision = "20261211_ws_results"
down_revision = "20261210_ws_discovery"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("watchstate_link") as batch:
        batch.add_column(sa.Column("result_details", sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table("watchstate_link") as batch:
        batch.drop_column("result_details")
