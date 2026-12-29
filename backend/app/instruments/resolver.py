from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.adapters.market.base import MarketProvider
from app.db import upsert
from app.instruments.identity import CURRENCIES, clean_symbol, make_symbol_id
from app.instruments.registry import ListingTaken, ensure_instrument, find_listing
from app.models import Instrument, SourceSymbol


def resolve(
    session: Session, provider: MarketProvider | None, source: str, symbol: str, currency: str
) -> str | None:
    """The instrument a source's symbol means in `currency`, or `None`. The only way a source's
    symbol becomes an instrument.

    The mapping the user saved for that source comes first. Otherwise it is the instrument with
    the same ticker and currency, tracked from the provider's listing when it is new. It is
    never one in another currency. An untracked ticker is looked up, so only a POST or a job
    may pass a provider, and one that cannot answer raises. Without a provider, an untracked
    ticker does not resolve.
    """
    mapped = session.get(SourceSymbol, (source, symbol, currency))
    if mapped is not None:
        return mapped.symbol_id
    ticker = clean_symbol(symbol)
    if ticker is None or currency not in CURRENCIES:
        return None
    symbol_id = make_symbol_id(ticker, currency)
    if session.get(Instrument, symbol_id) is not None:
        return symbol_id
    listing = None if provider is None else find_listing(provider, ticker, currency)
    if provider is None or listing is None:
        return None
    try:
        return ensure_instrument(session, provider, listing, need_splits=True)
    except ListingTaken:
        return None


def known_instrument(
    session: Session, source: str, symbol: str | None, currency: str | None
) -> str | None:
    """What `resolve` finds without a provider, so a GET may ask."""
    if symbol is None or currency is None:
        return None
    return resolve(session, None, source, symbol, currency)


def save_mapping(session: Session, source: str, symbol: str, currency: str, symbol_id: str) -> None:
    """Only the user's own action calls this."""
    row = {"source": source, "symbol": symbol, "currency": currency, "symbol_id": symbol_id}
    upsert(session, SourceSymbol, [row], keys=["source", "symbol", "currency"])


def delete_mapping(session: Session, source: str, symbol: str, currency: str) -> bool:
    """Whether there was one."""
    found = session.execute(
        delete(SourceSymbol)
        .where(
            SourceSymbol.source == source,
            SourceSymbol.symbol == symbol,
            SourceSymbol.currency == currency,
        )
        .returning(SourceSymbol.symbol_id)
    ).first()
    return found is not None


def mappings(session: Session) -> list[SourceSymbol]:
    return list(
        session.scalars(
            select(SourceSymbol).order_by(
                SourceSymbol.source, SourceSymbol.symbol, SourceSymbol.currency
            )
        )
    )
