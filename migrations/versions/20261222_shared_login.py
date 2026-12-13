"""Opt-in shared sign-in for an explicitly reviewed set of portal grants."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_shared_login"
down_revision = "20261221_member_hub"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("portal_grant", sa.Column("shared_binding", sa.String(65)))


def downgrade():
    op.drop_column("portal_grant", "shared_binding")
