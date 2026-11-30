"""Admission details per course on a Bitrix lead."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "031"
down_revision: Union[str, None] = "030"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "lead_admissions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("lead_id", sa.Integer(), nullable=False),
        sa.Column("product_key", sa.String(300), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=True),
        sa.Column("product_name", sa.String(500), nullable=False, server_default=""),
        sa.Column("values", sa.JSON(), nullable=True),
        sa.Column("complete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("removed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_by_id", sa.Integer(), nullable=True),
        sa.Column("updated_by_name", sa.String(255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.UniqueConstraint("lead_id", "product_key", name="uq_lead_admission"),
    )
    op.create_index("ix_lead_admissions_lead_id", "lead_admissions", ["lead_id"])
    op.create_table(
        "lead_admission_states",
        sa.Column("lead_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("products_sig", sa.String(4000), nullable=False, server_default=""),
        sa.Column("last_prompt_sig", sa.String(4000), nullable=False, server_default=""),
        sa.Column("last_prompt_user_id", sa.Integer(), nullable=True),
        sa.Column("last_prompt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status_text", sa.String(255), nullable=False, server_default=""),
        sa.Column("hold_status", sa.String(20), nullable=False, server_default=""),
        sa.Column("held_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("lead_admission_states")
    op.drop_index("ix_lead_admissions_lead_id", table_name="lead_admissions")
    op.drop_table("lead_admissions")
