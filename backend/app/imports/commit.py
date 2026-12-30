"""The one path by which rows from a source become activities, whether they came from a file
or a sync."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import groupby

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.activity.convergence import Candidate, converge
from app.activity.writer import Scope, lock_account, write
from app.adapters.brokers.base import Row
from app.adapters.market.base import MarketProvider
from app.imports.rows import Payment, facts, paid_in, payments, to_store, unrecordable
from app.instruments.fx import rates_on
from app.instruments.identity import CURRENCIES
from app.instruments.registry import provider_answers
from app.instruments.resolver import known_instrument, resolve
from app.models import ImportRun, SourceRow
from app.models.activity import Source
from app.models.imports import Hold, Outcome, RunKind

Rates = Mapping[Payment, Decimal | None]
"""The CAD rate by currency and date."""

_IMPORTS = 6
"""The key of the advisory lock `lock_imports` takes."""


@dataclass(frozen=True)
class FileInfo:
    name: str
    sha256: str


@dataclass
class Summary:
    added: int = 0
    """New activities."""
    merged: int = 0
    """Rows that are an activity already recorded by hand or by another source."""
    known: int = 0
    """Rows stored before, which are left as they are."""
    held: int = 0
    refused: int = 0
    first_date: str | None = None
    last_date: str | None = None


def lock_imports(session: Session) -> None:
    """Holds every other import and mapping back until commit. Without it, a symbol mapped during
    an upload would miss the rows that upload is about to hold. Call it before anything else."""
    session.execute(select(func.pg_advisory_xact_lock(_IMPORTS)))


def import_rows(
    session: Session,
    provider: MarketProvider,
    *,
    source: str,
    account_id: int,
    rows: Sequence[Row],
    file: FileInfo | None,
    today: str,
    now: datetime,
    rates: Rates | None = None,
) -> Summary:
    """Records `rows`, which `source` reports for one account, in the order given. A `file`
    makes this a file run; without one it is a sync.

    A row stored before is left alone, whatever became of its activity. The one exception is a
    refused row the adapter can read, now if not before, which is tried again. Every other row
    is stored with its outcome. A run is stored only when it brings a new row. May call the
    provider, to track a new instrument and for USD/CAD closes, and raises `ProviderFailed` when
    it cannot answer.

    A caller with several accounts passes the `rates` of them all: entering a trade by hand
    stores closes and then locks its account, so closes are never stored with one locked.
    """
    incoming = [to_store(row, source, account_id) for row in rows]
    if rates is None:
        rates = fx_rates(session, provider, payments(rows), today)
    lock_account(session, account_id)
    summary = Summary()
    dates = sorted(row.effective_date for row in incoming if row.effective_date is not None)
    if dates:
        summary.first_date, summary.last_date = dates[0], dates[-1]
    found, corrected = _to_settle(session, source, account_id, incoming)
    summary.known = len(incoming) - len(found)
    new = [row for row in found if row.id is None]
    if new:
        run = ImportRun(
            source=source,
            kind=RunKind.FILE if file else RunKind.SYNC,
            account_id=account_id,
            first_date=summary.first_date,
            last_date=summary.last_date,
            file_name=file.name if file else None,
            file_hash=file.sha256 if file else None,
            created_at=now,
        )
        session.add(run)
        session.flush()
        for row in new:
            row.run_id = run.id
    recordable: list[SourceRow] = []
    for row in found:
        if row.event_type is None:
            continue
        why = unrecordable(row, today)
        if why is not None:
            row.outcome, row.reason = Outcome.REFUSED, why
        elif row.identity in corrected:
            row.outcome, row.reason = Outcome.HELD, Hold.CORRECTION
        else:
            recordable.append(row)
    settle(session, provider, recordable, rates, now, summary)
    for row in new:
        if row.moves_shares and row.symbol_id is None:
            row.symbol_id = known_instrument(session, source, row.symbol, row.currency)
    session.add_all(new)
    session.flush()
    _retire_unread(session, recordable)
    summary.held = sum(row.outcome == Outcome.HELD for row in found)
    summary.refused = sum(row.outcome == Outcome.REFUSED for row in found)
    return summary


def settle_symbol(
    session: Session,
    provider: MarketProvider,
    source: str,
    symbol: str,
    currency: str,
    today: str,
    now: datetime,
) -> Summary:
    """Records, from what is stored, the rows held because `source`'s `symbol` in `currency`
    meant no instrument. Call it once the symbol resolves. A row may still be held, for
    another reason. Every row of that symbol not recorded follows what it means now."""
    named = (
        SourceRow.source == source,
        SourceRow.symbol == symbol,
        SourceRow.currency == currency,
    )
    session.execute(
        update(SourceRow)
        .where(*named, SourceRow.outcome != Outcome.COMMITTED)
        .values(symbol_id=known_instrument(session, source, symbol, currency))
    )
    rows = session.scalars(
        select(SourceRow)
        .where(*named, SourceRow.outcome == Outcome.HELD, SourceRow.reason == Hold.SYMBOL)
        .order_by(SourceRow.account_id, SourceRow.id)
        .with_for_update()
    ).all()
    paid = [(paid_in(row), row.effective_date) for row in rows]
    rates = fx_rates(session, provider, paid, today)
    summary = Summary()
    for account_id, group in groupby(rows, key=lambda row: row.account_id):
        lock_account(session, account_id)
        settle(session, provider, list(group), rates, now, summary)
    summary.held = sum(row.outcome == Outcome.HELD for row in rows)
    session.flush()
    return summary


def fx_rates(
    session: Session, provider: MarketProvider, paid: Iterable[Payment], today: str
) -> Rates:
    """The CAD rate for each of `paid` that can have one. Looked up before an account is
    locked, since it may call the provider, and at most once."""
    days: dict[str, set[str]] = defaultdict(set)
    for currency, day in paid:
        if currency in CURRENCIES and day is not None and day <= today:
            days[currency].add(day)
    return {
        (currency, day): rate
        for currency, wanted in days.items()
        for day, rate in rates_on(session, provider, currency, wanted, today).items()
    }


def settle(
    session: Session,
    provider: MarketProvider,
    rows: Sequence[SourceRow],
    rates: Rates,
    now: datetime,
    summary: Summary,
) -> None:
    """Records each of one account's recordable rows, or holds it. The caller holds the account,
    and `rows` are in the order they apply."""
    if not rows:
        return
    source, account_id = rows[0].source, rows[0].account_id
    resolved: dict[tuple[str, str], str | None] = {}
    ready: list[tuple[SourceRow, Candidate]] = []
    for row in rows:
        if row.symbol is not None and row.currency is not None:
            named = (row.symbol, row.currency)
            if named not in resolved:
                with provider_answers(provider):
                    resolved[named] = resolve(session, provider, source, *named)
            row.symbol_id = resolved[named]
            if row.symbol_id is None:
                row.outcome, row.reason = Outcome.HELD, Hold.SYMBOL
                continue
        if row.event_type is None or row.effective_date is None:
            raise ValueError(f"Row {row.identity} cannot be recorded.")
        scope = Scope(account_id, row.symbol_id, row.event_type, row.effective_date)
        detail, stated = facts(row, rates.get((paid_in(row), row.effective_date)))
        ready.append((row, Candidate(scope, detail, stated, row.stable, row.run_id)))
    outcomes = converge(session, source, [candidate for _, candidate in ready])
    for (row, candidate), outcome in zip(ready, outcomes, strict=True):
        if isinstance(outcome, Hold):
            row.outcome, row.reason = Outcome.HELD, outcome
            continue
        if outcome is None:
            outcome = write(
                session, candidate.scope, candidate.detail, candidate.facts, now, Source.IMPORT
            ).id
            summary.added += 1
        else:
            summary.merged += 1
        row.outcome, row.reason, row.activity_id = Outcome.COMMITTED, None, outcome


@dataclass(frozen=True)
class _Version:
    """One of the rows that share an identity."""

    fingerprint: str
    read: bool
    """Whether the adapter could read it."""
    again: int | None = None
    """The id of a stored row to try again."""


def _to_settle(
    session: Session, source: str, account_id: int, incoming: Sequence[SourceRow]
) -> tuple[list[SourceRow], set[str]]:
    """The rows to deal with, in the order given: those not stored before, each with its
    ordinal, and those stored as refused that can be read, which are tried again as they read
    now. With them, the stable ids of which two versions could be read, so that neither can be
    trusted."""
    stored: dict[str, list[_Version]] = defaultdict(list)
    for identity, fingerprint, row_id, outcome, event_type in session.execute(
        select(
            SourceRow.identity,
            SourceRow.fingerprint,
            SourceRow.id,
            SourceRow.outcome,
            SourceRow.event_type,
        )
        .where(SourceRow.account_id == account_id, SourceRow.source == source)
        .order_by(SourceRow.ordinal)
    ):
        read = event_type is not None
        again = row_id if outcome == Outcome.REFUSED else None
        stored[identity].append(_Version(fingerprint, read, again))
    seen: Counter[str] = Counter()
    found: list[SourceRow] = []
    corrected: set[str] = set()
    for row in incoming:
        versions = stored[row.identity]
        if row.stable:
            prints = [version.fingerprint for version in versions]
            at = prints.index(row.fingerprint) if row.fingerprint in prints else len(versions)
        else:
            at = seen[row.identity]
            seen[row.identity] += 1
        read = row.event_type is not None
        if at == len(versions):
            row.ordinal = at
            found.append(row)
            versions.append(_Version(row.fingerprint, read))
        elif read and (row_id := versions[at].again) is not None:
            kept = session.get_one(SourceRow, row_id)
            kept.event_type, kept.moves_shares = row.event_type, row.moves_shares
            found.append(kept)
            versions[at] = _Version(row.fingerprint, read)
        else:
            continue
        others = versions[:at] + versions[at + 1 :]
        if row.stable and read and any(version.read for version in others):
            corrected.add(row.identity)
    return found, corrected


def _retire_unread(session: Session, rows: Sequence[SourceRow]) -> None:
    """Each of `rows` with a stable id is the only version of it that could be read, so an
    earlier one no longer leaves its position unknown."""
    for row in rows:
        if row.ordinal > 0 and row.stable:
            session.execute(
                update(SourceRow)
                .where(
                    SourceRow.account_id == row.account_id,
                    SourceRow.source == row.source,
                    SourceRow.identity == row.identity,
                    SourceRow.ordinal < row.ordinal,
                )
                .values(moves_shares=False, reason="A later export states this row in full.")
            )
