"""Reserve the private schema for owner-created project tables (ADR-0374)."""

from alembic import context, op

revision = "f51e92b047c3"
down_revision = "87c6d4a82195"
branch_labels = None
depends_on = None
PRESERVE_PROJECT_CATALOGS = "preserve_project_catalogs"


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF to_regnamespace('veetbot_projects_parked') IS NOT NULL THEN
                RAISE EXCEPTION 'Restore veetbot_projects_parked before upgrading';
            END IF;
        END $$
    """)
    op.execute("CREATE SCHEMA IF NOT EXISTS veetbot_projects")
    op.execute("REVOKE ALL ON SCHEMA veetbot_projects FROM PUBLIC")


def downgrade() -> None:
    if context.get_x_argument(as_dictionary=True).get(PRESERVE_PROJECT_CATALOGS) == "1":
        # PostgreSQL commits the rename and Alembic's version update together.
        op.execute("ALTER SCHEMA veetbot_projects RENAME TO veetbot_projects_parked")
        return
    # RESTRICT refuses to discard a catalog, including one populated before release.
    op.execute("DROP SCHEMA veetbot_projects RESTRICT")
