"""Opt-in setup guides and independent Plex portal contacts."""

import sqlalchemy as sa
from alembic import op

revision = "20261221_member_hub"
down_revision = "20261220_announcements"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("portal_grant", sa.Column("contact_email", sa.String(320)))
    op.add_column(
        "wizard_step",
        sa.Column(
            "visibility", sa.String(16), nullable=False, server_default="onboarding"
        ),
    )


def downgrade():
    op.drop_column("wizard_step", "visibility")
    op.drop_column("portal_grant", "contact_email")
