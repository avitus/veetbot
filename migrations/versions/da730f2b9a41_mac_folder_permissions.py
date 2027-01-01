"""Allow independent Mac folder grants and bounded device read responses."""

import sqlalchemy as sa
from alembic import op

revision = "da730f2b9a41"
down_revision = "f51e92b047c3"
branch_labels = None
depends_on = None

_NAME = "ck_devices_device_capabilities_closed"
_PREFIX = (
    "jsonb_typeof(capabilities) = 'array' AND ("
    "capabilities <@ '[\"device.sms.send\"]'::jsonb OR ("
    "kind IN ('desktop','laptop') AND platform = 'macos' "
)


def upgrade() -> None:
    op.add_column("device_invocations", sa.Column("output", sa.Text(), nullable=True))
    op.drop_constraint(op.f(_NAME), "devices", type_="check")
    op.create_check_constraint(
        op.f(_NAME),
        "devices",
        _PREFIX + "AND jsonb_array_length(capabilities) BETWEEN 1 AND 24 "
        "AND NOT jsonb_path_exists(capabilities, "
        '\'$[*] ? (@.type() != "string" || !(@ like_regex '
        '"^device[.]folder[.](read|save|admin|write)_[a-f0-9]{32}$"))\')))',
    )


def downgrade() -> None:
    op.execute("SET LOCAL row_security = off")
    op.execute("LOCK TABLE devices, device_invocations IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM device_invocations WHERE output IS NOT NULL)")
    ):
        raise RuntimeError("Export and clear Mac read responses before downgrade.")
    op.drop_constraint(op.f(_NAME), "devices", type_="check")
    op.create_check_constraint(
        op.f(_NAME),
        "devices",
        _PREFIX + "AND jsonb_array_length(capabilities) = 1 "
        "AND jsonb_typeof(capabilities->0) = 'string' "
        "AND (capabilities->>0) ~ '^device[.]folder[.]write_[a-f0-9]{32}$'))",
    )
    op.drop_column("device_invocations", "output")
