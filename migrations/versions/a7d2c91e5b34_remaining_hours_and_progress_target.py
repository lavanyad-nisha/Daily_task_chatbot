"""remaining hours and the openproject_progress sync target

Revision ID: a7d2c91e5b34
Revises: f629c23eba1e
Create Date: 2026-12-07 15:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a7d2c91e5b34'
down_revision: Union[str, Sequence[str], None] = 'f629c23eba1e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema.

    - dsr_entries.remaining_hours: the hours the employee says are left on the task (optional).
    - Adds the openproject_progress sync target (the target CHECK is replaced).
    """
    op.add_column("dsr_entries", sa.Column("remaining_hours", sa.Numeric(6, 2), nullable=True))
    op.create_check_constraint(
        op.f("ck_dsr_entries_remaining_hours_range"),
        "dsr_entries",
        "remaining_hours IS NULL OR (remaining_hours >= 0 AND remaining_hours <= 9999)",
    )
    op.drop_constraint(op.f("ck_external_sync_records_target_valid"), "external_sync_records", type_="check")
    op.create_check_constraint(
        op.f("ck_external_sync_records_target_valid"),
        "external_sync_records",
        "target IN ('openproject_time', 'openproject_status', 'openproject_progress', 'jibble_time')",
    )


def downgrade() -> None:
    """Downgrade schema. Fails if any openproject_progress records exist."""
    op.drop_constraint(op.f("ck_external_sync_records_target_valid"), "external_sync_records", type_="check")
    op.create_check_constraint(
        op.f("ck_external_sync_records_target_valid"),
        "external_sync_records",
        "target IN ('openproject_time', 'openproject_status', 'jibble_time')",
    )
    op.drop_constraint(op.f("ck_dsr_entries_remaining_hours_range"), "dsr_entries", type_="check")
    op.drop_column("dsr_entries", "remaining_hours")
