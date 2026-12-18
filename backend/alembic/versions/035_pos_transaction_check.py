"""POS transaction number typed at the desk, and what Paymob said about it."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "035"
down_revision: Union[str, None] = "034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cash_collections", sa.Column("pos_transaction_id", sa.String(64), nullable=True))
    op.add_column("cash_collections", sa.Column("pos_check_status", sa.String(30), nullable=True))
    op.add_column("cash_collections", sa.Column("pos_check_note", sa.String(500), nullable=True))
    op.create_index("ix_cash_collections_pos_transaction_id", "cash_collections", ["pos_transaction_id"])


def downgrade() -> None:
    op.drop_index("ix_cash_collections_pos_transaction_id", table_name="cash_collections")
    op.drop_column("cash_collections", "pos_check_note")
    op.drop_column("cash_collections", "pos_check_status")
    op.drop_column("cash_collections", "pos_transaction_id")
