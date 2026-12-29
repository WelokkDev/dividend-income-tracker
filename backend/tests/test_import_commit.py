from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.positions import Cause, Kind, Side, TransferType, Unknown
from app.activity.positions import positions
from app.activity.writer import void
from app.adapters.brokers.wealthsimple_csv import WealthsimpleCsv
from app.adapters.market.demo import DemoProvider
from app.errors import ProviderFailed
from app.imports.commit import FileInfo, settle_symbol
from app.imports.rows import fingerprint
from app.instruments.resolver import delete_mapping, save_mapping
from app.models import (
    Activity,
    FxRate,
    ImportRun,
    IncomeDetail,
    Instrument,
    SourceRow,
    TradeDetail,
    TransferDetail,
)
from tests.helpers import (
    FEED,
    TODAY,
    add_account,
    add_income,
    add_instruments,
    add_trade,
    add_transfer,
    add_usd_cad,
    bring,
    buy_row,
    feed_row,
    sell_row,
)

D = Decimal
DAY = "2026-02-02"
HASH = "ab" * 32


@pytest.fixture
def account(session: Session) -> int:
    add_instruments(session, "BRCH_CAD", "MAPL_CAD", "MAPL_USD", "OAKU_USD")
    return add_account(session)


def stored(session: Session) -> list[SourceRow]:
    return list(session.scalars(select(SourceRow).order_by(SourceRow.id)))


def outcomes(session: Session) -> list[tuple[str, str | None]]:
    return [(row.outcome, row.reason) for row in stored(session)]


def trades(session: Session) -> list[tuple[Activity, TradeDetail]]:
    rows = session.execute(
        select(Activity, TradeDetail)
        .join(TradeDetail, TradeDetail.activity_id == Activity.id)
        .where(Activity.lifecycle_status == "active")
        .order_by(Activity.id)
    )
    return [(activity, detail) for activity, detail in rows]


def quantity(session: Session, account: int, symbol_id: str = "BRCH_CAD") -> Decimal | None:
    return positions(session, TODAY, pairs=[(account, symbol_id)])[
        account, symbol_id
    ].position.quantity


def test_a_new_row_is_one_imported_activity_with_the_total_as_reported(
    session: Session, demo: DemoProvider, account: int
) -> None:
    row = feed_row("BUY", DAY, quantity="100.5", price="12.3456", amount="-1240.73", fee="0")

    summary = bring(session, demo, account, [row])

    assert (summary.added, summary.merged, summary.known, summary.held, summary.refused) == (
        1,
        0,
        0,
        0,
        0,
    )
    [(activity, detail)] = trades(session)
    assert (activity.source, activity.symbol_id, activity.event_type, activity.same_day_order) == (
        "import",
        "BRCH_CAD",
        "BUY",
        0,
    )
    assert (detail.quantity, detail.unit_price, detail.commission) == (
        D("100.5"),
        D("12.3456"),
        D(0),
    )
    assert (detail.total_cost, detail.net_proceeds) == (D("1240.73"), None)
    [kept] = stored(session)
    assert (kept.outcome, kept.reason, kept.activity_id) == ("committed", None, activity.id)
    assert (kept.symbol_id, kept.quantity, kept.amount, kept.ordinal) == (
        "BRCH_CAD",
        D("100.5"),
        D("-1240.73"),
        0,
    )


def test_a_sell_keeps_its_net_proceeds(session: Session, demo: DemoProvider, account: int) -> None:
    bring(session, demo, account, [buy_row("2026-01-05", "10", "5"), sell_row(DAY, "4", "6", "1")])

    [_, (_, sale)] = trades(session)
    assert (sale.quantity, sale.total_cost, sale.net_proceeds) == (D(4), None, D(23))
    assert quantity(session, account) == D(6)


def test_the_same_rows_again_create_nothing(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [buy_row(DAY, "10", "5"), feed_row(None, DAY, None, amount="500")]
    bring(session, demo, account, rows)

    again = bring(session, demo, account, rows)

    assert (again.added, again.known, again.held, again.refused) == (0, 2, 0, 0)
    assert len(trades(session)) == 1
    assert len(stored(session)) == 2
    assert len(session.scalars(select(ImportRun)).all()) == 1


def test_same_day_rows_take_successive_orders_in_the_order_given(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(
        session,
        demo,
        account,
        [buy_row(DAY, "10", "5"), sell_row(DAY, "4", "6"), buy_row(DAY, "3", "7")],
    )

    assert [(a.event_type, a.same_day_order) for a, _ in trades(session)] == [
        ("BUY", 0),
        ("SELL", 1),
        ("BUY", 2),
    ]


def test_two_identical_rows_are_two_trades_and_a_replay_adds_none(
    session: Session, demo: DemoProvider, account: int
) -> None:
    twins = [buy_row(DAY, "10", "5"), buy_row(DAY, "10", "5")]

    first = bring(session, demo, account, twins)
    again = bring(session, demo, account, twins)

    assert (first.added, again.added, again.known) == (2, 0, 2)
    assert [row.ordinal for row in stored(session)] == [0, 1]
    assert quantity(session, account) == D(20)


def test_one_of_two_twins_seen_again_adds_nothing(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "10", "5"), buy_row(DAY, "10", "5")])

    again = bring(session, demo, account, [buy_row(DAY, "10", "5")])

    assert (again.added, again.known) == (0, 1)


