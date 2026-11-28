"""Record the owner's selected operator skills for general chats."""

import sqlalchemy as sa
from alembic import op

revision = "87c6d4a82195"
down_revision = "b4e8c1a7d924"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_skills",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("position", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "principal_id", "name"),
        sa.ForeignKeyConstraint(["tenant_id", "name"], ["skills.tenant_id", "skills.name"]),
    )
    op.execute("ALTER TABLE chat_skills ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE chat_skills FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY chat_skills_tenant_isolation ON chat_skills "
        "USING (tenant_id = current_setting('agent_core.tenant_id', true)) "
        "WITH CHECK (tenant_id = current_setting('agent_core.tenant_id', true))"
    )


def downgrade() -> None:
    # Hold concurrent writes and inspect all tenants. A refusal rolls the DDL back.
    op.execute("LOCK TABLE chat_skills IN ACCESS EXCLUSIVE MODE")
    op.execute("ALTER TABLE chat_skills DISABLE ROW LEVEL SECURITY")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM chat_skills)")):
        raise RuntimeError("Export and clear saved chat skill selections before downgrade.")
    op.drop_table("chat_skills")
