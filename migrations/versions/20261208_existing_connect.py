"""Add dedicated Connect setup links for existing Emby accounts."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_existing_connect"
down_revision = "20261208_connect_checks"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "emby_connect_setup",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False, unique=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "server_id",
            sa.Integer(),
            sa.ForeignKey("media_server.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("external_user_id", sa.String(length=64), nullable=False),
        sa.Column("username", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("recipient_email", sa.String(length=320), nullable=True),
        sa.Column("owner_hash", sa.String(length=64), nullable=True),
        sa.Column("active_key", sa.String(length=64), nullable=True, unique=True),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("locked_at", sa.DateTime(), nullable=True),
        sa.Column("connect_email", sa.String(length=320), nullable=False),
        sa.Column("connect_name", sa.String(length=255), nullable=True),
        sa.Column("link_is_pending", sa.Boolean(), nullable=True),
        sa.Column("link_is_new_user_invitation", sa.Boolean(), nullable=True),
        sa.Column("connect_pin_secret", sa.Text(), nullable=True),
        sa.Column("connect_pin_created_at", sa.DateTime(), nullable=True),
        sa.Column("connect_verified_at", sa.DateTime(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(), nullable=True),
        sa.Column("diagnostic_stage", sa.String(length=32), nullable=True),
        sa.Column("diagnostic_code", sa.String(length=32), nullable=True),
        sa.Column("diagnostic_http_status", sa.Integer(), nullable=True),
        sa.Column("diagnostic_at", sa.DateTime(), nullable=True),
        sa.Column("email_status", sa.String(length=24), nullable=True),
        sa.Column("email_request_key", sa.String(length=64), nullable=True),
        sa.Column("email_attempted_at", sa.DateTime(), nullable=True),
        sa.Column("email_sent_at", sa.DateTime(), nullable=True),
        sa.Column("email_error", sa.String(length=255), nullable=True),
    )
    op.create_table(
        "emby_connect_setup_action",
        sa.Column(
            "request_key", sa.String(length=64), primary_key=True, nullable=False
        ),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column(
            "setup_id",
            sa.Integer(),
            sa.ForeignKey("emby_connect_setup.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_table(
        "emby_connect_setup_mail",
        sa.Column(
            "request_key", sa.String(length=64), primary_key=True, nullable=False
        ),
        sa.Column(
            "setup_id",
            sa.Integer(),
            sa.ForeignKey("emby_connect_setup.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("sender", sa.String(length=320), nullable=False),
        sa.Column("recipient", sa.String(length=320), nullable=False),
        sa.Column("message_id", sa.String(length=512), nullable=False),
        sa.Column("smtp_host", sa.String(length=253), nullable=False),
        sa.Column("smtp_port", sa.Integer(), nullable=False),
        sa.Column("smtp_security", sa.String(length=16), nullable=False),
        sa.Column("state", sa.String(length=24), nullable=False),
        sa.Column("stage", sa.String(length=24), nullable=False),
        sa.Column("smtp_code", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(length=255), nullable=True),
    )


def downgrade():
    op.drop_table("emby_connect_setup_mail")
    op.drop_table("emby_connect_setup_action")
    op.drop_table("emby_connect_setup")