def test_an_identical_row_this_source_showed_fewer_of_before_is_held(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "10", "5")])

    later = bring(session, demo, account, [buy_row(DAY, "10", "5"), buy_row(DAY, "10", "5")])

    assert (later.added, later.known, later.held) == (0, 1, 1)
    assert outcomes(session) == [("committed", None), ("held", "multiplicity")]
    assert quantity(session, account) is None


def test_the_same_row_in_another_account_is_its_own(
    session: Session, demo: DemoProvider, account: int
) -> None:
    other = add_account(session, "RRSP", "Other")

    bring(session, demo, account, [buy_row(DAY, "10", "5")])
    summary = bring(session, demo, other, [buy_row(DAY, "10", "5")])

    assert summary.added == 1
    assert {activity.account_id for activity, _ in trades(session)} == {account, other}


def test_the_fingerprint_is_the_economics_not_the_spelling_or_the_description() -> None:
    row = buy_row(DAY, "10", "5")

    assert fingerprint(row) == fingerprint(
        replace(
            buy_row(DAY, "10.00", "5.0", "0.000"),
            description="Bought",
            source_id="O-1",
            fx_rate=D("1.25"),
        )
    )
    assert fingerprint(row) != fingerprint(replace(row, quantity=D(-10)))
    assert fingerprint(row) != fingerprint(replace(row, raw_type="BUY (Ca.)"))
    assert fingerprint(row) != fingerprint(replace(row, account="U2"))
    assert fingerprint(row) != fingerprint(replace(row, priced_in="USD"))


def test_a_run_says_where_it_came_from_and_what_dates_it_covers(
    session: Session, demo: DemoProvider, account: int
) -> None:
    file = FileInfo("january.csv", HASH)
    bring(
        session,
        demo,
        account,
        [buy_row("2026-01-05", "10", "5"), buy_row(DAY, "1", "5")],
        file=file,
    )
    bring(session, demo, account, [buy_row("2026-02-20", "2", "5")])

    from_file, from_sync = session.scalars(select(ImportRun).order_by(ImportRun.id)).all()

    assert (from_file.source, from_file.kind, from_file.account_id) == (FEED, "file", account)
    assert (from_file.file_name, from_file.file_hash) == ("january.csv", HASH)
    assert (from_file.first_date, from_file.last_date) == ("2026-01-05", DAY)
    assert (from_sync.kind, from_sync.file_name, from_sync.file_hash) == ("sync", None, None)
    assert {row.run_id for row in stored(session)} == {from_file.id, from_sync.id}


