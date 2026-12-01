"""Bitrix cards the app made per paid lead (Sales and Ops per course, money cards once)."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "032"
down_revision: Union[str, None] = "031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_cards",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Integer(),
            sa.ForeignKey("customer_workflows.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("card_key", sa.String(80), nullable=False, unique=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("course_key", sa.String(300), nullable=True),
        sa.Column("course_name", sa.String(500), nullable=True),
        sa.Column("category_id", sa.String(10), nullable=False),
        sa.Column("bitrix_deal_id", sa.Integer(), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )
    op.create_index("ix_workflow_cards_workflow_id", "workflow_cards", ["workflow_id"])
    op.create_index("ix_workflow_cards_lead_id", "workflow_cards", ["lead_id"])
    op.create_index("ix_workflow_cards_bitrix_deal_id", "workflow_cards", ["bitrix_deal_id"])


def downgrade() -> None:
    op.drop_index("ix_workflow_cards_bitrix_deal_id", table_name="workflow_cards")
    op.drop_index("ix_workflow_cards_lead_id", table_name="workflow_cards")
    op.drop_index("ix_workflow_cards_workflow_id", table_name="workflow_cards")
    op.drop_table("workflow_cards")
