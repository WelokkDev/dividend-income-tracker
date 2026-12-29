from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.accounting.positions import Side, TransferType
from app.activity.positions import positions
from app.activity.writer import void
from app.adapters.brokers.base import Row
from app.adapters.market.demo import DemoProvider
from app.errors import Refused
from app.models import Activity, SourceRow, TradeDetail
from tests.helpers import (
    TODAY,
    add_account,
    add_income,
    add_instruments,
    add_trade,
    add_transfer,
    bring,
    buy_row,
    feed_row,
    sell_row,
)

D = Decimal
DAY = "2026-02-02"
OTHER = "another_feed"


@pytest.fixture
def account(session: Session) -> int:
    add_instruments(session, "BRCH_CAD")
    return add_account(session)


def outcomes(session: Session) -> list[tuple[str, str | None, int | None]]:
    rows = session.scalars(select(SourceRow).order_by(SourceRow.id))
    return [(row.outcome, row.reason, row.activity_id) for row in rows]


def active(session: Session) -> list[tuple[int, str, Decimal | None]]:
    rows = session.execute(
        select(Activity.id, Activity.source, TradeDetail.unit_price)
        .join(TradeDetail, TradeDetail.activity_id == Activity.id)
        .where(Activity.lifecycle_status == "active")
        .order_by(Activity.id)
    )
    return [(id_, source, price) for id_, source, price in rows]


def quantity(session: Session, account: int) -> Decimal | None:
    return positions(session, TODAY, pairs=[(account, "BRCH_CAD")])[
        account, "BRCH_CAD"
    ].position.quantity


def stable(row: Row, source_id: str) -> Row:
    return Row(**{**vars(row), "source_id": source_id, "stable_id": True})


def test_a_row_that_equals_a_manual_trade_becomes_it(
    session: Session, demo: DemoProvider, account: int
) -> None:
    entered = add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10.0", "5.00", "1")

    summary = bring(session, demo, account, [buy_row(DAY, "10", "5", "1.00")])

    assert (summary.added, summary.merged, summary.held) == (0, 1, 0)
    assert active(session) == [(entered, "manual", D(5))]
    assert outcomes(session) == [("committed", None, entered)]
    assert quantity(session, account) == D(10)


def test_a_manual_trade_is_matched_on_what_was_typed_not_its_derived_total(
    session: Session, demo: DemoProvider, account: int
) -> None:
    entered = add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "100.5", "12.3456")
    reported = feed_row("BUY", DAY, quantity="100.5", price="12.3456", amount="-1240.73", fee="0")

    summary = bring(session, demo, account, [reported])

    assert (summary.merged, summary.held) == (1, 0)
    assert session.get_one(TradeDetail, entered).total_cost == D("1240.7328")


@pytest.mark.parametrize(
    "row",
    [buy_row(DAY, "10", "5.01", "1"), buy_row(DAY, "11", "5", "1"), buy_row(DAY, "10", "5", "2")],
)
def test_a_row_that_disagrees_with_a_manual_trade_is_held_as_a_conflict(
    session: Session, demo: DemoProvider, account: int, row: Row
) -> None:
    entered = add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5", "1")

    summary = bring(session, demo, account, [row])
    again = bring(session, demo, account, [row])

    assert (summary.added, summary.held, again.known) == (0, 1, 1)
    assert active(session) == [(entered, "manual", D(5))]
    assert outcomes(session) == [("held", "conflict", None)]
    assert quantity(session, account) is None