def test_rows_with_no_file_commit_one_of_each_kind(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [
        buy_row("2026-01-05", "10", "5"),
        feed_row("DIVIDEND", "2026-01-20", amount="3.10"),
        feed_row("TRANSFER_IN", "2026-01-22", quantity="4"),
        feed_row("INTEREST", "2026-01-25", None, amount="0.42"),
        feed_row(None, "2026-01-26", None, amount="-25"),
    ]

    summary = bring(session, demo, account, rows)

    assert (summary.added, summary.held, summary.refused) == (4, 0, 1)
    kinds = session.scalars(select(Activity.event_type).order_by(Activity.id)).all()
    assert kinds == ["BUY", "DIVIDEND", "TRANSFER_IN", "INTEREST"]
    dividend = session.scalars(
        select(IncomeDetail).where(IncomeDetail.event_type == "DIVIDEND")
    ).one()
    assert (dividend.currency, dividend.net_amount, dividend.gross_amount) == (
        "CAD",
        D("3.10"),
        None,
    )
    assert (dividend.withholding_tax_amount, dividend.fx_rate_to_cad) == (None, D(1))
    interest = session.scalars(
        select(IncomeDetail).where(IncomeDetail.event_type == "INTEREST")
    ).one()
    assert (interest.amount, session.get_one(Activity, interest.activity_id).symbol_id) == (
        D("0.42"),
        None,
    )
    transfer = session.scalars(select(TransferDetail)).one()
    assert (transfer.quantity, transfer.transferred_basis_amount) == (D(4), None)
    held = positions(session, TODAY, pairs=[(account, "BRCH_CAD")])[account, "BRCH_CAD"]
    assert (held.position.quantity, held.position.cost_basis) == (D(14), None)
    assert held.position.unknown == Unknown(Cause.AMOUNT, "2026-01-22", Kind.TRANSFER_IN)
    assert outcomes(session)[-1] == ("refused", "This kind of row is not imported.")


def test_a_row_that_equals_a_manual_dividend_becomes_it(
    session: Session, demo: DemoProvider, account: int
) -> None:
    entered = add_income(
        session, account, "BRCH_CAD", "DIVIDEND", DAY, currency="CAD", net_amount="3.10"
    )

    summary = bring(session, demo, account, [feed_row("DIVIDEND", DAY, amount="3.10")])

    assert (summary.added, summary.merged) == (0, 1)
    assert [row.activity_id for row in stored(session)] == [entered]


def test_a_deleted_trade_seen_again_stays_deleted(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [buy_row(DAY, "10", "5"), buy_row("2026-02-03", "1", "5")]
    bring(session, demo, account, rows)
    [(deleted, _), _] = trades(session)
    void(session, [deleted.id], ["BUY"], datetime.now(UTC))

    again = bring(session, demo, account, [*rows, buy_row("2026-02-04", "2", "5")])

    assert (again.added, again.known, again.held) == (1, 2, 0)
    assert [activity.effective_date for activity, _ in trades(session)] == [
        "2026-02-03",
        "2026-02-04",
    ]
    assert quantity(session, account) == D(3)


def test_an_unresolved_symbol_holds_only_its_rows_and_mapping_commits_them(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [
        buy_row("2026-01-05", "10", "5"),
        buy_row("2026-01-06", "7", "63", symbol="BIRCH"),
        feed_row("DIVIDEND", "2026-01-20", "BIRCH", amount="1.50"),
        sell_row("2026-01-21", "2", "64", symbol="BIRCH"),
    ]

    summary = bring(session, demo, account, rows)

    assert (summary.added, summary.held) == (1, 3)
    assert outcomes(session)[1:] == [("held", "symbol")] * 3
    assert [row.symbol_id for row in stored(session)] == ["BRCH_CAD", None, None, None]
    assert quantity(session, account) == D(10)

    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")
    settled = settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    assert (settled.added, settled.merged, settled.held) == (3, 0, 0)
    assert {row.outcome for row in stored(session)} == {"committed"}
    assert {row.symbol_id for row in stored(session)} == {"BRCH_CAD"}
    assert quantity(session, account) == D(15)
    assert len(session.scalars(select(ImportRun)).all()) == 1


def test_mapping_a_symbol_can_leave_a_row_held_for_another_reason(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "7", "60")
    bring(session, demo, account, [buy_row(DAY, "7", "63", symbol="BIRCH")])
    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")

    settled = settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    assert (settled.added, settled.held) == (0, 1)
    assert outcomes(session) == [("held", "conflict")]
    assert quantity(session, account) is None


@pytest.mark.parametrize("bought", ["1", "10"])
def test_mapping_after_an_import_records_what_mapping_before_it_would(
    session: Session, demo: DemoProvider, account: int, bought: str
) -> None:
    """Two buys of one day under two names of one instrument are two trades, alike or not."""
    rows = [buy_row(DAY, "10", "5", symbol="BIRCH"), buy_row(DAY, bought, "5")]
    bring(session, demo, account, rows)
    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")

    settled = settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    assert (settled.added, settled.held) == (1, 0)
    assert quantity(session, account) == D(10) + D(bought)


def test_a_row_of_a_later_import_is_still_a_correction_once_mapped(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "1", "5")])
    bring(session, demo, account, [buy_row(DAY, "10", "5", symbol="BIRCH")])
    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")

    settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    assert outcomes(session)[1] == ("held", "correction")


def test_a_day_goes_in_file_order_when_one_of_its_rows_is_recorded_late(
    session: Session, demo: DemoProvider, account: int
) -> None:
    before = buy_row("2026-01-05", "10", "1")
    bring(
        session,
        demo,
        account,
        [before, buy_row(DAY, "10", "5", symbol="BIRCH"), sell_row(DAY, "5", "6")],
    )
    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")
    settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    position = positions(session, TODAY)[account, "BRCH_CAD"].position
    assert (position.quantity, position.cost_basis) == (D(15), D(45))


def test_a_day_goes_in_file_order_when_its_sale_was_typed_first(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.SELL, DAY, "5", "6")

    summary = bring(session, demo, account, [buy_row(DAY, "10", "5"), sell_row(DAY, "5", "6")])

    position = positions(session, TODAY)[account, "BRCH_CAD"].position
    assert (summary.added, summary.merged) == (1, 1)
    assert (position.quantity, position.cost_basis) == (D(5), D(25))


def test_a_typed_entry_no_file_has_keeps_its_place_among_imported_ones(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_transfer(session, account, "BRCH_CAD", TransferType.TRANSFER_IN, DAY, "2", "20", "CAD")

    bring(session, demo, account, [sell_row(DAY, "1", "12"), buy_row(DAY, "9", "1")])

    [sale] = [a.id for a, _ in trades(session) if a.event_type == "SELL"]
    position = positions(session, TODAY)[account, "BRCH_CAD"].position
    assert position.realized == {str(sale): D(2)}


def test_a_ticker_in_both_currencies_books_by_the_rows_currency(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_usd_cad(session, DAY, "1.40")
    add_usd_cad(session, "2026-02-03", "1.41")

    bring(
        session,
        demo,
        account,
        [
            buy_row(DAY, "10", "66", currency="CAD", symbol="MAPL"),
            buy_row(DAY, "5", "48", currency="USD", symbol="MAPL"),
        ],
    )

    assert [(a.symbol_id, d.fx_rate_to_cad) for a, d in trades(session)] == [
        ("MAPL_CAD", D(1)),
        ("MAPL_USD", D("1.40")),
    ]


def test_a_ticker_only_in_the_other_currency_is_held_not_booked_there(
    session: Session, demo: DemoProvider, account: int
) -> None:
    summary = bring(
        session, demo, account, [buy_row(DAY, "10", "30", currency="CAD", symbol="OAKU")]
    )

    assert (summary.added, summary.held) == (0, 1)
    assert outcomes(session) == [("held", "symbol")]
    assert trades(session) == []
    assert session.get(Instrument, "OAKU_CAD") is None


def test_a_new_ticker_is_tracked_from_its_listing_once_for_all_its_rows(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [
        buy_row("2026-01-05", "10", "20", symbol="SPRC"),
        buy_row(DAY, "5", "21", symbol="SPRC"),
    ]

    with patch.object(demo, "lookup", wraps=demo.lookup) as lookup:
        summary = bring(session, demo, account, rows)

    assert (summary.added, lookup.call_count) == (2, 1)
    assert session.get_one(Instrument, "SPRC_CAD").display_name == "Spruce Energy Income Fund"


def test_an_unrecognised_side_is_refused_and_makes_the_quantity_unknown(
    session: Session, demo: DemoProvider, account: int
) -> None:
    header = (
        "transaction_date,activity_type,activity_sub_type,symbol,currency,quantity,unit_price,"
        "commission,net_cash_amount"
    )
    rows = WealthsimpleCsv().parse(
        "\n".join(
            [
                header,
                "2026-01-05,Trade,BUY,BRCH,CAD,10,5,1,-51",
                "2026-02-02,Trade,CANCEL,BRCH,CAD,-10,5,0,50",
            ]
        )
    )

    summary = bring(session, demo, account, rows, source=WealthsimpleCsv.key)

    assert (summary.added, summary.refused) == (1, 1)
    assert [activity.event_type for activity, _ in trades(session)] == ["BUY"]
    refused = stored(session)[1]
    assert (refused.outcome, refused.reason) == (
        "refused",
        "This trade is neither a BUY nor a SELL.",
    )
    assert (refused.symbol_id, refused.moves_shares) == ("BRCH_CAD", True)
    before = positions(session, "2026-02-01", pairs=[(account, "BRCH_CAD")])[account, "BRCH_CAD"]
    after = positions(session, DAY, pairs=[(account, "BRCH_CAD")])[account, "BRCH_CAD"]
    assert before.position.quantity == D(10)
    assert (after.position.quantity, after.unknown) == (None, Unknown(Cause.HELD, DAY))


def test_a_refused_row_marks_a_position_only_once_its_symbol_is_known(
    session: Session, demo: DemoProvider, account: int
) -> None:
    moved = feed_row(None, DAY, "BIRCH", quantity="5", moves_shares=True)
    cash = feed_row(None, DAY, "BRCH", amount="-3")

    bring(session, demo, account, [moved, cash, buy_row(DAY, "1", "60", symbol="BIRCH")])

    assert [row.symbol_id for row in stored(session)] == [None, None, None]
    assert positions(session, TODAY) == {}

    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")
    settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    assert [row.symbol_id for row in stored(session)] == ["BRCH_CAD", None, "BRCH_CAD"]
    assert quantity(session, account) is None


def test_a_refused_share_moving_row_makes_a_position_of_its_own(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [feed_row(None, DAY, "BRCH", quantity="5", moves_shares=True)])

    held = positions(session, TODAY)[account, "BRCH_CAD"]

    assert (held.position.quantity, held.unknown) == (None, Unknown(Cause.HELD, DAY))


@pytest.mark.parametrize(
    ("row", "why"),
    [
        (feed_row("BUY", DAY, quantity="0", price="5", amount="0"), "It needs a quantity."),
        (feed_row("BUY", DAY, price="5", amount="-50"), "It needs a quantity."),
        (
            feed_row("BUY", DAY, quantity="-10", price="5", amount="50"),
            "Its quantity runs against its type, as a cancellation's does.",
        ),
        (
            feed_row("SELL", DAY, quantity="10", price="5", amount="50"),
            "Its quantity runs against its type, as a cancellation's does.",
        ),
        (
            feed_row("BUY", DAY, quantity="10", price="5", amount="50"),
            "Its cash runs against its type, as a cancellation's does.",
        ),
        (
            feed_row("BUY", DAY, quantity="10", price="-5", amount="-50"),
            "Its price or fee is negative.",
        ),
        (feed_row("BUY", DAY, quantity="10"), "It has neither a price nor a total."),
        (
            feed_row("BUY", DAY, quantity="10", price="5", currency="GBP"),
            "Only USD and CAD are tracked.",
        ),
        (
            feed_row("BUY", DAY, quantity="10", price="5", currency=None),
            "Only USD and CAD are tracked.",
        ),
        (
            feed_row("STOCK_DIVIDEND", DAY, quantity="2", currency=None),
            "Only USD and CAD are tracked.",
        ),
        (
            feed_row("STOCK_DIVIDEND", DAY, quantity="2", currency="EUR"),
            "Only USD and CAD are tracked.",
        ),
        (feed_row("DIVIDEND", DAY, amount="3", priced_in="EUR"), "Only USD and CAD are tracked."),
        (
            feed_row("BUY", DAY, quantity="10", price="5", amount="-50", priced_in="USD"),
            "Its amounts are in another currency than its security's.",
        ),
        (feed_row("BUY", "2026-03-11", quantity="10", price="5"), "It is dated after today."),
        (feed_row("BUY", DAY, None, quantity="10", price="5"), "It names no security."),
        (
            feed_row("TRANSFER_OUT", DAY, quantity="4"),
            "Its quantity runs against its type, as a cancellation's does.",
        ),
        (
            feed_row("DIVIDEND", DAY, amount="-3.10"),
            "It pays nothing or takes cash back, as a reversal does.",
        ),
        (feed_row("DIVIDEND", DAY, None, amount="3.10"), "It names no security."),
        (
            feed_row("STOCK_DIVIDEND", DAY, quantity="-1"),
            "Its quantity runs against its type, as a cancellation's does.",
        ),
    ],
)
def test_a_row_that_cannot_be_recorded_is_refused_with_its_reason(
    session: Session, demo: DemoProvider, account: int, row, why: str
) -> None:
    summary = bring(session, demo, account, [row])

    assert (summary.added, summary.refused) == (0, 1)
    [kept] = stored(session)
    assert (kept.outcome, kept.reason, kept.event_type) == ("refused", why, row.event_type)
    assert session.scalars(select(Activity)).all() == []


def test_a_refused_trade_makes_the_quantity_unknown_and_a_refused_dividend_does_not(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row("2026-01-05", "10", "5")])

    bring(session, demo, account, [feed_row("DIVIDEND", DAY, amount="-3.10")])
    assert quantity(session, account) == D(10)

    bring(session, demo, account, [feed_row("SELL", DAY, quantity="4", price="6", amount="24")])
    assert quantity(session, account) is None


def test_a_sell_may_report_that_it_cost_more_than_it_brought(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(
        session,
        demo,
        account,
        [
            buy_row("2026-01-05", "10", "5"),
            feed_row("SELL", DAY, quantity="-1", price="1", amount="-4", fee="5"),
        ],
    )

    assert trades(session)[1][1].net_proceeds == D(-4)


def test_a_usd_row_takes_the_close_and_never_the_rate_it_reports(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_usd_cad(session, DAY, "1.50")
    add_usd_cad(session, "2026-02-03", "1.51")
    rows = [
        buy_row(DAY, "10", "5", "1", currency="USD", symbol="OAKU", fx_rate=D("1.25")),
        buy_row(DAY, "10", "5", "1", fx_rate=D("1.25")),
        feed_row("DIVIDEND", DAY, "OAKU", amount="2.00", currency="USD"),
    ]

    with patch.object(demo, "fx_rates", side_effect=ConnectionError) as fx_rates:
        bring(session, demo, account, rows)

    fx_rates.assert_not_called()
    assert [(d.fx_rate_to_cad, d.fx_rate_source) for _, d in trades(session)] == [
        (D("1.50"), "market"),
        (D(1), "market"),
    ]
    dividend = session.scalars(select(IncomeDetail)).one()
    assert (dividend.fx_rate_to_cad, dividend.fx_rate_source) == (D("1.50"), "market")
    assert {row.fx_rate for row in stored(session)} == {D("1.25"), None}


def test_closes_are_fetched_once_for_all_the_rows(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [
        buy_row(day, "1", "5", currency="USD", symbol="OAKU")
        for day in ("2026-01-05", "2026-01-06", DAY)
    ]

    with patch.object(demo, "fx_rates", wraps=demo.fx_rates) as fx_rates:
        bring(session, demo, account, rows)

    assert fx_rates.call_count == 1
    assert all(detail.fx_rate_to_cad is not None for _, detail in trades(session))


def test_without_a_close_the_rate_stays_unknown_and_the_row_still_commits(
    session: Session, demo: DemoProvider, account: int
) -> None:
    with patch.object(demo, "fx_rates", return_value=[]):
        summary = bring(
            session, demo, account, [buy_row(DAY, "10", "5", currency="USD", symbol="OAKU")]
        )

    assert (summary.added, summary.refused) == (1, 0)
    [(_, detail)] = trades(session)
    assert (detail.fx_rate_to_cad, detail.fx_rate_source) == (None, None)
    assert session.scalars(select(FxRate)).all() == []
    assert quantity(session, account, "OAKU_USD") == D(10)


def test_the_same_row_under_another_of_the_sources_accounts_is_never_taken_as_seen(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "1", "61.25", account="WS-A")])

    other = bring(session, demo, account, [buy_row(DAY, "1", "61.25", account="WS-B")])
    again = bring(session, demo, account, [buy_row(DAY, "1", "61.25", account="WS-B")])

    assert (other.added, other.known, other.held, again.known) == (0, 0, 1, 1)
    assert outcomes(session) == [("committed", None), ("held", "multiplicity")]


def test_two_of_the_sources_accounts_in_one_batch_are_two_trades(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [
        buy_row(DAY, "1", "61.25", account="WS-A"),
        buy_row(DAY, "1", "61.25", account="WS-B"),
    ]

    summary = bring(session, demo, account, rows)
    again = bring(session, demo, account, rows[::-1])

    assert (summary.added, again.known) == (2, 2)
    assert [row.ordinal for row in stored(session)] == [0, 0]


def test_a_row_dated_after_today_is_recorded_once_its_date_has_come(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [buy_row("2026-03-11", "1", "5")]

    early = bring(session, demo, account, rows, today="2026-03-10")
    still = bring(session, demo, account, rows, today="2026-03-10")
    later = bring(session, demo, account, rows, today="2026-03-12")
    again = bring(session, demo, account, rows, today="2026-03-12")

    assert (early.refused, still.refused, still.known) == (1, 1, 0)
    assert (later.added, later.refused, later.known) == (1, 0, 0)
    assert (again.added, again.known) == (0, 1)
    assert outcomes(session) == [("committed", None)]
    assert len(session.scalars(select(ImportRun)).all()) == 1
    held = positions(session, "2026-03-12", pairs=[(account, "BRCH_CAD")])[account, "BRCH_CAD"]
    assert (held.position.quantity, held.unknown) == (D(1), None)


def test_a_row_the_adapter_refused_is_recorded_once_the_adapter_can_read_it(
    session: Session, demo: DemoProvider, account: int
) -> None:
    refused = [feed_row(None, DAY, quantity="3", raw_type="Transfer", moves_shares=True)]
    learned = [feed_row("TRANSFER_IN", DAY, quantity="3", raw_type="Transfer")]
    bring(session, demo, account, refused)

    still = bring(session, demo, account, refused)
    assert (still.known, still.refused) == (1, 0)
    assert quantity(session, account) is None

    later = bring(session, demo, account, learned)
    again = bring(session, demo, account, learned)

    assert (later.added, later.known, again.added, again.known) == (1, 0, 0, 1)
    assert outcomes(session) == [("committed", None)]
    assert quantity(session, account) == D(3)


def test_a_share_moving_row_with_no_date_makes_the_quantity_unknown_from_the_start(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row("2026-01-05", "10", "5")])

    bring(session, demo, account, [feed_row(None, None, quantity="5", moves_shares=True)])

    held = positions(session, "2026-01-05", pairs=[(account, "BRCH_CAD")])[account, "BRCH_CAD"]
    assert (held.position.quantity, held.unknown) == (None, Unknown(Cause.HELD, "0001-01-01"))


def test_a_stock_dividend_adds_its_shares(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [buy_row("2026-01-05", "10", "5"), feed_row("STOCK_DIVIDEND", DAY, quantity="2")]

    summary = bring(session, demo, account, rows)

    assert (summary.added, summary.refused) == (2, 0)
    detail = session.scalars(select(IncomeDetail)).one()
    assert (detail.quantity, detail.currency, detail.fx_rate_to_cad) == (D(2), None, None)
    assert quantity(session, account) == D(12)


def test_income_may_be_paid_in_another_currency_than_its_security(
    session: Session, demo: DemoProvider, account: int
) -> None:
    paid = feed_row("DIVIDEND", DAY, "OAKU", amount="4.20", currency="USD", priced_in="CAD")

    summary = bring(session, demo, account, [paid])

    assert summary.added == 1
    activity = session.scalars(select(Activity)).one()
    detail = session.get_one(IncomeDetail, activity.id)
    assert (activity.symbol_id, detail.currency, detail.net_amount) == (
        "OAKU_USD",
        "CAD",
        D("4.20"),
    )
    assert (detail.fx_rate_to_cad, stored(session)[0].priced_in) == (D(1), "CAD")


def test_a_row_that_records_nothing_marks_its_position_once_its_ticker_is_tracked(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [feed_row(None, DAY, "SPRC", quantity="5", moves_shares=True)])
    assert positions(session, TODAY) == {}

    bring(session, demo, account, [buy_row("2026-02-03", "10", "20", symbol="SPRC")])

    assert quantity(session, account, "SPRC_CAD") is None


def test_a_provider_with_no_closes_is_asked_once_for_all_the_rows(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [
        buy_row(f"2026-02-{day:02}", "1", "5", currency="USD", symbol="OAKU")
        for day in range(1, 21)
    ]

    with patch.object(demo, "fx_rates", return_value=[]) as fx_rates:
        summary = bring(session, demo, account, rows)

    assert (summary.added, fx_rates.call_count) == (20, 1)


def test_a_cancelled_buy_is_refused_and_a_costly_sale_keeps_its_loss(
    session: Session, demo: DemoProvider, account: int
) -> None:
    header = (
        "transaction_date,activity_type,activity_sub_type,symbol,currency,quantity,unit_price,"
        "commission,net_cash_amount"
    )
    rows = WealthsimpleCsv().parse(
        "\n".join(
            [
                header,
                "2026-01-05,Trade,BUY,BRCH,CAD,10,5,0,-50",
                "2026-01-06,Trade,SELL,BRCH,CAD,-5,1.00,9.99,-4.99",
                "2026-01-07,Trade,BUY,BRCH,CAD,-5,61.25,0,306.25",
            ]
        )
    )

    summary = bring(session, demo, account, rows, source=WealthsimpleCsv.key)

    assert (summary.added, summary.refused) == (2, 1)
    assert trades(session)[1][1].net_proceeds == D("-4.99")
    assert outcomes(session)[2] == (
        "refused",
        "Its quantity runs against its type, as a cancellation's does.",
    )
    assert quantity(session, account) is None


@pytest.mark.parametrize("kind", [None, "BUY"])
def test_an_unrecorded_row_marks_its_position_once_its_ticker_is_tracked_by_hand(
    session: Session, demo: DemoProvider, account: int, kind: str | None
) -> None:
    row = feed_row(kind, DAY, "GONE", quantity="5", price="1", amount="-5", moves_shares=True)
    bring(session, demo, account, [row])

    add_instruments(session, "GONE_CAD")
    add_trade(session, account, "GONE_CAD", Side.BUY, DAY, "10", "5")

    assert quantity(session, account, "GONE_CAD") is None
    position = positions(session, TODAY, account_ids=[account])[account, "GONE_CAD"]
    assert position.unknown == Unknown(Cause.HELD, DAY)


def test_mapping_a_symbol_again_moves_its_unrecorded_rows_to_the_new_instrument(
    session: Session, demo: DemoProvider, account: int
) -> None:
    refused = feed_row(None, DAY, "BIRCH", quantity="5", moves_shares=True)
    bring(session, demo, account, [refused, buy_row(DAY, "3", "5", symbol="BIRCH")])

    def means(symbol_id: str) -> None:
        save_mapping(session, FEED, "BIRCH", "CAD", symbol_id)
        settle_symbol(session, demo, FEED, "BIRCH", "CAD", TODAY, datetime.now(UTC))

    means("MAPL_CAD")
    assert quantity(session, account, "MAPL_CAD") is None
    void(session, None, ["BUY"], datetime.now(UTC))
    add_trade(session, account, "MAPL_CAD", Side.BUY, DAY, "2", "5")
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "3", "5")
    means("BRCH_CAD")

    assert quantity(session, account, "MAPL_CAD") == D(2)
    assert quantity(session, account, "BRCH_CAD") is None


def test_deleting_a_mapping_leaves_its_unrecorded_rows_on_their_position(
    session: Session, demo: DemoProvider, account: int
) -> None:
    save_mapping(session, FEED, "BIRCH", "CAD", "BRCH_CAD")
    bring(session, demo, account, [feed_row(None, DAY, "BIRCH", quantity="5", moves_shares=True)])

    delete_mapping(session, FEED, "BIRCH", "CAD")

    assert quantity(session, account) is None


def test_a_row_that_could_not_be_read_is_recorded_once_its_export_is_fixed(
    session: Session, demo: DemoProvider, account: int
) -> None:
    named = {"source_id": "T1", "stable_id": True}
    unread = feed_row(None, DAY, quantity="10", price="5", moves_shares=True, **named)
    fixed = buy_row(DAY, "10", "5", "1", **named)
    bring(session, demo, account, [unread])
    assert quantity(session, account) is None

    summary = bring(session, demo, account, [fixed])

    assert (summary.added, summary.held) == (1, 0)
    assert quantity(session, account) == D(10)
    assert outcomes(session) == [
        ("refused", "A later export states this row in full."),
        ("committed", None),
    ]
    for old in (unread, fixed):
        assert bring(session, demo, account, [old]).known == 1
    assert quantity(session, account) == D(10)


def test_a_row_read_only_after_its_fixed_version_was_recorded_is_a_correction(
    session: Session, demo: DemoProvider, account: int
) -> None:
    named = {"source_id": "T1", "stable_id": True}
    first = buy_row(DAY, "12", "5", **named)
    unread = replace(first, event_type=None, refusal="Not read.", moves_shares=True)
    bring(session, demo, account, [unread])
    bring(session, demo, account, [buy_row(DAY, "10", "5", **named)])

    bring(session, demo, account, [first])

    assert outcomes(session) == [("held", "correction"), ("committed", None)]
    assert quantity(session, account) is None


def test_a_change_after_a_row_was_fixed_is_still_a_correction(
    session: Session, demo: DemoProvider, account: int
) -> None:
    named = {"source_id": "T1", "stable_id": True}
    bring(session, demo, account, [feed_row(None, DAY, quantity="10", moves_shares=True, **named)])
    bring(session, demo, account, [buy_row(DAY, "10", "5", **named)])

    bring(session, demo, account, [buy_row(DAY, "12", "5", **named)])

    assert outcomes(session)[2] == ("held", "correction")
    assert quantity(session, account) is None


def test_a_recorded_row_its_source_later_states_unreadably_makes_the_quantity_unknown(
    session: Session, demo: DemoProvider, account: int
) -> None:
    named = {"source_id": "T1", "stable_id": True}
    bring(session, demo, account, [buy_row(DAY, "10", "5", **named)])

    bring(session, demo, account, [feed_row(None, DAY, quantity="-10", moves_shares=True, **named)])

    assert quantity(session, account) is None


def test_different_refused_rows_of_one_day_are_both_kept(
    session: Session, demo: DemoProvider, account: int
) -> None:
    header = (
        "transaction_date,activity_type,activity_sub_type,symbol,currency,quantity,unit_price,"
        "commission,net_cash_amount\n"
    )
    for line in ("10,5,1,-51", "99,7,1,-694"):
        rows = WealthsimpleCsv().parse(f"{header}{DAY},Trade,SHORT,BRCH,CAD,{line}")
        assert bring(session, demo, account, rows).refused == 1

    assert [row.quantity for row in stored(session)] == [D(10), D(99)]


def test_an_fx_outage_stores_nothing_but_a_provider_with_no_close_does(
    session: Session, demo: DemoProvider, account: int
) -> None:
    row = buy_row(DAY, "10", "5", currency="USD", symbol="OAKU")

    with patch.object(demo, "fx_rates", side_effect=ConnectionError), pytest.raises(ProviderFailed):
        bring(session, demo, account, [row])

    assert stored(session) == []
    with patch.object(demo, "fx_rates", return_value=[]):
        assert bring(session, demo, account, [row]).added == 1


def test_a_dividend_with_its_tax_stated_is_recorded_before_tax(
    session: Session, demo: DemoProvider, account: int
) -> None:
    taxed = feed_row("DIVIDEND", DAY, amount="8", tax=D("1.20"))
    bring(session, demo, account, [taxed, feed_row("INTEREST", DAY, None, amount="2", tax=D("1"))])

    paid, interest = session.scalars(select(IncomeDetail).order_by(IncomeDetail.activity_id))
    assert (paid.gross_amount, paid.net_amount) == (D(8), None)
    assert (paid.withholding_tax_amount, paid.withholding_tax_currency) == (D("1.20"), "CAD")
    assert (interest.amount, interest.withholding_tax_amount) == (D(2), D(1))
    assert [row.tax for row in stored(session)] == [D("1.20"), D(1)]


def test_a_tax_first_stated_by_a_later_export_is_held_as_a_correction(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [feed_row("DIVIDEND", DAY, amount="8")])

    summary = bring(session, demo, account, [feed_row("DIVIDEND", DAY, amount="8", tax=D("1.20"))])

    assert (summary.added, summary.held) == (0, 1)
    assert outcomes(session)[1] == ("held", "correction")
