"""Private enrollment notification history and delivery claims."""

import sqlalchemy as sa
from alembic import op

revision = "20261226_enrollment_mail"
down_revision = "20261225_enrollment"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "enrollment_mail",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "enrollment_id",
            sa.Integer,
            sa.ForeignKey("enrollment.id", ondelete="CASCADE"),
            index=True,
        ),
        sa.Column("event", sa.String(16), nullable=False),
        sa.Column("recipient", sa.String(320), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, index=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("claimed_at", sa.DateTime),
        sa.Column("error", sa.String(255)),
        sa.Column("retried", sa.Boolean, nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.UniqueConstraint("enrollment_id", "event", "recipient", "attempt"),
    )


def downgrade():
    op.drop_table("enrollment_mail")