def test_another_date_or_side_is_another_scope(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")

    summary = bring(
        session, demo, account, [buy_row("2026-02-03", "10", "6"), sell_row(DAY, "4", "6")]
    )

    assert (summary.added, summary.held) == (2, 0)


def test_a_deleted_manual_trade_is_not_there_to_match_or_to_conflict(
    session: Session, demo: DemoProvider, account: int
) -> None:
    entered = add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")
    void(session, [entered], ["BUY"], datetime.now(UTC))

    summary = bring(session, demo, account, [buy_row(DAY, "10", "6")])

    assert (summary.added, summary.held) == (1, 0)


def test_two_rows_pair_with_two_identical_manual_trades_in_order(
    session: Session, demo: DemoProvider, account: int
) -> None:
    """Entry refuses a second identical trade, so the twin is written directly."""
    first = add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")
    twin = Activity(
        account_id=account,
        symbol_id="BRCH_CAD",
        event_type="BUY",
        effective_date=DAY,
        same_day_order=1,
        lifecycle_status="active",
        source="manual",
        created_at=datetime.now(UTC),
    )
    session.add(twin)
    session.flush()
    session.add(
        TradeDetail(
            activity_id=twin.id,
            event_type="BUY",
            quantity=D(10),
            unit_price=D(5),
            commission=D(0),
            total_cost=D(50),
        )
    )
    session.flush()

    summary = bring(session, demo, account, [buy_row(DAY, "10", "5"), buy_row(DAY, "10", "5")])

    assert (summary.added, summary.merged) == (0, 2)
    assert [activity_id for _, _, activity_id in outcomes(session)] == [first, twin.id]


def test_unequal_counts_hold_the_whole_group(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")

    summary = bring(session, demo, account, [buy_row(DAY, "10", "5"), buy_row(DAY, "10", "5")])

    assert (summary.added, summary.merged, summary.held) == (0, 0, 2)
    assert outcomes(session) == [("held", "multiplicity", None)] * 2


def test_one_activity_is_claimed_once_by_each_source(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "10", "5")])
    [(recorded, _, _)] = active(session)

    from_other = bring(session, demo, account, [buy_row(DAY, "10", "5")], source=OTHER)
    again = bring(session, demo, account, [buy_row(DAY, "10", "5")], source=OTHER)
    third = bring(session, demo, account, [buy_row(DAY, "10", "5")], source="a_third")

    assert (from_other.merged, again.known, third.merged) == (1, 1, 1)
    assert active(session) == [(recorded, "import", D(5))]
    assert [activity_id for _, _, activity_id in outcomes(session)] == [recorded] * 3


def test_a_row_that_disagrees_with_another_source_is_a_conflict(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "10", "5")])

    summary = bring(session, demo, account, [buy_row(DAY, "10", "5.01")], source=OTHER)

    assert summary.held == 1
    assert outcomes(session)[1] == ("held", "conflict", None)


def test_a_later_different_row_where_its_source_already_reported_is_a_correction(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [buy_row(DAY, "10", "5"), buy_row(DAY, "3", "5.10")])

    later = bring(session, demo, account, [buy_row(DAY, "10", "5"), buy_row(DAY, "4", "5.20")])

    assert (later.added, later.known, later.held) == (0, 1, 1)
    assert outcomes(session)[2] == ("held", "correction", None)
    assert len(active(session)) == 2


