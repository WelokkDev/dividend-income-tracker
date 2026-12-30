import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
from sqlalchemy import func, select

from app.adapters.brokers import FILE_ADAPTERS
from app.clock import utc_today
from app.imports.commit import lock_imports, settle_symbol
from app.imports.upload import account_targets, import_file, read_file, unlinked
from app.instruments.identity import Currency, has_exchange_suffix, make_symbol_id
from app.instruments.registry import Unlisted, ensure_instrument
from app.instruments.resolver import delete_mapping, known_instrument, mappings, save_mapping
from app.models import Account, Instrument, Portfolio, SourceRow
from app.models.imports import Hold, Outcome
from app.routers.deps import ProviderDep, SessionDep, refusals, track
from app.routers.inputs import clean_ticker, require
from app.routers.schemas import PlainDecimal, account_names

router = APIRouter(prefix="/imports", tags=["imports"])

_ACCOUNTS = TypeAdapter(dict[str, int])


class SourceOut(BaseModel):
    key: str
    name: str


class UnlinkedOut(BaseModel):
    source_account: str
    """The file's own name for the account. Empty for rows that name none."""
    rows: int


class NeedsAccountsOut(BaseModel):
    """Nothing was stored: the file names accounts that feed none of ours yet."""

    status: Literal["needs_accounts"] = "needs_accounts"
    accounts: list[UnlinkedOut]


class AccountResultOut(BaseModel):
    account_id: int
    account_name: str
    portfolio_name: str
    added: int
    """New activities."""
    merged: int
    """Rows that are an activity already recorded."""
    known: int
    """Rows imported before, left as they are."""
    held: int
    refused: int
    first_date: str | None
    last_date: str | None


class ImportedOut(BaseModel):
    status: Literal["imported"] = "imported"
    results: list[AccountResultOut]
    left_out: int
    """Rows of unlinked accounts with nothing to record or to report. They are not stored."""


class RowOut(BaseModel):
    """A row as its source stated it: shares and cash in (+) or out (-)."""

    id: int
    account_id: int
    account_name: str
    portfolio_name: str
    source: str
    source_name: str
    date: str | None
    raw_type: str
    symbol: str | None
    currency: str | None
    symbol_id: str | None
    quantity: PlainDecimal | None
    amount: PlainDecimal | None
    outcome: Literal["held", "refused"]
    reason: str
    """One of `symbol`, `conflict`, `correction`, `multiplicity` for a held row; a sentence for
    a refused one."""
    moves_shares: bool
    """Whether its position's quantity is unknown until it is dealt with."""


class RowsOut(BaseModel):
    rows: list[RowOut]
    total: int
    page: int
    page_size: int


class UnmappedOut(BaseModel):
    source: str
    source_name: str
    symbol: str
    currency: str
    rows: int


class MapIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    symbol: str
    currency: Currency
    target: str
    """The ticker it means, in the same currency."""
    unlisted: bool = False
    """Add the target without market data when the provider does not list it."""


class MappedOut(BaseModel):
    symbol_id: str
    committed: int
    held: int
    """Rows still held, for another reason."""


class MappingOut(BaseModel):
    source: str
    source_name: str
    symbol: str
    currency: str
    symbol_id: str


def _source_name(key: str) -> str:
    adapter = FILE_ADAPTERS.get(key)
    return key if adapter is None else adapter.name


@router.get("/sources")
def list_sources() -> list[SourceOut]:
    adapters = sorted(FILE_ADAPTERS.values(), key=lambda adapter: adapter.name)
    return [SourceOut(key=adapter.key, name=adapter.name) for adapter in adapters]


def _own_page(x_requested_with: Annotated[str | None, Header()] = None) -> None:
    """Refuses a form another website sends. A browser sends one without asking, unless it
    carries a header of its own; then it asks first, and the app never agrees. It asks for JSON
    too, so only a form needs this."""
    if x_requested_with is None:
        raise HTTPException(403, "An upload needs the X-Requested-With header.")


@router.post("", dependencies=[Depends(_own_page)])
def upload(
    session: SessionDep,
    provider: ProviderDep,
    source: Annotated[str, Form()],
    file: UploadFile,
    accounts: Annotated[str, Form()] = "{}",
) -> NeedsAccountsOut | ImportedOut:
    """Records a source's export. `accounts` is a JSON object from each account the file names
    to the account of ours it feeds, needed only the first time and only for one with something
    to record or a row that names a security; `""` stands for rows that name none. Calls the
    provider to track new instruments and for USD/CAD closes. Everything is stored or nothing
    is."""
    adapter = FILE_ADAPTERS.get(source)
    if adapter is None:
        raise HTTPException(404, "Source not found")
    try:
        chosen = _ACCOUNTS.validate_python(json.loads(accounts))
    except (ValueError, ValidationError) as exc:
        raise HTTPException(422, "`accounts` must map account names to account ids.") from exc
    content = file.file.read()
    with refusals():
        rows = read_file(adapter, content)
        lock_imports(session)
        targets = account_targets(session, adapter.key, rows, chosen)
        needed = unlinked(rows, targets)
        if needed:
            return NeedsAccountsOut(
                accounts=[
                    UnlinkedOut(source_account=name, rows=count)
                    for name, count in sorted(needed.items())
                ]
            )
        for account_id in set(targets.values()):
            require(session, Account, account_id, "Account")
        imported = import_file(
            session,
            provider,
            adapter,
            file.filename or "",
            content,
            rows,
            targets,
            utc_today(),
            datetime.now(UTC),
        )
    names = account_names(session)
    session.commit()
    return ImportedOut(
        results=[
            AccountResultOut(
                account_id=account_id,
                account_name=names[account_id][0],
                portfolio_name=names[account_id][1],
                added=summary.added,
                merged=summary.merged,
                known=summary.known,
                held=summary.held,
                refused=summary.refused,
                first_date=summary.first_date,
                last_date=summary.last_date,
            )
            for account_id, summary in imported.items()
        ],
        left_out=sum(row.account not in targets for row in rows),
    )


