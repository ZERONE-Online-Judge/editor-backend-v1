"""Small, recipient-scoped verification notices. No existing jobs are backfilled."""
from alembic import op
import sqlalchemy as sa

revision = "5ec4c3ca1cda"
down_revision = "7a78ae9e58ba"
branch_labels = depends_on = None


def upgrade():
    op.create_table("job_notices",
        sa.Column("job_id", sa.String(32), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("recipient", sa.String(36), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False),
        sa.Column("dismissed", sa.Boolean(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False))
    op.create_index("ix_job_notices_recipient_created", "job_notices", ["recipient", "created_at"])
    op.create_index("ix_job_notices_created_at", "job_notices", ["created_at"])


def downgrade():
    op.drop_table("job_notices")
