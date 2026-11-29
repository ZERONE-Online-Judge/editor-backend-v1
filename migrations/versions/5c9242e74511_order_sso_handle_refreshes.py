"""Preserve the order of shared SSO handle changes."""

from alembic import op
import sqlalchemy as sa

revision = "5c9242e74511"
down_revision = "79a2f3335120"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("sso_handle_changed_at", sa.BigInteger(), nullable=True))


def downgrade():
    op.drop_column("users", "sso_handle_changed_at")
