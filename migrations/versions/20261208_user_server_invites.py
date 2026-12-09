"""Track invitations originating from an existing user without linking accounts."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_user_server_invites"
down_revision = "20261208_invitation_email_test"
branch_labels = None
depends_on = None


def upgrade():
    # SQLite can add a nullable inline reference without rebuilding invitations
    # (and their association tables). Foreign-key enforcement preserves history
    # while removing the source reference if the original user is deleted.
    op.execute(
        'ALTER TABLE invitation ADD COLUMN source_user_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL'
    )
    op.add_column(
        "invitation", sa.Column("source_invite_key", sa.String(64), nullable=True)
    )
    op.create_index(
        "ix_invitation_source_invite_key",
        "invitation",
        ["source_invite_key"],
        unique=True,
    )

    op.create_table(
        "invitation_source_action",
        sa.Column("request_key", sa.String(64), primary_key=True),
        sa.Column(
            "invitation_id",
            sa.Integer(),
            sa.ForeignKey("invitation.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("source_user_id", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("invitation_source_action")
    op.drop_index("ix_invitation_source_invite_key", table_name="invitation")
    op.drop_column("invitation", "source_invite_key")
    op.drop_column("invitation", "source_user_id")
