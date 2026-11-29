"""Keep common SSO handles separate from legacy Editor aliases."""

from alembic import op
import sqlalchemy as sa

revision = "79a2f3335120"
down_revision = "f1439c8e620a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("sso_handle", sa.String(40), nullable=True))
    # SQLite already accepts strings of any length in a VARCHAR column.
    if op.get_context().dialect.name != "sqlite":
        op.alter_column("users", "display_name", existing_type=sa.String(80),
                        type_=sa.String(120), existing_nullable=False)


def downgrade():
    if op.get_context().dialect.name != "sqlite":
        op.execute("UPDATE users SET display_name = substr(display_name, 1, 80) WHERE length(display_name) > 80")
        op.alter_column("users", "display_name", existing_type=sa.String(120),
                        type_=sa.String(80), existing_nullable=False)
    op.drop_column("users", "sso_handle")
