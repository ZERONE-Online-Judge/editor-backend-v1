"""Track private Editor workspaces by upstream version and importing user."""
from alembic import op
import sqlalchemy as sa

revision = "7a78ae9e58ba"
down_revision = "6bd843c572e1"
branch_labels = depends_on = None


def upgrade():
    op.create_table("import_sources",
        sa.Column("problem_id", sa.String(32), sa.ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key", sa.String(64), nullable=True, unique=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reference", sa.String(80), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False))


def downgrade():
    op.drop_table("import_sources")
