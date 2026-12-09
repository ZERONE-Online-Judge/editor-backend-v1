"""Queue immutable checker preparations after Editor saves."""
from alembic import op
import sqlalchemy as sa

revision='6bd843c572e1'
down_revision='5c9242e74511'
branch_labels=None
depends_on=None


def upgrade():
    op.create_table('prepared_checker_warm',sa.Column('problem_id',sa.String(32),sa.ForeignKey('problems.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('document',sa.JSON(),nullable=False),sa.Column('fingerprint',sa.String(64),nullable=False),
        sa.Column('state',sa.String(20),nullable=False),sa.Column('updated_at',sa.Integer(),nullable=False),
        sa.Column('attempts',sa.Integer(),nullable=False),sa.Column('result',sa.JSON(),nullable=False))


def downgrade():
    op.drop_table('prepared_checker_warm')
