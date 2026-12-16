"""dsr_entries: percent_complete, the Completed % an employee typed for a task

Revision ID: e3c7a1b5d9f2
Revises: d2b6e4a9c7f1
Create Date: 2026-12-16 10:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e3c7a1b5d9f2'
down_revision: Union[str, Sequence[str], None] = 'd2b6e4a9c7f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("dsr_entries", sa.Column("percent_complete", sa.SmallInteger(), nullable=True))
    op.create_check_constraint("percent_complete_range", "dsr_entries",
                               "percent_complete IS NULL OR (percent_complete >= 0 AND percent_complete <= 100)")


def downgrade() -> None:
    op.drop_constraint("percent_complete_range", "dsr_entries", type_="check")
    op.drop_column("dsr_entries", "percent_complete")
