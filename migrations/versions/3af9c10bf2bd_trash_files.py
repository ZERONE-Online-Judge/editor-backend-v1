"""Deferred removal of unreferenced editor files only."""
from alembic import op
import sqlalchemy as sa

revision = "3af9c10bf2bd"
down_revision = "5ec4c3ca1cda"
branch_labels = depends_on = None


def upgrade():
    op.create_table("trash_files",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("available_at", sa.Integer(), nullable=False))
    op.create_index("ix_trash_files_available_at", "trash_files", ["available_at"])


def downgrade():
    op.drop_table("trash_files")
