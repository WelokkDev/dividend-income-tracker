from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

from sqlalchemy import ColumnElement, func, select, tuple_
from sqlalchemy.orm import Session

from app.accounting.corporate_actions import Disposition
from app.accounting.positions import (
    Cause,
    Event,
    Kind,
    Position,
    Split,
    Unknown,
    evaluate,
    realized_in_cad,
)
from app.instruments.identity import split_symbol_id
from app.instruments.resolver import known_instrument
from app.models import (
    Activity,
    CorporateAction,
    CorporateActionObservation,
    IncomeDetail,
    SourceRow,
    TradeDetail,
    TransferDetail,
)
from app.models.activity import Lifecycle
from app.models.imports import Outcome

Pair = tuple[int, str]
"""`(account_id, symbol_id)`."""

_UNDATED = "0001-01-01"
_FIRST_ROW = (
    select(func.min(SourceRow.id)).where(SourceRow.activity_id == Activity.id).scalar_subquery()
)
"""The imported row an activity is, if any. Rows are stored in the order their file lists them."""


def pair_of(activity: Activity) -> Pair:
    if activity.symbol_id is None:
        raise ValueError(f"Activity {activity.id} names no instrument.")
    return activity.account_id, activity.symbol_id


@dataclass(frozen=True)
class PairPosition:
    position: Position
    realized_cad: Decimal | None
    """Lifetime realized P&L, each result converted at the rate recorded on its activity."""
    unknown: Unknown | None
    """Why the quantity or the basis is unknown or, once closed, `realized_cad`."""


def positions(
    session: Session,
    today: str,
    account_ids: Collection[int] | None = None,
    pairs: Collection[Pair] | None = None,
) -> dict[Pair, PairPosition]:
    """Every position with an active trade, transfer, stock dividend, or return of capital, as
    of `today`.

    An amount counts toward the basis only in the instrument's currency; in another one it is
    unknown, never converted. Splits come from the recorded facts. A provider report that
    conflicts with a fact while shares are held makes the quantity unknown until it is settled;
    so does an activity whose detail cannot be read, and so does an imported row that moves
    shares and is held or refused, which makes a position of its own if nothing else does.
    """
    where: list[ColumnElement[bool]] = [
        Activity.lifecycle_status == Lifecycle.ACTIVE,
        Activity.event_type.in_(list(Kind)),
    ]
    if account_ids is not None:
        where.append(Activity.account_id.in_(account_ids))
    if pairs is not None:
        where.append(tuple_(Activity.account_id, Activity.symbol_id).in_(list(pairs)))
    waiting = _waiting(session, account_ids, pairs)
    rows = session.execute(
        select(Activity, TradeDetail, IncomeDetail, TransferDetail, _FIRST_ROW)
        .outerjoin(TradeDetail, TradeDetail.activity_id == Activity.id)
        .outerjoin(IncomeDetail, IncomeDetail.activity_id == Activity.id)
        .outerjoin(TransferDetail, TransferDetail.activity_id == Activity.id)
        .where(*where)
    ).all()
    events: dict[Pair, list[Event]] = defaultdict(list)
    missing: dict[Pair, list[str]] = defaultdict(list)
    rates: dict[str, Decimal | None] = {}
    listed: dict[str, int] = {}
    for activity, trade, income, transfer, first_row in rows:
        pair = pair_of(activity)
        event = _event(activity, split_symbol_id(pair[1])[1], trade, income, transfer)
        if event is None:
            missing[pair].append(activity.effective_date)
            continue
        events[pair].append(event)
        if first_row is not None:
            listed[event.event_id] = first_row
        rated = trade or income
        rates[event.event_id] = None if rated is None else rated.fx_rate_to_cad
    held = events.keys() | missing.keys() | waiting.keys()
    symbols = {symbol_id for _, symbol_id in held}
    splits = _splits(session, symbols)
    found: dict[Pair, PairPosition] = {}
    for pair in held:
        ordered = _in_file_order(events[pair], listed)
        position = evaluate(ordered, splits[pair[1]], today, missing[pair], waiting.get(pair, ()))
        found[pair] = PairPosition(
            position,
            realized_in_cad(position, rates),
            _why_unknown(position, events[pair], rates),
        )
    return found


