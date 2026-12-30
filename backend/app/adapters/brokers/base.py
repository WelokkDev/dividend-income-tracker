"""What a broker adapter returns. Broker-specific code lives only in this package; everything
else reads an adapter's `key` and `name`."""

import csv
import io
from abc import ABC, abstractmethod
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from app.accounting.decimals import PLAIN_NUMBER
from app.accounting.income import IncomeType
from app.accounting.positions import Side, TransferType

EventType = Side | IncomeType | TransferType


@dataclass(frozen=True, kw_only=True)
class Row:
    """One row as a source states it, and what the adapter made of it.

    `quantity` is shares into (+) or out of (-) the account and `amount` is cash in (+) or out
    (-). `price` is per share and `fee` is a magnitude. A value the source does not state is
    `None`, never 0.

    A row the adapter can read has an `event_type`: a trade's side, an income type, or a
    transfer's direction. One it cannot has none, and says why in `refusal`.
    """

    raw_type: str
    """The source's own name for the kind of row."""
    date: str | None
    """`YYYY-MM-DD`. `None` only when it cannot be read."""
    account: str = ""
    """The source's own account identifier. Empty when it names none. It is part of what tells
    two rows apart, so it must not change from one run to the next."""
    symbol: str | None = None
    """Trimmed and uppercased, with no exchange suffix."""
    currency: str | None = None
    """The security's. For a row that names none, the currency of its cash."""
    priced_in: str | None = None
    """The currency its price, amount, and fee are in, when that is not the security's."""
    quantity: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    """A BUY's total cost or a SELL's net proceeds, fees included; the cash an income row
    paid. As the source reports it where it does."""
    fee: Decimal | None = None
    tax: Decimal | None = None
    """What was withheld from an income row, as a magnitude. Its amount is then before tax."""
    fx_rate: Decimal | None = None
    """As reported. Its direction is not established, so it is kept and never used."""
    source_id: str | None = None
    stable_id: bool = False
    """Whether `source_id` identifies this row for good. Otherwise it is only kept."""
    description: str | None = None
    event_type: EventType | None = None
    refusal: str | None = None
    """Why the row cannot be read. It names a column and a rule, never a cell."""
    moves_shares: bool = False
    """For a row that cannot be read: whether it changed a share count."""


class BrokerAdapter(ABC):
    key: ClassVar[str]
    """Stored with every row and mapping, so those of another source never mix in."""
    name: ClassVar[str]
    """Shown in the UI."""


class FileAdapter(BrokerAdapter):
    @abstractmethod
    def parse(self, text: str) -> list[Row]:
        """Every data row of an export, in the order they should be applied. Raises
        `MissingColumns` when the header lacks a column it needs, and `Unreadable` when a date
        cannot be read: the rest of the file's dates cannot be trusted either."""


class MissingColumns(ValueError):
    def __init__(self, columns: Sequence[str]) -> None:
        super().__init__(f"This file is missing the columns: {', '.join(columns)}.")
        self.columns = list(columns)


class Unreadable(ValueError):
    """A cell that cannot be read. The message names the column and the rule."""


class Cells:
    def __init__(self, row: Mapping[str | None, object], columns: Mapping[str, str]) -> None:
        self._row = row
        self._columns = columns

    @property
    def complete(self) -> bool:
        """Whether the row has as many cells as the header."""
        return None not in self._row and None not in self._row.values()

    def text(self, field: str) -> str:
        """Trimmed. Empty for a blank cell, a short row, or a column the file lacks."""
        cell = self._row.get(self._columns.get(field))
        return cell.strip() if isinstance(cell, str) else ""

    def number(self, field: str, label: str) -> Decimal | None:
        """`None` for a blank cell. Anything but plain digits is refused, so an exponent, NaN,
        or infinity never becomes an amount."""
        text = self.text(field)
        if not text:
            return None
        if not PLAIN_NUMBER.fullmatch(text):
            raise Unreadable(f"The {label} is not a plain number.")
        return Decimal(text)

    def readable(self, field: str) -> Decimal | None:
        """The number in a cell, or `None` when it is blank or cannot be read. For a row that is
        refused either way, which still keeps what it states."""
        try:
            return self.number(field, field)
        except Unreadable:
            return None

    def date(self, field: str, formats: Sequence[str]) -> str:
        text = self.text(field)
        for layout in formats:
            try:
                return datetime.strptime(text, layout).date().isoformat()
            except ValueError:
                continue
        raise Unreadable(
            "A date is not in the format this export uses. Upload the file as it was exported, "
            "not a copy saved by a spreadsheet."
        )


def read_csv(
    text: str, candidates: Mapping[str, Sequence[str]], optional: Collection[str] = ()
) -> tuple[dict[str, str], Iterator[Cells]]:
    """The header found for each field, and the rows.

    A field takes the first of its candidate headers the file has, compared without case. A
    required field with none raises `MissingColumns`, naming its first candidate. A quote that is
    never closed raises `csv.Error` instead of taking the rows after it into its cell.
    """
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    headers = {header.strip().lower(): header for header in reader.fieldnames or []}
    columns = {
        field: headers[name.lower()]
        for field, names in candidates.items()
        for name in names[::-1]
        if name.lower() in headers
    }
    missing = [
        names[0]
        for field, names in candidates.items()
        if field not in columns and field not in optional
    ]
    if missing:
        raise MissingColumns(missing)
    return columns, (Cells(row, columns) for row in reader)
