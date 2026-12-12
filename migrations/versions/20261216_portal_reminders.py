"""Deduplicate portal expiry reminders per account and expiry."""

import sqlalchemy as sa
from alembic import op

revision = "20261216_portal_reminders"
down_revision = "20261215_account_portal"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "portal_reminder",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("expires_at", sa.DateTime(), primary_key=True),
        sa.Column("state", sa.String(12), nullable=False),
    )


def downgrade():
    op.drop_table("portal_reminder")
