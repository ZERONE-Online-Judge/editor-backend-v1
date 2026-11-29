"""Store the shared SSO profile alongside the legacy Editor profile."""

from alembic import op
import sqlalchemy as sa

revision = "79a2f3335120"
down_revision = "f1439c8e620a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("sso_handle", sa.String(40), nullable=True))
    op.add_column("users", sa.Column("sso_display_name", sa.String(120), nullable=True))


def downgrade():
    op.drop_column("users", "sso_display_name")
    op.drop_column("users", "sso_handle")
