"""Add private invitation recipient metadata and durable email delivery state."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_invitation_delivery"
down_revision = "20261207_emby_connect"
branch_labels = None
depends_on = None


def upgrade():
    for name, kind in [
        ("recipient_name", sa.String(120)),
        ("recipient_email", sa.String(320)),
        ("private_note", sa.Text()),
        ("creation_key", sa.String(64)),
        ("email_status", sa.String(24)),
        ("email_request_key", sa.String(64)),
        ("email_attempted_at", sa.DateTime()),
        ("email_sent_at", sa.DateTime()),
        ("email_error", sa.String(255)),
    ]:
        op.add_column("invitation", sa.Column(name, kind, nullable=True))
    op.create_index(
        "ix_invitation_creation_key", "invitation", ["creation_key"], unique=True
    )

    op.create_table(
        "invitation_email_attempt",
        sa.Column("request_key", sa.String(64), primary_key=True),
        sa.Column(
            "invitation_id",
            sa.Integer(),
            sa.ForeignKey("invitation.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("invitation_email_attempt")
    op.drop_index("ix_invitation_creation_key", table_name="invitation")
    # Native DROP COLUMN preserves invitation associations (SQLite >= 3.35).
    for name in (
        "email_error",
        "email_sent_at",
        "email_attempted_at",
        "email_request_key",
        "email_status",
        "creation_key",
        "private_note",
        "recipient_email",
        "recipient_name",
    ):
        op.drop_column("invitation", name)