def _in_file_order(events: Collection[Event], listed: Mapping[str, int]) -> list[Event]:
    """A day's imported events follow their file's order, in the places they hold among all of
    that day's: one may have been typed before the file came, or recorded after the rest of it."""
    days: dict[str, list[Event]] = defaultdict(list)
    for event in events:
        if event.event_id in listed:
            days[event.date].append(event)
    places: dict[str, int] = {}
    for day in days.values():
        in_order = sorted(day, key=lambda event: listed[event.event_id])
        held = sorted(event.order for event in day)
        places |= {event.event_id: place for event, place in zip(in_order, held, strict=True)}
    return [replace(event, order=places.get(event.event_id, event.order)) for event in events]


def _waiting(
    session: Session, account_ids: Collection[int] | None, pairs: Collection[Pair] | None
) -> dict[Pair, list[str]]:
    """The dates imported rows that move shares are held or refused from, for each pair that has
    one. A row with no readable date counts from the start. One stored before its instrument was
    tracked counts as soon as its symbol means one."""
    first = func.min(func.coalesce(SourceRow.effective_date, _UNDATED))
    named = (SourceRow.source, SourceRow.symbol, SourceRow.currency)
    query = (
        select(SourceRow.account_id, SourceRow.symbol_id, *named, first)
        .where(SourceRow.outcome != Outcome.COMMITTED, SourceRow.moves_shares.is_(True))
        .group_by(SourceRow.account_id, SourceRow.symbol_id, *named)
    )
    if account_ids is not None:
        query = query.where(SourceRow.account_id.in_(account_ids))
    found: dict[Pair, list[str]] = defaultdict(list)
    for account_id, symbol_id, source, symbol, currency, day in session.execute(query).all():
        meant = symbol_id or known_instrument(session, source, symbol, currency)
        if meant is not None and (pairs is None or (account_id, meant) in pairs):
            found[account_id, meant].append(day)
    return found


def _why_unknown(
    position: Position, events: Collection[Event], rates: Mapping[str, Decimal | None]
) -> Unknown | None:
    if position.quantity != 0:
        return position.unknown
    unrated = [
        Unknown(Cause.RATE, event.date, event.kind)
        for event in events
        if event.event_id in position.realized and rates[event.event_id] is None
    ]
    return position.realized_unknown or min(unrated, key=lambda why: why.date, default=None)


def _native(amount: Decimal | None, stated: str | None, currency: str) -> Decimal | None:
    return amount if stated == currency else None


def _event(
    activity: Activity,
    currency: str,
    trade: TradeDetail | None,
    income: IncomeDetail | None,
    transfer: TransferDetail | None,
) -> Event | None:
    """`None` when its detail is missing or incomplete."""
    kind = Kind(activity.event_type)
    base = (str(activity.id), kind, activity.effective_date)
    order = activity.same_day_order
    if trade is not None:
        amount = trade.total_cost if kind == Kind.BUY else trade.net_proceeds
        return Event(*base, trade.quantity, amount, order)
    if transfer is not None:
        basis = transfer.transferred_basis_amount if kind == Kind.TRANSFER_IN else None
        basis = _native(basis, transfer.transferred_basis_currency, currency)
        return Event(*base, transfer.quantity, basis, order)
    if income is None:
        return None
    if kind == Kind.STOCK_DIVIDEND:
        if income.quantity is None:
            return None
        value = _native(income.reported_value_amount, income.reported_value_currency, currency)
        return Event(*base, income.quantity, value, order)
    return Event(*base, Decimal(0), _native(income.amount, income.currency, currency), order)


def _splits(session: Session, symbols: Collection[str]) -> dict[str, list[Split]]:
    """The recorded splits, and each unsettled conflict as a split with no ratio."""
    found: dict[str, list[Split]] = defaultdict(list)
    for fact in session.scalars(
        select(CorporateAction).where(CorporateAction.symbol_id.in_(symbols))
    ):
        found[fact.symbol_id].append(
            Split(str(fact.id), fact.ex_date, fact.old_shares, fact.new_shares)
        )
    for symbol_id, ex_date in session.execute(
        select(CorporateActionObservation.symbol_id, CorporateActionObservation.ex_date)
        .where(
            CorporateActionObservation.symbol_id.in_(symbols),
            CorporateActionObservation.disposition == Disposition.UNRESOLVED_CONFLICT,
        )
        .distinct()
    ):
        found[symbol_id].append(Split("conflict", ex_date, None, None))
    return found
