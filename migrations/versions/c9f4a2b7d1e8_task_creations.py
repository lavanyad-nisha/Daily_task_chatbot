"""task_creations: who added which task from Chat

Revision ID: c9f4a2b7d1e8
Revises: b8e3f1a6c2d7
Create Date: 2026-12-15 15:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c9f4a2b7d1e8'
down_revision: Union[str, Sequence[str], None] = 'b8e3f1a6c2d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema. A new table only; nothing existing is changed."""
    op.create_table(
        "task_creations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("employee_id", sa.Integer(), nullable=False),
        sa.Column("work_package_id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("project_name", sa.String(length=200), nullable=False),
        sa.Column("task_type", sa.String(length=60), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.id"], name=op.f("fk_task_creations_employee_id_employees"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_creations")),
    )
    op.create_index(op.f("ix_task_creations_employee_id"), "task_creations", ["employee_id"], unique=False)
    op.create_index(op.f("ix_task_creations_work_package_id"), "task_creations", ["work_package_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema. Drops the task-creation record."""
    op.drop_index(op.f("ix_task_creations_work_package_id"), table_name="task_creations")
    op.drop_index(op.f("ix_task_creations_employee_id"), table_name="task_creations")
    op.drop_table("task_creations")