def test_a_row_this_source_merged_with_a_manual_trade_then_contradicts_is_a_conflict(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")
    bring(session, demo, account, [buy_row(DAY, "10", "5")])

    later = bring(session, demo, account, [buy_row(DAY, "2", "5")])

    assert later.held == 1
    assert outcomes(session)[1] == ("held", "conflict", None)


def test_two_stable_ids_with_identical_facts_are_two_trades(
    session: Session, demo: DemoProvider, account: int
) -> None:
    summary = bring(
        session,
        demo,
        account,
        [stable(buy_row(DAY, "10", "5"), "T1"), stable(buy_row(DAY, "10", "5"), "T2")],
    )
    later = bring(session, demo, account, [stable(buy_row(DAY, "10", "5"), "T3")])

    assert (summary.added, later.added, later.held) == (2, 1, 0)
    assert quantity(session, account) == D(30)


def test_a_later_stable_row_is_new_where_every_trade_has_a_stable_id_from_its_source(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [stable(buy_row(DAY, "10", "5"), "T1")])

    later = bring(session, demo, account, [stable(buy_row(DAY, "4", "5.20"), "T2")])

    assert (later.added, later.held) == (1, 0)


def test_a_stable_id_with_new_content_is_held_and_the_trade_keeps_its_price(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [stable(buy_row(DAY, "10", "5"), "T1")])
    revised = stable(buy_row(DAY, "10", "5.50"), "T1")

    summary = bring(session, demo, account, [revised])
    again = bring(session, demo, account, [revised, stable(buy_row(DAY, "10", "5"), "T1")])

    assert (summary.added, summary.held, again.known, again.held) == (0, 1, 2, 0)
    assert [price for _, _, price in active(session)] == [D(5)]
    rows = session.scalars(select(SourceRow).order_by(SourceRow.id)).all()
    assert [(row.identity, row.ordinal, row.outcome, row.reason) for row in rows] == [
        ("id:T1", 0, "committed", None),
        ("id:T1", 1, "held", "correction"),
    ]
    assert quantity(session, account) is None


def test_one_stable_id_on_two_different_rows_of_a_batch_holds_both(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [stable(buy_row(DAY, "10", "5"), "T1"), stable(buy_row(DAY, "10", "5.50"), "T1")]

    summary = bring(session, demo, account, rows)

    assert (summary.added, summary.held) == (0, 2)
    assert outcomes(session) == [("held", "correction", None)] * 2


def test_one_stable_id_repeated_alike_in_a_batch_is_one_row(
    session: Session, demo: DemoProvider, account: int
) -> None:
    rows = [stable(buy_row(DAY, "10", "5"), "T1"), stable(buy_row(DAY, "10", "5"), "T1")]

    summary = bring(session, demo, account, rows)

    assert (summary.added, summary.known) == (1, 1)


def test_the_same_stable_id_in_two_accounts_is_two_rows(
    session: Session, demo: DemoProvider, account: int
) -> None:
    other = add_account(session, "RRSP", "Other")

    bring(session, demo, account, [stable(buy_row(DAY, "10", "5"), "T1")])
    summary = bring(session, demo, other, [stable(buy_row(DAY, "10", "5.50"), "T1")])

    assert (summary.added, summary.held) == (1, 0)


def test_an_id_that_is_not_declared_stable_never_identifies_a_row(
    session: Session, demo: DemoProvider, account: int
) -> None:
    first = Row(**{**vars(buy_row(DAY, "10", "5")), "source_id": "O-1"})
    second = Row(**{**vars(buy_row(DAY, "3", "5.10")), "source_id": "O-1"})

    summary = bring(session, demo, account, [first, second])

    assert (summary.added, summary.held) == (2, 0)
    rows = session.scalars(select(SourceRow).order_by(SourceRow.id)).all()
    assert [row.source_id for row in rows] == ["O-1", "O-1"]
    assert all(row.identity.startswith("fp:") for row in rows)


def test_a_stable_row_becomes_the_manual_trade_beside_its_own_sibling(
    session: Session, demo: DemoProvider, account: int
) -> None:
    bring(session, demo, account, [stable(buy_row(DAY, "10", "5"), "T1")])
    entered = add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "4", "5.20")

    summary = bring(session, demo, account, [stable(buy_row(DAY, "4", "5.20"), "T2")])

    assert (summary.added, summary.merged) == (0, 1)
    assert outcomes(session)[1] == ("committed", None, entered)


def test_a_stable_row_that_disagrees_with_a_manual_trade_is_a_conflict(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")

    summary = bring(session, demo, account, [stable(buy_row(DAY, "10", "5.50"), "T1")])

    assert summary.held == 1
    assert outcomes(session) == [("held", "conflict", None)]


def test_a_manual_trade_equal_to_an_imported_one_is_refused(
    session: Session, demo: DemoProvider, account: int
) -> None:
    reported = feed_row("BUY", DAY, quantity="100.5", price="12.3456", amount="-1240.73", fee="0")
    bring(session, demo, account, [buy_row(DAY, "10", "5"), reported])

    with pytest.raises(Refused):
        add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")
    with pytest.raises(Refused):
        add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "100.5", "12.3456")

    assert quantity(session, account) == D("110.5")


def test_income_that_disagrees_with_a_manual_entry_is_held_without_touching_the_position(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, "2026-01-05", "10", "5")
    add_income(session, account, "BRCH_CAD", "DIVIDEND", DAY, currency="CAD", gross_amount="3.65")

    summary = bring(session, demo, account, [feed_row("DIVIDEND", DAY, amount="3.10")])

    assert summary.held == 1
    assert outcomes(session) == [("held", "conflict", None)]
    assert quantity(session, account) == D(10)


@pytest.mark.parametrize("order", [("T1", "T2"), ("T2", "T1")])
def test_a_new_fill_is_recorded_beside_one_that_is_a_manual_trade(
    session: Session, demo: DemoProvider, account: int, order: tuple[str, str]
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")
    fills = {
        "T1": stable(buy_row(DAY, "10", "5"), "T1"),
        "T2": stable(buy_row(DAY, "4", "5.20"), "T2"),
    }

    summary = bring(session, demo, account, [fills[name] for name in order])

    assert (summary.merged, summary.added, summary.held) == (1, 1, 0)
    assert quantity(session, account) == D(14)


def test_fills_beside_an_ambiguous_match_stay_held(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_trade(session, account, "BRCH_CAD", Side.BUY, DAY, "10", "5")
    twins = [stable(buy_row(DAY, "10", "5"), name) for name in ("T1", "T2")]

    summary = bring(session, demo, account, [*twins, stable(buy_row(DAY, "4", "5.20"), "T3")])

    assert (summary.merged, summary.added, summary.held) == (0, 0, 3)


def test_a_row_is_the_manual_transfer_that_states_more_than_it(
    session: Session, demo: DemoProvider, account: int
) -> None:
    transfer = add_transfer(
        session, account, "BRCH_CAD", TransferType.TRANSFER_IN, DAY, "25", "1000", "CAD"
    )

    summary = bring(session, demo, account, [feed_row("TRANSFER_IN", DAY, quantity="25")])

    assert (summary.merged, summary.held) == (1, 0)
    assert outcomes(session) == [("committed", None, transfer)]
    position = positions(session, TODAY)[account, "BRCH_CAD"].position
    assert (position.quantity, position.cost_basis) == (D(25), D(1000))


def test_a_row_is_the_manual_dividend_that_states_its_tax_too(
    session: Session, demo: DemoProvider, account: int
) -> None:
    dividend = add_income(
        session,
        account,
        "BRCH_CAD",
        "DIVIDEND",
        DAY,
        currency="CAD",
        gross_amount="10",
        net_amount="8.50",
        withholding_tax_amount="1.50",
        withholding_tax_currency="CAD",
    )

    bring(session, demo, account, [feed_row("DIVIDEND", DAY, amount="8.50")])

    assert outcomes(session) == [("committed", None, dividend)]


NET = {"net_amount": "8.50"}
GROSS_AND_TAX = {
    "gross_amount": "10",
    "withholding_tax_amount": "1.50",
    "withholding_tax_currency": "CAD",
}
NET_ROW = feed_row("DIVIDEND", DAY, amount="8.50")
GROSS_AND_TAX_ROW = feed_row("DIVIDEND", DAY, amount="10", tax=D("1.50"))


@pytest.mark.parametrize(("typed", "row"), [(GROSS_AND_TAX, NET_ROW), (NET, GROSS_AND_TAX_ROW)])
def test_a_dividend_stated_as_its_net_or_as_gross_and_tax_is_one_dividend(
    session: Session, demo: DemoProvider, account: int, typed: dict[str, str], row: Row
) -> None:
    dividend = (session, account, "BRCH_CAD", "DIVIDEND", DAY)
    entered = add_income(*dividend, currency="CAD", **typed)

    assert bring(session, demo, account, [row]).merged == 1
    assert outcomes(session) == [("committed", None, entered)]

    other = add_account(session, "Margin", "Other")
    bring(session, demo, other, [row])
    with pytest.raises(Refused, match="It was imported"):
        add_income(session, other, "BRCH_CAD", "DIVIDEND", DAY, currency="CAD", **typed)


@pytest.mark.parametrize(
    "typed",
    [
        {**GROSS_AND_TAX, "withholding_tax_amount": "1"},
        {**GROSS_AND_TAX, "withholding_tax_currency": "USD"},
        {"gross_amount": "8.50"},
    ],
)
def test_a_dividend_whose_net_differs_or_is_unknown_still_conflicts(
    session: Session, demo: DemoProvider, account: int, typed: dict[str, str]
) -> None:
    add_income(session, account, "BRCH_CAD", "DIVIDEND", DAY, currency="CAD", **typed)

    bring(session, demo, account, [NET_ROW])

    assert outcomes(session) == [("held", "conflict", None)]


def test_a_transfer_of_another_size_still_conflicts(
    session: Session, demo: DemoProvider, account: int
) -> None:
    add_transfer(session, account, "BRCH_CAD", TransferType.TRANSFER_IN, DAY, "25", "1000", "CAD")

    bring(session, demo, account, [feed_row("TRANSFER_IN", DAY, quantity="20")])

    assert outcomes(session) == [("held", "conflict", None)]


def test_entering_an_imported_transfer_with_its_basis_is_refused_until_it_is_deleted(
    session: Session, demo: DemoProvider, account: int
) -> None:
    row = feed_row("TRANSFER_IN", DAY, quantity="25")
    bring(session, demo, account, [row])
    enter = (session, account, "BRCH_CAD", TransferType.TRANSFER_IN, DAY, "25", "1000", "CAD")

    with pytest.raises(Refused, match="It was imported"):
        add_transfer(*enter)
    void(session, None, ["TRANSFER_IN"], datetime.now(UTC))
    add_transfer(*enter)
    again = bring(session, demo, account, [row])

    assert (again.known, again.added) == (1, 0)
    assert quantity(session, account) == D(25)


def test_two_manual_transfers_that_differ_only_in_their_basis_are_two(
    session: Session, account: int
) -> None:
    add_transfer(session, account, "BRCH_CAD", TransferType.TRANSFER_IN, DAY, "25")
    add_transfer(session, account, "BRCH_CAD", TransferType.TRANSFER_IN, DAY, "25", "1000", "CAD")

    assert quantity(session, account) == D(50)
