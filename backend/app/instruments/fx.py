from collections.abc import Collection
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.accounting.dates import plain_date
from app.accounting.decimals import positive
from app.adapters.market.base import Capability, MarketProvider
from app.db import upsert
from app.errors import ProviderFailed
from app.instruments.history import HISTORY_START
from app.instruments.registry import provider_answers
from app.models import FxRate

USD_CAD = "USD_CAD"
_LOOKBACK_DAYS = 7


def store_fx(session: Session, provider: MarketProvider, today: str) -> int:
    """Store USD/CAD closes up to `today` and return how many were written.

    The latest close this provider stored is fetched again because it may have been stored
    mid-session, so the stored closes never have a gap. A fetch that returns closes replaces those
    from any other provider, so they never mix sources.
    """
    if Capability.FX in provider.lacks:
        return 0
    start = _latest(session, provider.key) or HISTORY_START
    rows = {
        rate.date: {"pair": USD_CAD, "date": rate.date, "close": close, "provider": provider.key}
        for rate in provider.fx_rates("USD", "CAD", start, today)
        if (close := positive(rate.close)) is not None
        and start <= plain_date(rate.date, "date") <= today
    }
    if not rows:
        return 0
    session.execute(delete(FxRate).where(FxRate.pair == USD_CAD, FxRate.provider != provider.key))
    upsert(session, FxRate, list(rows.values()), keys=["pair", "date"])
    return len(rows)


def rate_on(
    session: Session, provider: MarketProvider, currency: str, day: str, today: str
) -> Decimal | None:
    """How many CAD one unit of `currency` bought on `day`, as `rates_on` finds it. Unknown when
    the provider cannot answer."""
    try:
        return rates_on(session, provider, currency, [day], today)[day]
    except ProviderFailed:
        return None


def rates_on(
    session: Session, provider: MarketProvider, currency: str, days: Collection[str], today: str
) -> dict[str, Decimal | None]:
    """How many CAD one unit of `currency` bought on each of `days`. CAD is 1. USD takes the
    close on the day, or the latest one in the week before.

    Unless this provider's stored closes already run past the latest of `days`, they are brought
    up to date first, once, so a day without a close is one without trading. Raises
    `ProviderFailed` when that update fails. A day they do not run past is unknown when it finds
    nothing, or when nothing is that recent: an older close would be recorded on the activity
    for good.
    """
    if currency == "CAD":
        return dict.fromkeys(days, Decimal(1))
    if not days:
        return {}
    latest = _latest(session, provider.key)
    updated = False
    if latest is None or latest <= max(days):
        with provider_answers(provider), session.begin_nested():
            updated = store_fx(session, provider, today) > 0
    rates: dict[str, Decimal | None] = {}
    for day in days:
        if not updated and (latest is None or latest <= day):
            rates[day] = None
            continue
        week_before = (date.fromisoformat(day) - timedelta(days=_LOOKBACK_DAYS)).isoformat()
        rates[day] = _close_between(session, week_before, day)
    return rates


def latest_rate(session: Session) -> Decimal | None:
    return _close_between(session, None, None)


def _latest(session: Session, provider_key: str) -> str | None:
    return session.scalar(
        select(func.max(FxRate.date)).where(FxRate.pair == USD_CAD, FxRate.provider == provider_key)
    )


def _close_between(session: Session, first: str | None, last: str | None) -> Decimal | None:
    """The latest close from `first` to `last` inclusive, `None` meaning unbounded."""
    query = select(FxRate.close).where(FxRate.pair == USD_CAD)
    if first is not None:
        query = query.where(FxRate.date >= first)
    if last is not None:
        query = query.where(FxRate.date <= last)
    return session.scalar(query.order_by(FxRate.date.desc()).limit(1))
