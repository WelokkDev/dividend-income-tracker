import re
from typing import Literal, get_args

Currency = Literal["USD", "CAD"]
CURRENCIES: tuple[Currency, ...] = get_args(Currency)
_SYMBOL = re.compile(r"[A-Z0-9.-]{1,12}")
_EXCHANGE_SUFFIXES = (".TO", ".V", ".CN", ".NE")
_PREFERRED_SERIES_V = (".PR.V", ".PF.V")


def clean_symbol(text: str) -> str | None:
    """`text` trimmed and uppercased, or `None` if it cannot be a canonical symbol."""
    symbol = text.strip().upper()
    return symbol if _SYMBOL.fullmatch(symbol) else None


def has_exchange_suffix(symbol: str) -> bool:
    """Whether `symbol` ends as a provider writes a Canadian listing. A class, unit, or preferred
    series suffix, such as `.B`, `.UN`, or `.PR.V`, is part of the ticker."""
    return symbol.endswith(_EXCHANGE_SUFFIXES) and not symbol.endswith(_PREFERRED_SERIES_V)


def clean_symbol_id(text: str) -> str | None:
    """`text` trimmed and uppercased, or `None` if it is not `SYMBOL_CURRENCY`."""
    symbol_id = text.strip().upper()
    symbol, _, currency = symbol_id.rpartition("_")
    return symbol_id if _SYMBOL.fullmatch(symbol) and currency in CURRENCIES else None


def make_symbol_id(symbol: str, currency: str) -> str:
    return f"{symbol}_{currency}"


def split_symbol_id(symbol_id: str) -> tuple[str, str]:
    symbol, _, currency = symbol_id.rpartition("_")
    if not symbol or not currency:
        raise ValueError(f"{symbol_id!r} is not SYMBOL_CURRENCY")
    return symbol, currency
