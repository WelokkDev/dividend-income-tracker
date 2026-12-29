import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, replace
from decimal import Decimal

from app.accounting.income import NEUTRAL_TYPES, IncomeFacts, IncomeType, check_income
from app.accounting.positions import Side, TransferType
from app.activity.writer import Detail
from app.adapters.brokers.base import Row
from app.instruments.identity import CURRENCIES
from app.models import IncomeDetail, SourceRow, TradeDetail, TransferDetail
from app.models.activity import FxSource
from app.models.imports import STABLE, Outcome

_MOVES_SHARES = frozenset({*Side, *TransferType, IncomeType.STOCK_DIVIDEND})
_INWARD = frozenset({Side.BUY, TransferType.TRANSFER_IN, IncomeType.STOCK_DIVIDEND})

Payment = tuple[str | None, str | None]
"""The currency and date of what a row pays."""


def fingerprint(row: Row) -> str:
    """The same for two rows a source would report alike. Numbers compare by value, so 10 and
    10.00 agree, and the description is never part of it."""

    def plain(value: Decimal | None) -> str | None:
        return None if value is None else format((value + 0).normalize(), "f")

    stated = [row.account, row.raw_type, row.date, row.symbol, row.currency, row.priced_in]
    numbers = (row.quantity, row.price, row.amount, row.fee, row.tax)
    amounts = [plain(value) for value in numbers]
    return hashlib.sha256(json.dumps([*stated, *amounts]).encode()).hexdigest()


def to_store(row: Row, source: str, account_id: int) -> SourceRow:
    """`row` as it is kept. Its ordinal and run are not known yet, and it has an outcome only
    if the adapter refused it."""
    digest = fingerprint(row)
    named = row.stable_id and row.source_id is not None
    refused = row.event_type is None
    return SourceRow(
        account_id=account_id,
        source=source,
        identity=f"{STABLE}{row.source_id}" if named else f"fp:{digest}",
        fingerprint=digest,
        source_id=row.source_id,
        raw_type=row.raw_type,
        description=row.description,
        effective_date=row.date,
        symbol=row.symbol,
        currency=row.currency,
        priced_in=row.priced_in,
        quantity=row.quantity,
        price=row.price,
        amount=row.amount,
        fee=row.fee,
        tax=row.tax,
        fx_rate=row.fx_rate,
        event_type=row.event_type,
        moves_shares=row.moves_shares if refused else row.event_type in _MOVES_SHARES,
        outcome=Outcome.REFUSED if refused else None,
        reason=(row.refusal or "This row could not be read.") if refused else None,
    )


def unrecordable(row: SourceRow, today: str) -> str | None:
    """Why a row the adapter could read cannot be recorded, or `None`."""
    kind, quantity, amount = row.event_type, row.quantity, row.amount
    if row.effective_date is None:
        return "It has no date."
    if row.effective_date > today:
        return "It is dated after today."
    if row.symbol is None and kind not in NEUTRAL_TYPES:
        return "It names no security."
    if row.currency not in CURRENCIES or paid_in(row) not in CURRENCIES:
        return "Only USD and CAD are tracked."
    if paid_in(row) != row.currency and kind not in IncomeType:
        return "Its amounts are in another currency than its security's."
    if kind in _MOVES_SHARES:
        if not quantity:
            return "It needs a quantity."
        if (quantity > 0) != (kind in _INWARD):
            return "Its quantity runs against its type, as a cancellation's does."
    if kind in Side:
        if any(value is not None and value < 0 for value in (row.price, row.fee)):
            return "Its price or fee is negative."
        if row.price is None and amount is None:
            return "It has neither a price nor a total."
        if kind == Side.BUY and amount is not None and amount > 0:
            return "Its cash runs against its type, as a cancellation's does."
    elif kind in IncomeType:
        if kind != IncomeType.STOCK_DIVIDEND and (amount is None or amount <= 0):
            return "It pays nothing or takes cash back, as a reversal does."
        try:
            check_income(IncomeType(kind), row.symbol is not None, _income(row))
        except ValueError as exc:
            return str(exc)
    return None


def facts(row: SourceRow, rate: Decimal | None) -> tuple[Detail, dict[str, object]]:
    """The detail a recordable row writes. `rate` is the market's for its currency and date;
    the row's own `fx_rate` is never used."""
    fx = {"fx_rate_to_cad": rate, "fx_rate_source": None if rate is None else FxSource.MARKET}
    quantity = None if row.quantity is None else abs(row.quantity)
    if row.event_type in Side:
        buying = row.event_type == Side.BUY
        return TradeDetail, {
            "quantity": quantity,
            "unit_price": row.price,
            "commission": row.fee,
            "total_cost": None if row.amount is None or not buying else -row.amount,
            "net_proceeds": None if buying else row.amount,
            **fx,
        }
    if row.event_type in TransferType:
        unstated = dict.fromkeys(
            column.name
            for column in TransferDetail.__table__.c
            if column.name not in ("activity_id", "event_type")
        )
        return TransferDetail, {**unstated, "quantity": quantity}
    income = asdict(_income(row))
    if income["currency"] is None:
        fx = dict.fromkeys(fx)
    return IncomeDetail, {**income, **fx}


def paid_in(row: Row | SourceRow) -> str | None:
    return row.priced_in or row.currency


def payments(rows: Iterable[Row]) -> list[Payment]:
    """Those of the rows the adapter could read."""
    return [(paid_in(row), row.date) for row in rows if row.event_type is not None]


def _income(row: SourceRow) -> IncomeFacts:
    """A cash payment's amount is the gross when its tax is stated. Otherwise it is what
    arrived, so it is the net: tax may have been taken off with nothing to say so."""
    kind = IncomeType(row.event_type)
    if kind == IncomeType.STOCK_DIVIDEND:
        return IncomeFacts(quantity=row.quantity)
    paid = IncomeFacts(
        currency=paid_in(row),
        withholding_tax_amount=row.tax,
        withholding_tax_currency=None if row.tax is None else paid_in(row),
    )
    if kind == IncomeType.RETURN_OF_CAPITAL or kind in NEUTRAL_TYPES:
        return replace(paid, amount=row.amount)
    if row.tax is None:
        return replace(paid, net_amount=row.amount)
    return replace(paid, gross_amount=row.amount)
