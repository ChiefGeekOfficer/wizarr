"""Journal native one-time watched-state migrations independently of WatchState."""

import sqlalchemy as sa
from alembic import op

revision = "20261213_native_migration"
down_revision = "20261212_person_links"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_migration_job",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "source_user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "target_user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("identity_id", sa.Integer(), nullable=False),
        sa.Column("source_ref", sa.JSON(), nullable=False),
        sa.Column("target_ref", sa.JSON(), nullable=False),
        sa.Column("source_config", sa.String(64), nullable=False),
        sa.Column("target_config", sa.String(64), nullable=False),
        sa.Column("active_key", sa.String(512), unique=True, nullable=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("message", sa.String(500), nullable=True),
        sa.Column("lease", sa.String(64), nullable=True),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("preview_at", sa.DateTime(), nullable=True),
        sa.Column("recheck_cursor", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "native_migration_item",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "job_id",
            sa.Integer(),
            sa.ForeignKey("native_migration_job.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_id", sa.String(255), nullable=False),
        sa.Column("target_id", sa.String(255), nullable=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("source_fingerprint", sa.JSON(), nullable=False),
        sa.Column("target_fingerprint", sa.JSON(), nullable=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("message", sa.String(300), nullable=True),
        sa.UniqueConstraint("job_id", "source_id"),
    )
    op.create_index(
        "ix_native_migration_item_job_id", "native_migration_item", ["job_id"]
    )


def downgrade():
    op.drop_table("native_migration_item")
    op.drop_table("native_migration_job")
