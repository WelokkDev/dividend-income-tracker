"""The Wealthsimple "Activities" export."""

from collections.abc import Iterable
from dataclasses import replace
from decimal import Decimal

from app.accounting.income import IncomeType
from app.accounting.positions import Side, TransferType
from app.adapters.brokers.base import Cells, FileAdapter, Row, Unreadable, read_csv

_COLUMNS = {
    "date": ["effective_date", "transaction_date", "Transaction Date", "TransactionDate", "Date"],
    "type": ["activity_type", "Activity Type", "ActivityType"],
    "sub_type": ["activity_sub_type", "Activity Sub Type", "ActivitySubType"],
    "symbol": ["symbol", "Ticker"],
    "currency": ["currency", "Ccy"],
    "quantity": ["quantity", "Qty"],
    "price": ["unit_price", "Unit Price", "UnitPrice", "Price"],
    "commission": ["commission", "Comm", "Fee"],
    "net_cash": ["net_cash_amount", "Net Cash Amount", "NetCashAmount"],
    "account": ["account_id", "Account ID", "AccountID"],
    "direction": ["direction"],
}
_OPTIONAL = {"account", "direction"}
_DATES = ("%Y-%m-%d",)
_SIDES = {"BUY": Side.BUY, "SELL": Side.SELL}
_TRANSFERS = {"TRANSFERIN": TransferType.TRANSFER_IN, "TRANSFEROUT": TransferType.TRANSFER_OUT}
_INCOME = {"dividend": IncomeType.DIVIDEND, "interest": IncomeType.INTEREST}
_TAX = "tax nrt"
_TOLERANCE = Decimal("0.01")
"""How far a trade's cash may be from its quantity x price: a cent, or this share of it. Rounding
is well inside; a contract for 100 shares or a price in another currency is not."""


class WealthsimpleCsv(FileAdapter):
    key = "wealthsimple_csv"
    name = "Wealthsimple"

    def parse(self, text: str) -> list[Row]:
        columns, rows = read_csv(text, _COLUMNS, optional=_OPTIONAL)
        required = columns.keys() - _OPTIONAL
        return _join_tax(
            _row(cells)
            for cells in rows
            # The export ends with an "As of ..." line, and may hold blank ones.
            if not cells.text("date").lower().startswith("as of")
            and any(cells.text(field) for field in required)
        )


def _join_tax(rows: Iterable[Row]) -> list[Row]:
    """A tax row names no security, but the export lists it right above the dividend it was
    withheld from, so the two become one. A tax row with no such dividend below it, or beside
    another tax row, stays as it is. Any other dividend it may be from is then refused, since its
    amount may be before tax."""
    joined: list[Row] = []
    taxes: list[Row] = []
    for row in rows:
        if row.raw_type.lower() == _TAX:
            taxes.append(row)
            joined.append(row)
            continue
        withheld = _withheld(taxes[0], row) if len(taxes) == 1 else None
        if withheld is None:
            joined.append(row)
        else:
            joined[-1] = replace(row, tax=withheld)
        taxes = []
    unplaced = {_payday(row) for row in joined if row.raw_type.lower() == _TAX}
    why = "Tax was withheld that day, and it is not clear from which dividend."
    return [
        replace(row, event_type=None, refusal=why)
        if row.event_type == IncomeType.DIVIDEND and row.tax is None and _payday(row) in unplaced
        else row
        for row in joined
    ]


def _payday(row: Row) -> tuple[str, str | None, str | None]:
    return row.account, row.date, row.currency


def _withheld(tax: Row, paid: Row) -> Decimal | None:
    """What `tax` took off `paid`, or `None` when it cannot be that dividend's."""
    if _payday(tax) != _payday(paid) or paid.event_type != IncomeType.DIVIDEND:
        return None
    if tax.amount is None or paid.amount is None or not 0 < -tax.amount < paid.amount:
        return None
    return -tax.amount


