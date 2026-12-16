"""dsr_entries.proof_link and the openproject_comment sync target

Revision ID: f4d8b2c6e1a3
Revises: e3c7a1b5d9f2
Create Date: 2026-12-16 14:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f4d8b2c6e1a3'
down_revision: Union[str, Sequence[str], None] = 'e3c7a1b5d9f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("dsr_entries", sa.Column("proof_link", sa.Text(), nullable=True))
    op.drop_constraint(op.f("ck_external_sync_records_target_valid"), "external_sync_records", type_="check")
    op.create_check_constraint(
        op.f("ck_external_sync_records_target_valid"),
        "external_sync_records",
        "target IN ('openproject_time', 'openproject_status', 'openproject_progress', "
        "'openproject_comment', 'jibble_time')",
    )


def downgrade() -> None:
    """Fails if any openproject_comment records exist."""
    op.drop_constraint(op.f("ck_external_sync_records_target_valid"), "external_sync_records", type_="check")
    op.create_check_constraint(
        op.f("ck_external_sync_records_target_valid"),
        "external_sync_records",
        "target IN ('openproject_time', 'openproject_status', 'openproject_progress', 'jibble_time')",
    )
    op.drop_column("dsr_entries", "proof_link")
