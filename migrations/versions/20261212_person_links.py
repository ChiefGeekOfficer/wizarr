"""Record explicit local person associations and authoritative media account IDs."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_person_links"
down_revision = "20261211_ws_results"
branch_labels = None
depends_on = None


def upgrade():
    # Native ADD COLUMN preserves user rows and all referencing history tables.
    op.add_column(
        "user", sa.Column("identity_link_source", sa.String(16), nullable=True)
    )
    op.add_column("user", sa.Column("remote_user_id", sa.String(255), nullable=True))
    op.add_column("user", sa.Column("remote_server_id", sa.String(255), nullable=True))
    op.create_index(
        "uq_user_server_remote_id", "user", ["server_id", "remote_user_id"], unique=True
    )


def downgrade():
    # Never rebuild user with batch_alter_table: SQLite DROP TABLE triggers FK
    # cascades/SET NULL in invitations, WatchState and activity history. Native
    # DROP COLUMN (also used by earlier migrations) keeps these references intact.
    op.drop_index("uq_user_server_remote_id", table_name="user")
    op.drop_column("user", "remote_server_id")
    op.drop_column("user", "remote_user_id")
    op.drop_column("user", "identity_link_source")
