"""Bind approved portal identities to individual Seerr accounts."""

import sqlalchemy as sa
from alembic import op

revision = "20261223_seerr"
down_revision = "20261222_shared_login"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "seerr_link",
        sa.Column("person", sa.String(48), primary_key=True),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("remote_id", sa.Integer, nullable=False, unique=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
    )


def downgrade():
    op.drop_table("seerr_link")
