"""Cross-sell split: one row per new lead made from a paid multi-course lead."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "033"
down_revision: Union[str, None] = "032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "lead_splits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("customer_workflows.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("parent_lead_id", sa.Integer(), nullable=False),
        sa.Column("split_key", sa.String(80), nullable=False, unique=True),
        sa.Column("course_key", sa.String(300), nullable=False),
        sa.Column("course_name", sa.String(500), nullable=False),
        sa.Column("rows", sa.JSON(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("child_lead_id", sa.Integer(), nullable=True),
        sa.Column("comments_copied", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("triggered", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )
    op.create_index("ix_lead_splits_workflow_id", "lead_splits", ["workflow_id"])
    op.create_index("ix_lead_splits_parent_lead_id", "lead_splits", ["parent_lead_id"])
    op.create_index("ix_lead_splits_child_lead_id", "lead_splits", ["child_lead_id"])


def downgrade() -> None:
    op.drop_index("ix_lead_splits_child_lead_id", table_name="lead_splits")
    op.drop_index("ix_lead_splits_parent_lead_id", table_name="lead_splits")
    op.drop_index("ix_lead_splits_workflow_id", table_name="lead_splits")
    op.drop_table("lead_splits")
