"""Cache automatic, read-only WatchState account discovery."""

import sqlalchemy as sa
from alembic import op

revision = "20261210_ws_discovery"
down_revision = "20261209_watchstate"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "watchstate_discovery",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("message", sa.String(500), nullable=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_watchstate_discovery_state", "watchstate_discovery", ["state"])


def downgrade():
    op.drop_table("watchstate_discovery")
