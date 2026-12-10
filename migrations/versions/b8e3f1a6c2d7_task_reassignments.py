"""task_reassignments: who gave which task to whom from Chat

Revision ID: b8e3f1a6c2d7
Revises: a7d2c91e5b34
Create Date: 2026-12-10 16:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b8e3f1a6c2d7'
down_revision: Union[str, Sequence[str], None] = 'a7d2c91e5b34'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema. A new table only; nothing existing is changed."""
    op.create_table(
        "task_reassignments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("work_package_id", sa.Integer(), nullable=False),
        sa.Column("from_employee_id", sa.Integer(), nullable=False),
        sa.Column("from_openproject_user_id", sa.Integer(), nullable=False),
        sa.Column("to_openproject_user_id", sa.Integer(), nullable=False),
        sa.Column("to_name", sa.String(length=200), nullable=False),
        sa.Column("reassigned_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["from_employee_id"], ["employees.id"], name=op.f("fk_task_reassignments_from_employee_id_employees"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_reassignments")),
    )
    op.create_index(op.f("ix_task_reassignments_work_package_id"), "task_reassignments", ["work_package_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema. Drops the reassignment record."""
    op.drop_index(op.f("ix_task_reassignments_work_package_id"), table_name="task_reassignments")
    op.drop_table("task_reassignments")
