"""Opt-in portal access, single-use email links and access requests."""

import sqlalchemy as sa
from alembic import op

revision = "20261215_account_portal"
down_revision = "20261214_seerr_media_users"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "portal_token",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_portal_token_expires_at", "portal_token", ["expires_at"])
    op.create_table(
        "portal_grant",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("nonce", sa.String(32), nullable=False),
    )
    op.create_table(
        "portal_request",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("reference", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("details", sa.String(300), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    for table in ("portal_request", "portal_grant", "portal_token"):
        op.drop_table(table)