@router.get("/rows")
def list_rows(
    session: SessionDep,
    outcome: Literal["held", "refused"] | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=10, le=200)] = 50,
) -> RowsOut:
    """The rows that were not recorded, newest first."""
    where = SourceRow.outcome == outcome if outcome else SourceRow.outcome != Outcome.COMMITTED
    total = session.scalar(select(func.count()).select_from(SourceRow).where(where))
    found = session.execute(
        select(SourceRow, Account.name, Portfolio.name)
        .join(Account, Account.id == SourceRow.account_id)
        .join(Portfolio, Portfolio.id == Account.portfolio_id)
        .where(where)
        .order_by(SourceRow.effective_date.desc().nulls_last(), SourceRow.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return RowsOut(
        rows=[
            RowOut(
                id=row.id,
                account_id=row.account_id,
                account_name=account_name,
                portfolio_name=portfolio_name,
                source=row.source,
                source_name=_source_name(row.source),
                date=row.effective_date,
                raw_type=row.raw_type,
                symbol=row.symbol,
                currency=row.currency,
                symbol_id=row.symbol_id
                or known_instrument(session, row.source, row.symbol, row.currency),
                quantity=row.quantity,
                amount=row.amount,
                outcome="held" if row.outcome == Outcome.HELD else "refused",
                reason=row.reason or "",
                moves_shares=row.moves_shares,
            )
            for row, account_name, portfolio_name in found
        ],
        total=total or 0,
        page=page,
        page_size=page_size,
    )


@router.get("/symbols")
def list_unmapped(session: SessionDep) -> list[UnmappedOut]:
    """Each source's symbols with rows held until the symbol is mapped."""
    named = (SourceRow.source, SourceRow.symbol, SourceRow.currency)
    found = session.execute(
        select(*named, func.count())
        .where(SourceRow.outcome == Outcome.HELD, SourceRow.reason == Hold.SYMBOL)
        .group_by(*named)
        .order_by(*named)
    )
    return [
        UnmappedOut(
            source=source,
            source_name=_source_name(source),
            symbol=symbol,
            currency=currency,
            rows=count,
        )
        for source, symbol, currency, count in found
        if symbol is not None and currency is not None
    ]


@router.post("/symbols", status_code=201)
def map_symbol(body: MapIn, session: SessionDep, provider: ProviderDep) -> MappedOut:
    """Saves what a source's symbol means and records the rows held for it. Calls the provider
    to track a target that is new, unless it is added `unlisted`, and for USD/CAD closes."""
    symbol = body.symbol.strip().upper()
    if not symbol:
        raise HTTPException(422, "A symbol is required.")
    target = clean_ticker(body.target)
    symbol_id = make_symbol_id(target, body.currency)
    if body.unlisted and has_exchange_suffix(target):
        raise HTTPException(422, "Enter the ticker without its exchange suffix, such as ENB.")
    lock_imports(session)
    if body.unlisted and session.get(Instrument, symbol_id) is None:
        ensure_instrument(session, provider, Unlisted(target, body.currency))
    else:
        track(session, provider, symbol_id)
    save_mapping(session, body.source, symbol, body.currency, symbol_id)
    with refusals():
        summary = settle_symbol(
            session, provider, body.source, symbol, body.currency, utc_today(), datetime.now(UTC)
        )
    session.commit()
    return MappedOut(
        symbol_id=symbol_id, committed=summary.added + summary.merged, held=summary.held
    )


@router.get("/mappings")
def list_mappings(session: SessionDep) -> list[MappingOut]:
    return [
        MappingOut(
            source=mapping.source,
            source_name=_source_name(mapping.source),
            symbol=mapping.symbol,
            currency=mapping.currency,
            symbol_id=mapping.symbol_id,
        )
        for mapping in mappings(session)
    ]


@router.delete("/mappings", status_code=204)
def remove_mapping(session: SessionDep, source: str, symbol: str, currency: str) -> None:
    """Rows already recorded stay as they are."""
    if not delete_mapping(session, source, symbol, currency):
        raise HTTPException(404, "Mapping not found")
    session.commit()
