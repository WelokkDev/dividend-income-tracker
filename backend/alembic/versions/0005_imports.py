"""Import runs, the rows they bring, account links, and symbol mappings.

Downgrading deletes every imported activity with its detail.
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"

PLAIN_DATE = "~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"
SOURCE_CHECK = "activities_source_check"
EVENT_TYPES = (
    "'BUY', 'SELL', 'DIVIDEND', 'DISTRIBUTION', 'RETURN_OF_CAPITAL', 'STOCK_DIVIDEND',"
    " 'PAYMENT_IN_LIEU', 'INTEREST', 'OTHER_INCOME', 'TRANSFER_IN', 'TRANSFER_OUT'"
)
IMPORTED = "SELECT id FROM activities WHERE source = 'import'"


def _set_sources(values: str) -> None:
    op.drop_constraint(SOURCE_CHECK, "activities", type_="check")
    op.create_check_constraint(SOURCE_CHECK, "activities", f"source IN ({values})")


def upgrade() -> None:
    _set_sources("'manual', 'import'")
    op.create_table(
        "import_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("first_date", sa.String()),
        sa.Column("last_date", sa.String()),
        sa.Column("file_name", sa.String()),
        sa.Column("file_hash", sa.String()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('file', 'sync')"),
        sa.CheckConstraint("(file_name IS NULL) = (file_hash IS NULL)"),
        sa.CheckConstraint("(kind = 'file') = (file_hash IS NOT NULL)"),
        sa.CheckConstraint("file_hash ~ '^[0-9a-f]{64}$'"),
        sa.CheckConstraint(f"first_date {PLAIN_DATE}"),
        sa.CheckConstraint(f"last_date {PLAIN_DATE}"),
        sa.CheckConstraint("(first_date IS NULL) = (last_date IS NULL)"),
        sa.CheckConstraint("first_date <= last_date"),
    )
    op.create_index("ix_import_runs_account_id", "import_runs", ["account_id"])
    op.create_table(
        "source_accounts",
        sa.Column("source", sa.String(), primary_key=True),
        sa.Column("source_account", sa.String(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=False),
        sa.CheckConstraint("source_account <> ''"),
    )
    op.create_index("ix_source_accounts_account_id", "source_accounts", ["account_id"])
    amounts = ("quantity", "price", "amount", "fee", "tax", "fx_rate")
    op.create_table(
        "source_rows",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("import_runs.id"), nullable=False),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("identity", sa.String(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("source_id", sa.String()),
        sa.Column("raw_type", sa.String(), nullable=False),
        sa.Column("description", sa.String()),
        sa.Column("effective_date", sa.String()),
        sa.Column("symbol", sa.String()),
        sa.Column("currency", sa.String()),
        sa.Column("priced_in", sa.String()),
        *(sa.Column(column, sa.Numeric()) for column in amounts),
        sa.Column("event_type", sa.String()),
        sa.Column("moves_shares", sa.Boolean(), nullable=False),
        sa.Column("symbol_id", sa.String(), sa.ForeignKey("instruments.symbol_id")),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("reason", sa.String()),
        sa.Column("activity_id", sa.Integer(), sa.ForeignKey("activities.id")),
        sa.UniqueConstraint("account_id", "source", "identity", "ordinal"),
        sa.UniqueConstraint("activity_id", "source"),
        sa.CheckConstraint("ordinal >= 0"),
        sa.CheckConstraint(f"effective_date {PLAIN_DATE}"),
        *(
            sa.CheckConstraint(f"{column} > '-Infinity' AND {column} < 'Infinity'")
            for column in amounts
        ),
        sa.CheckConstraint(f"event_type IN ({EVENT_TYPES})"),
        sa.CheckConstraint("outcome IN ('committed', 'held', 'refused')"),
        sa.CheckConstraint("(outcome = 'committed') = (activity_id IS NOT NULL)"),
        sa.CheckConstraint("(outcome = 'committed') = (reason IS NULL)"),
        sa.CheckConstraint(
            "outcome <> 'held' OR (event_type IS NOT NULL"
            " AND reason IN ('symbol', 'conflict', 'correction', 'multiplicity'))"
        ),
    )
    op.create_index("ix_source_rows_run_id", "source_rows", ["run_id"])
    op.create_index("ix_source_rows_symbol_id", "source_rows", ["symbol_id"])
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
    op.drop_table("source_rows")
    op.drop_table("source_accounts")
    op.drop_table("import_runs")
    for table in ("trade_details", "income_details", "transfer_details"):
        op.execute(f"DELETE FROM {table} WHERE activity_id IN ({IMPORTED})")
    op.execute("DELETE FROM activities WHERE source = 'import'")
    _set_sources("'manual'")
