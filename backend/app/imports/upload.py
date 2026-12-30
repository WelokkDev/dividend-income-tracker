import csv
import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import chain

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.adapters.brokers.base import FileAdapter, Row
from app.adapters.market.base import MarketProvider
from app.errors import Refused
from app.imports.commit import FileInfo, Summary, fx_rates, import_rows
from app.imports.rows import payments
from app.models import SourceAccount


def read_file(adapter: FileAdapter, content: bytes) -> list[Row]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("The file is not UTF-8 text.") from exc
    try:
        return adapter.parse(text)
    except csv.Error as exc:
        raise ValueError("The file is not a CSV that can be read.") from exc


def account_targets(
    session: Session, source: str, rows: Sequence[Row], chosen: Mapping[str, int]
) -> dict[str, int]:
    """The account each account `rows` name feeds: its kept link, or else `chosen`. One with
    neither is left out. A kept link cannot be changed."""
    named = {row.account for row in rows}
    linked = dict(
        session.execute(
            select(SourceAccount.source_account, SourceAccount.account_id).where(
                SourceAccount.source == source, SourceAccount.source_account.in_(named)
            )
        ).all()
    )
    for source_account, account_id in linked.items():
        if chosen.get(source_account, account_id) != account_id:
            raise Refused(f"{source_account} already feeds another account.")
    return {**{name: chosen[name] for name in named if name in chosen}, **linked}


def unlinked(rows: Sequence[Row], targets: Mapping[str, int]) -> Counter[str]:
    """How many rows each account without a target has. One with nothing to record, and no row
    that names a security, needs none."""
    needed = {row.account for row in rows if row.event_type is not None or row.symbol is not None}
    return Counter(row.account for row in rows if row.account in needed - targets.keys())


def import_file(
    session: Session,
    provider: MarketProvider,
    adapter: FileAdapter,
    name: str,
    content: bytes,
    rows: Sequence[Row],
    targets: Mapping[str, int],
    today: str,
    now: datetime,
) -> dict[int, Summary]:
    """Records a file's `rows`, each account's into the account `targets` gives it, and keeps
    the link of every account the file names. Rows that name no account are sent where
    `targets` says this time only, and those of an account it leaves out are not stored. No
    account is ever created here."""
    file = FileInfo(name, hashlib.sha256(content).hexdigest())
    by_account: dict[int, list[Row]] = {account_id: [] for account_id in sorted(targets.values())}
    for row in rows:
        if row.account in targets:
            by_account[targets[row.account]].append(row)
    # Before the links, which hold the accounts they name.
    rates = fx_rates(session, provider, payments(chain(*by_account.values())), today)
    links = [
        {"source": adapter.key, "source_account": source_account, "account_id": account_id}
        for source_account, account_id in targets.items()
        if source_account
    ]
    if links:
        session.execute(insert(SourceAccount).values(links).on_conflict_do_nothing())
    return {
        account_id: import_rows(
            session,
            provider,
            source=adapter.key,
            account_id=account_id,
            rows=kept,
            file=file,
            today=today,
            now=now,
            rates=rates,
        )
        for account_id, kept in by_account.items()
    }