def _row(cells: Cells) -> Row:
    kind, sub_type = cells.text("type"), cells.text("sub_type")
    symbol = cells.text("symbol").upper() or None
    stated = Row(
        # A blank sub type is written as a dash.
        raw_type=f"{kind} {sub_type}".strip(" -"),
        date=cells.date("date", _DATES),
        account=cells.text("account"),
        symbol=symbol,
        currency=cells.text("currency").upper() or None,
    )
    try:
        if not cells.complete:
            raise Unreadable("It has more or fewer cells than the header.")
        return _read(stated, cells, kind.lower(), sub_type.upper())
    except Unreadable as exc:
        fee, quantity = cells.readable("commission"), cells.readable("quantity")
        repeats_cash = cells.text("quantity") in ("", cells.text("net_cash"))
        moved = kind.lower() in ("trade", "securitytransfer") or not (repeats_cash or quantity == 0)
        return replace(
            stated,
            quantity=quantity,
            price=cells.readable("price"),
            amount=cells.readable("net_cash"),
            fee=None if fee is None else abs(fee),
            refusal=str(exc),
            moves_shares=symbol is not None and moved,
        )


def _read(stated: Row, cells: Cells, kind: str, sub_type: str) -> Row:
    net_cash = cells.number("net_cash", "net cash amount")
    quantity = cells.number("quantity", "quantity")
    stated = replace(stated, quantity=quantity, amount=net_cash)
    if kind == "trade":
        return _trade(stated, cells, sub_type)
    if kind == "securitytransfer":
        if stated.symbol is None:
            raise Unreadable("This transfer names no security.")
        if quantity is None:
            raise Unreadable("The quantity is missing.")
        direction = _TRANSFERS.get(sub_type)
        if direction is None:
            raise Unreadable("This transfer is neither in nor out.")
        return replace(stated, event_type=direction)
    if quantity == net_cash:
        # The export repeats a cash row's amount as its quantity.
        stated = replace(stated, quantity=None)
    moves_shares = stated.symbol is not None and bool(stated.quantity)
    if kind in _INCOME and sub_type in ("", "-"):
        if kind == "dividend" and stated.symbol is None:
            return replace(stated, refusal="This dividend names no security.")
        if net_cash is None or net_cash <= 0:
            why = "It pays nothing or takes cash back, as a reversal does."
            return replace(stated, refusal=why, moves_shares=moves_shares)
        if moves_shares:
            why = "Its quantity is not its cash, so it may be shares."
            return replace(stated, refusal=why, moves_shares=True)
        return replace(stated, event_type=_INCOME[kind])
    why = "This kind of row is not imported."
    if stated.raw_type.lower() == _TAX:
        why = "It is not right above the dividend it was withheld from."
    return replace(stated, refusal=why, moves_shares=moves_shares)


def _trade(stated: Row, cells: Cells, sub_type: str) -> Row:
    quantity, net_cash = stated.quantity, stated.amount
    price = cells.number("price", "unit price")
    # A blank commission is none charged.
    commission = abs(cells.number("commission", "commission") or Decimal(0))
    stated = replace(stated, price=price, fee=commission)
    side = _SIDES.get(sub_type)
    if side is None:
        raise Unreadable("This trade is neither a BUY nor a SELL.")
    if cells.text("direction").upper() not in ("", "LONG"):
        raise Unreadable("This trade is not of shares held long.")
    if quantity is None or not price:
        raise Unreadable("A trade needs a quantity and a unit price.")
    # Shares out on a BUY are a cancellation, and so are shares in with cash out on a SELL. The
    # quantity then keeps its sign and is refused. Any other SELL may leave its sign out.
    cancelled = quantity > 0 and net_cash is not None and net_cash < 0
    if side == Side.SELL and not cancelled:
        quantity = -abs(quantity)
    gross = quantity * price
    total = -gross - commission
    if net_cash is None:
        net_cash = total
    elif abs(net_cash - total) > max(1, abs(gross)) * _TOLERANCE:
        raise Unreadable("Its cash does not match its quantity and unit price.")
    return replace(stated, event_type=side, quantity=quantity, amount=net_cash)
