"""Add safe Connect diagnostics and a shared status-check throttle."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_connect_checks"
down_revision = "20261208_emby_lan_visibility"
branch_labels = None
depends_on = None


def upgrade():
    for name, kind in (
        ("diagnostic_stage", sa.String(32)),
        ("diagnostic_code", sa.String(32)),
        ("diagnostic_http_status", sa.Integer()),
        ("diagnostic_at", sa.DateTime()),
        ("last_checked_at", sa.DateTime()),
        ("link_is_pending", sa.Boolean()),
        ("link_is_new_user_invitation", sa.Boolean()),
        ("connect_pin_secret", sa.Text()),
        ("connect_pin_created_at", sa.DateTime()),
        ("connect_verified_at", sa.DateTime()),
    ):
        op.add_column("emby_connect_onboarding", sa.Column(name, kind, nullable=True))


def downgrade():
    for name in (
        "connect_verified_at",
        "connect_pin_created_at",
        "connect_pin_secret",
        "link_is_new_user_invitation",
        "link_is_pending",
        "last_checked_at",
        "diagnostic_at",
        "diagnostic_http_status",
        "diagnostic_code",
        "diagnostic_stage",
    ):
        op.drop_column("emby_connect_onboarding", name)
