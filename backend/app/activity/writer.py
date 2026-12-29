from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import Session

from app.accounting.income import IncomeFacts, net_received
from app.errors import NotFound, Refused
from app.models import Account, Activity, IncomeDetail, TradeDetail, TransferDetail
from app.models.activity import Lifecycle, Source

Detail = type[TradeDetail] | type[IncomeDetail] | type[TransferDetail]

FX_FACTS = frozenset({"fx_rate_to_cad", "fx_rate_source"})
"""Never part of what makes two activities the same."""
_NET_AND_ITS_PARTS = frozenset(
    {"gross_amount", "net_amount", "withholding_tax_amount", "withholding_tax_currency"}
)


@dataclass(frozen=True)
class Scope:
    account_id: int
    symbol_id: str | None
    event_type: str
    date: str


def lock_account(session: Session, account_id: int) -> None:
    """Holds the account until commit, so its writers take same-day orders one at a time."""
    locked = session.scalar(select(Account.id).where(Account.id == account_id).with_for_update())
    if locked is None:
        raise NotFound("Account not found")


def in_scope(scope: Scope) -> tuple[ColumnElement[bool], ...]:
    """The activities of the scope's account, instrument, and date, of every type."""
    return (
        Activity.account_id == scope.account_id,
        Activity.symbol_id.is_not_distinct_from(scope.symbol_id),
        Activity.effective_date == scope.date,
    )


def agree(detail: Detail, typed: Mapping[str, Any], stated: Mapping[str, Any]) -> bool:
    """Whether an entry made by hand is what a source stated. What the source left out is no
    difference. Nor is what the entry left out of a dividend's gross, tax, and net, when the
    same net arrived."""
    names = {name for name in _typed_facts(detail, stated) if stated[name] is not None}
    if detail is IncomeDetail:
        arrived = _net(typed)
        if arrived is not None and arrived == _net(stated):
            names -= {name for name in _NET_AND_ITS_PARTS if typed[name] is None}
    return all(typed[name] == stated[name] for name in names)


def _typed_facts(detail: Detail, facts: Mapping[str, object]) -> list[str]:
    """The names of what an entry made by hand is matched on. A trade's total is worked out
    from what was typed, so it is not one of them."""
    if detail is TradeDetail:
        return ["quantity", "unit_price", "commission"]
    return [name for name in facts if name not in FX_FACTS]


def _net(facts: Mapping[str, Any]) -> Decimal | None:
    return net_received(
        IncomeFacts(**{item.name: facts[item.name] for item in fields(IncomeFacts)})
    )


def write(
    session: Session,
    scope: Scope,
    detail: Detail,
    facts: Mapping[str, object],
    now: datetime,
    source: Source,
) -> Activity:
    """Writes an activity with its detail. The caller holds the account.

    The activity is ordered after every one of its instrument already recorded on its date,
    voided ones included, so an order is never reused. One without an instrument takes order 0.
    """
    latest = None
    if scope.symbol_id is not None:
        latest = session.scalar(select(func.max(Activity.same_day_order)).where(*in_scope(scope)))
    activity = Activity(
        account_id=scope.account_id,
        symbol_id=scope.symbol_id,
        event_type=scope.event_type,
        effective_date=scope.date,
        same_day_order=0 if latest is None else latest + 1,
        lifecycle_status=Lifecycle.ACTIVE,
        source=source,
        created_at=now,
    )
    session.add(activity)
    session.flush()
    session.add(detail(activity_id=activity.id, event_type=scope.event_type, **facts))
    session.flush()
    return activity


def record(
    session: Session,
    scope: Scope,
    detail: Detail,
    facts: Mapping[str, object],
    now: datetime,
    duplicate: str,
) -> Activity:
    """Writes an activity entered by hand. An active activity with the same scope and facts,
    the FX rate aside, is refused with the `duplicate` message, and so is an imported one that
    agrees with what was typed."""
    lock_account(session, scope.account_id)
    recorded = session.execute(
        select(Activity.source, detail)
        .join(detail, detail.activity_id == Activity.id)
        .where(
            *in_scope(scope),
            Activity.event_type == scope.event_type,
            Activity.lifecycle_status == Lifecycle.ACTIVE,
        )
    ).all()
    for source, row in recorded:
        stated = {name: getattr(row, name) for name in facts}
        if source == Source.IMPORT and agree(detail, facts, stated):
            raise Refused(
                f"{duplicate} It was imported. To change it, delete it and enter it again."
            )
        if source == Source.MANUAL and all(
            facts[name] == stated[name] for name in _typed_facts(detail, facts)
        ):
            raise Refused(duplicate)
    return write(session, scope, detail, facts, now, Source.MANUAL)


def void(
    session: Session,
    ids: Collection[int] | None,
    event_types: Iterable[str],
    now: datetime,
    reason: str = "deleted",
) -> int:
    """Void the active activities of `event_types` in `ids`, or every one when `ids` is `None`.
    Returns how many were voided; ids that are unknown, of another type, or already voided are
    skipped."""
    query = (
        update(Activity)
        .where(
            Activity.lifecycle_status == Lifecycle.ACTIVE,
            Activity.event_type.in_(list(event_types)),
        )
        .values(
            lifecycle_status=Lifecycle.VOIDED,
            lifecycle_changed_at=now,
            lifecycle_change_reason=reason,
        )
        .returning(Activity.id)
    )
    if ids is not None:
        query = query.where(Activity.id.in_(ids))
    return len(session.execute(query).all())
