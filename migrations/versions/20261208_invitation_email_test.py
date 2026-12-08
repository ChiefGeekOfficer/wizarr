"""Add durable diagnostic email receipts without creating invitations or users."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_invitation_email_test"
down_revision = "20261208_invitation_delivery"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "invitation_email_attempt", sa.Column("sender", sa.String(320), nullable=True)
    )
    op.add_column(
        "invitation_email_attempt",
        sa.Column("message_id", sa.String(512), nullable=True),
    )
    op.create_table(
        "invitation_email_test",
        sa.Column("request_key", sa.String(64), primary_key=True),
        sa.Column("smtp_host", sa.String(253), nullable=False),
        sa.Column("smtp_port", sa.Integer(), nullable=False),
        sa.Column("smtp_security", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("recipient", sa.String(320), nullable=False),
        sa.Column("sender", sa.String(320), nullable=False),
        sa.Column("message_id", sa.String(512), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("stage", sa.String(24), nullable=False),
        sa.Column("smtp_code", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(255), nullable=True),
    )


def downgrade():
    op.drop_table("invitation_email_test")
    op.drop_column("invitation_email_attempt", "message_id")
    op.drop_column("invitation_email_attempt", "sender")
