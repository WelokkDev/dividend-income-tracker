"""Symbol mappings."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.create_table(
        "source_symbols",
        sa.Column("source", sa.String(), primary_key=True),
        sa.Column("symbol", sa.String(), primary_key=True),
        sa.Column("currency", sa.String(), primary_key=True),
        sa.Column("symbol_id", sa.String(), sa.ForeignKey("instruments.symbol_id"), nullable=False),
        sa.CheckConstraint("currency IN ('USD', 'CAD')"),
        sa.CheckConstraint("right(symbol_id, 4) = '_' || currency"),
    )
    op.create_index("ix_source_symbols_symbol_id", "source_symbols", ["symbol_id"])


def downgrade() -> None:
    op.drop_table("source_symbols")
