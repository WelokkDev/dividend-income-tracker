from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.accounting.income import IncomeType
from app.accounting.positions import Side, TransferType
from app.db import Base
from app.instruments.identity import CURRENCIES
from app.models.checks import finite, one_of, plain_date, together

STABLE = "id:"
"""How the identity of a row named by its source's own stable id begins."""


class RunKind(StrEnum):
    FILE = "file"
    SYNC = "sync"


class Outcome(StrEnum):
    COMMITTED = "committed"
    HELD = "held"
    """Readable, but waiting on a symbol or a decision."""
    REFUSED = "refused"


class Hold(StrEnum):
    """Why a row is held."""

    SYMBOL = "symbol"
    """No instrument is known for its symbol and currency."""
    CONFLICT = "conflict"
    """It disagrees with an entry made by hand or by another source."""
    CORRECTION = "correction"
    """It disagrees with what its own source reported before."""
    MULTIPLICITY = "multiplicity"
    """It matches recorded entries, but not the same number of them."""


class ImportRun(Base):
    """One account's rows from one source at one time, stored only when it brought a new row.
    The dates are the first and last its rows carry."""

    __tablename__ = "import_runs"
    __table_args__ = (
        CheckConstraint(one_of("kind", RunKind)),
        CheckConstraint(together("file_name", "file_hash")),
        CheckConstraint("(kind = 'file') = (file_hash IS NOT NULL)"),
        CheckConstraint("file_hash ~ '^[0-9a-f]{64}$'"),
        CheckConstraint(plain_date("first_date")),
        CheckConstraint(plain_date("last_date")),
        CheckConstraint(together("first_date", "last_date")),
        CheckConstraint("first_date <= last_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str]
    kind: Mapped[str]
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    first_date: Mapped[str | None]
    last_date: Mapped[str | None]
    file_name: Mapped[str | None]
    file_hash: Mapped[str | None]
    """SHA-256 of the file's bytes. The bytes are not kept."""
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SourceAccount(Base):
    """Which account a source's own account feeds. Several may feed one."""

    __tablename__ = "source_accounts"
    __table_args__ = (CheckConstraint("source_account <> ''"),)

    source: Mapped[str] = mapped_column(primary_key=True)
    source_account: Mapped[str] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)


class SourceRow(Base):
    """One row a source reported, kept with what became of it.

    `quantity` is shares into (+) or out of (-) the account and `amount` is cash in (+) or out
    (-), as the source states them. A committed row names its activity, and a row of another
    source may name the same one. A held or refused row says why: a held row with one of `Hold`,
    a refused row in a sentence.
    """

    __tablename__ = "source_rows"
    __table_args__ = (
        UniqueConstraint("account_id", "source", "identity", "ordinal"),
        UniqueConstraint("activity_id", "source"),
        CheckConstraint("ordinal >= 0"),
        CheckConstraint(plain_date("effective_date")),
        *(
            CheckConstraint(finite(column))
            for column in ("quantity", "price", "amount", "fee", "tax", "fx_rate")
        ),
        CheckConstraint(one_of("event_type", Side, IncomeType, TransferType)),
        CheckConstraint(one_of("outcome", Outcome)),
        CheckConstraint("(outcome = 'committed') = (activity_id IS NOT NULL)"),
        CheckConstraint("(outcome = 'committed') = (reason IS NULL)"),
        CheckConstraint(
            f"outcome <> 'held' OR (event_type IS NOT NULL AND {one_of('reason', Hold)})"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("import_runs.id"), index=True)
    """The run that first brought it."""
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    source: Mapped[str]
    identity: Mapped[str]
    """`id:` and the source's own id where that is declared stable, else `fp:` and the
    fingerprint."""
    ordinal: Mapped[int]
    """Tells apart identical rows of one batch, or successive versions of one stable id."""
    fingerprint: Mapped[str]
    source_id: Mapped[str | None]
    raw_type: Mapped[str]
    description: Mapped[str | None]
    effective_date: Mapped[str | None]
    symbol: Mapped[str | None]
    currency: Mapped[str | None]
    """The security's. For a row that names none, the currency of its cash."""
    priced_in: Mapped[str | None]
    """The currency its amounts are in, when that is not the security's."""
    quantity: Mapped[Decimal | None]
    price: Mapped[Decimal | None]
    amount: Mapped[Decimal | None]
    fee: Mapped[Decimal | None]
    tax: Mapped[Decimal | None]
    """Withheld from an income row's amount, which is then before tax."""
    fx_rate: Mapped[Decimal | None]
    """As reported. Kept, never used."""
    event_type: Mapped[str | None]
    """What the row was read as. `None` when it could not be read."""
    moves_shares: Mapped[bool]
    symbol_id: Mapped[str | None] = mapped_column(ForeignKey("instruments.symbol_id"), index=True)
    outcome: Mapped[str]
    reason: Mapped[str | None]
    activity_id: Mapped[int | None] = mapped_column(ForeignKey("activities.id"))

    @hybrid_property
    def stable(self) -> bool:
        """Whether its source's own id identifies it for good."""
        return self.identity.startswith(STABLE)


class SourceSymbol(Base):
    """The instrument the user says a source's symbol means. It never crosses currencies."""

    __tablename__ = "source_symbols"
    __table_args__ = (
        CheckConstraint(one_of("currency", CURRENCIES)),
        CheckConstraint("right(symbol_id, 4) = '_' || currency"),
    )

    source: Mapped[str] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(primary_key=True)
    symbol_id: Mapped[str] = mapped_column(ForeignKey("instruments.symbol_id"), index=True)
