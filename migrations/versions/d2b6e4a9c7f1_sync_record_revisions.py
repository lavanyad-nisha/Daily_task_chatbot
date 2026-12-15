"""external_sync_records: revision and hours, so extra hours can follow a time entry that was already sent

Revision ID: d2b6e4a9c7f1
Revises: c9f4a2b7d1e8
Create Date: 2026-12-15 17:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd2b6e4a9c7f1'
down_revision: Union[str, Sequence[str], None] = 'c9f4a2b7d1e8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Existing rows become revision 0 with no hours of their own, which means 'the entry's hours'."""
    op.add_column("external_sync_records", sa.Column("revision", sa.Integer(), server_default="0", nullable=False))
    op.add_column("external_sync_records", sa.Column("hours", sa.Numeric(precision=4, scale=2), nullable=True))
    op.drop_constraint("uq_external_sync_entry_target", "external_sync_records", type_="unique")
    op.create_unique_constraint("uq_external_sync_entry_target_revision", "external_sync_records",
                                ["dsr_entry_id", "target", "revision"])


def downgrade() -> None:
    """Only possible while no entry has extra-hours records."""
    extra = op.get_bind().execute(sa.text("SELECT count(*) FROM external_sync_records WHERE revision > 0")).scalar()
    if extra:
        raise RuntimeError(f"{extra} extra-hours records exist; downgrading would lose track of time entries "
                           "already sent to OpenProject")
    op.drop_constraint("uq_external_sync_entry_target_revision", "external_sync_records", type_="unique")
    op.create_unique_constraint("uq_external_sync_entry_target", "external_sync_records",
                                ["dsr_entry_id", "target"])
    op.drop_column("external_sync_records", "hours")
    op.drop_column("external_sync_records", "revision")
