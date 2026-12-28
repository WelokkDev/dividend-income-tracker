from decimal import Decimal
from pathlib import Path

import pytest

from app.accounting.income import IncomeType
from app.accounting.positions import Side, TransferType
from app.adapters.brokers import FILE_ADAPTERS
from app.adapters.brokers.base import MissingColumns, Row, Unreadable
from app.adapters.brokers.wealthsimple_csv import WealthsimpleCsv

FIXTURES = Path(__file__).parent / "fixtures"
WS_HEADER = (
    "transaction_date,account_id,activity_type,activity_sub_type,symbol,currency,quantity,"
    "unit_price,commission,net_cash_amount"
)
NOT_NUMBERS = ["NaN", "inf", "-Infinity", "1e999", "1,000", "ten"]


def wealthsimple(*lines: str, header: str = WS_HEADER) -> list[Row]:
    return WealthsimpleCsv().parse("\n".join([header, *lines]))


def with_cell(line: str, column: int, cell: str) -> str:
    cells = line.split(",")
    cells[column] = f'"{cell}"'
    return ",".join(cells)


def economics(row: Row) -> tuple[object, ...]:
    return row.event_type, row.quantity, row.price, row.fee, row.amount


def test_the_adapters_are_registered_by_key() -> None:
    assert {key: adapter.name for key, adapter in FILE_ADAPTERS.items()} == {
        "wealthsimple_csv": "Wealthsimple",
    }


@pytest.mark.parametrize("cells", ["10,5", "40,61.25,0,-2,450.00"])
def test_a_row_with_too_few_or_too_many_cells_is_refused(cells: str) -> None:
    good, broken = wealthsimple(
        "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51", f"2024-01-02,A1,Trade,BUY,XYZ,CAD,{cells}"
    )

    assert good.refusal is None
    assert broken.refusal == "It has more or fewer cells than the header."
    assert broken.moves_shares


@pytest.mark.parametrize("day", ["01/02/2024", "16/01/2024", "02.01.2024", ""])
def test_a_file_with_a_date_in_another_format_is_refused_whole(day: str) -> None:
    with pytest.raises(Unreadable, match="Upload the file as it was exported"):
        wealthsimple(
            "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51", f"{day},A1,Trade,BUY,XYZ,CAD,10,5,1,-51"
        )


def test_wealthsimple_states_no_id() -> None:
    [row] = wealthsimple("2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51")

    assert (row.source_id, row.stable_id) == (None, False)


def test_a_missing_column_is_named_by_its_usual_header() -> None:
    header = WS_HEADER.replace(",unit_price", "").replace("activity_type", "verb")

    with pytest.raises(MissingColumns) as missing:
        wealthsimple(header=header)

    assert missing.value.columns == ["activity_type", "unit_price"]


def test_an_empty_file_is_missing_every_column() -> None:
    with pytest.raises(MissingColumns) as missing:
        WealthsimpleCsv().parse("")

    assert len(missing.value.columns) == 9
    assert "account_id" not in missing.value.columns


def test_headers_match_without_case_and_by_alias() -> None:
    header = "DATE,Activity Type,ActivitySubType,Ticker,Ccy,Qty,Price,Fee,NetCashAmount"

    [row] = wealthsimple("2024-01-02,Trade,BUY,xyz,cad,10,5,1,-51", header=header)

    assert (row.date, row.account, row.symbol, row.currency) == ("2024-01-02", "", "XYZ", "CAD")
    assert row.event_type == Side.BUY


def test_wealthsimple_trades_keep_the_reported_net_cash() -> None:
    buy, sell, rounded = wealthsimple(
        "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51",
        "2024-01-02,A1,Trade,SELL,XYZ,CAD,-4,6,-1,23",
        "2024-01-02,A1,Trade,buy,XYZ,CAD,100.5,12.3456,,-1240.73",
    )

    assert economics(buy) == (Side.BUY, Decimal(10), Decimal(5), Decimal(1), Decimal(-51))
    assert economics(sell) == (Side.SELL, Decimal(-4), Decimal(6), Decimal(1), Decimal(23))
    assert (rounded.fee, rounded.amount) == (Decimal(0), Decimal("-1240.73"))
    assert buy.raw_type == "Trade BUY"


def test_wealthsimple_derives_a_total_only_when_none_is_reported() -> None:
    buy, sell, costly = wealthsimple(
        "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,",
        "2024-01-02,A1,Trade,SELL,XYZ,CAD,4,6,1,",
        "2024-01-02,A1,Trade,SELL,XYZ,CAD,5,1.00,9.99,",
    )

    assert (buy.amount, sell.amount) == (Decimal(-51), Decimal(23))
    assert (costly.quantity, costly.amount) == (Decimal(-5), Decimal("-4.99"))


def test_wealthsimple_security_transfers_are_transfers() -> None:
    moved_in, moved_out = wealthsimple(
        "2024-01-02,A1,SecurityTransfer,TransferIn,XYZ,CAD,3,not,used,30",
        "2024-01-02,A1,SecurityTransfer,TransferOut,XYZ,CAD,-2,,,-20",
    )

    assert economics(moved_in) == (TransferType.TRANSFER_IN, Decimal(3), None, None, Decimal(30))
    assert economics(moved_out) == (
        TransferType.TRANSFER_OUT,
        Decimal(-2),
        None,
        None,
        Decimal(-20),
    )


def test_wealthsimple_dividends_are_income() -> None:
    paid, reversed_, unnamed = wealthsimple(
        "2026-01-07,A1,Dividend,,XYZ,CAD,,,,3",
        "2026-01-08,A1,Dividend,,XYZ,CAD,,,,-3",
        "2026-01-09,A1,Dividend,,,CAD,,,,3",
    )

    assert economics(paid) == (IncomeType.DIVIDEND, None, None, None, Decimal(3))
    assert reversed_.refusal == "It pays nothing or takes cash back, as a reversal does."
    assert unnamed.refusal == "This dividend names no security."
    assert (reversed_.amount, reversed_.moves_shares, unnamed.moves_shares) == (
        Decimal(-3),
        False,
        False,
    )


def test_wealthsimple_joins_a_tax_row_to_the_dividend_right_below_it() -> None:
    small, large, untaxed = wealthsimple(
        "2026-01-07,A1,Tax,NRT,,CAD,-0.12,,,-0.12",
        "2026-01-07,A1,Dividend,-,XYZ,CAD,0.80,,,0.80",
        "2026-01-07,A1,Tax,NRT,,CAD,-0.96,,,-0.96",
        "2026-01-07,A1,Dividend,-,XYZ,CAD,6.40,,,6.40",
        "2026-01-07,A1,Dividend,-,ABC,CAD,3,,,3",
    )

    assert (small.amount, small.tax) == (Decimal("0.80"), Decimal("0.12"))
    assert (large.amount, large.tax) == (Decimal("6.40"), Decimal("0.96"))
    assert (untaxed.amount, untaxed.tax) == (Decimal(3), None)


@pytest.mark.parametrize(
    "lines",
    [
        ["2026-01-07,A1,Tax,NRT,,CAD,,,,-1"],
        ["2026-01-07,A1,Tax,NRT,,CAD,,,,-1", "2026-01-08,A1,Dividend,,XYZ,CAD,,,,5"],
        ["2026-01-07,A1,Tax,NRT,,CAD,,,,-1", "2026-01-07,A2,Dividend,,XYZ,CAD,,,,5"],
        ["2026-01-07,A1,Tax,NRT,,USD,,,,-1", "2026-01-07,A1,Dividend,,XYZ,CAD,,,,5"],
        ["2026-01-07,A1,Tax,NRT,,CAD,,,,-5", "2026-01-07,A1,Dividend,,XYZ,CAD,,,,5"],
        ["2026-01-07,A1,Tax,NRT,,CAD,,,,1", "2026-01-07,A1,Dividend,,XYZ,CAD,,,,5"],
        ["2026-01-07,A1,Tax,NRT,,CAD,,,,-1", "2026-01-07,A1,Interest,,,CAD,,,,5"],
        ["2026-01-07,A1,Dividend,,XYZ,CAD,,,,5", "2026-01-07,A1,Tax,NRT,,CAD,,,,-1"],
        [
            "2026-01-07,A1,Tax,NRT,,CAD,,,,-1",
            "2026-01-07,A1,Tax,NRT,,CAD,,,,-1",
            "2026-01-07,A1,Dividend,,XYZ,CAD,,,,5",
        ],
    ],
)
def test_wealthsimple_never_guesses_what_a_tax_row_was_withheld_from(lines: list[str]) -> None:
    rows = wealthsimple(*lines)

    assert len(rows) == len(lines)
    assert all(row.tax is None for row in rows)
    refusals = {row.refusal for row in rows if row.raw_type == "Tax NRT"}
    assert refusals == {"It is not right above the dividend it was withheld from."}


def test_wealthsimple_refuses_a_dividend_whose_tax_is_not_clear() -> None:
    rows = wealthsimple(
        "2026-01-07,A1,Tax,NRT,,CAD,-0.12,,,-0.12",
        "2026-01-07,A1,Tax,NRT,,CAD,-0.96,,,-0.96",
        "2026-01-07,A1,Dividend,-,XYZ,CAD,0.80,,,0.80",
        "2026-01-07,A1,Dividend,-,ABC,CAD,6.40,,,6.40",
        "2026-01-08,A1,Dividend,-,ABC,CAD,3,,,3",
    )

    assert [row.event_type for row in rows] == [None, None, None, None, IncomeType.DIVIDEND]
    why = "Tax was withheld that day, and it is not clear from which dividend."
    assert [row.refusal for row in rows[2:4]] == [why, why]


def test_wealthsimple_interest_is_income() -> None:
    paid, charged = wealthsimple(
        "2026-01-07,A1,Interest,-,,CAD,0.01,,,0.01",
        "2026-01-08,A1,Interest,-,,CAD,-2,,,-2",
    )

    assert economics(paid) == (IncomeType.INTEREST, None, None, None, Decimal("0.01"))
    assert charged.refusal == "It pays nothing or takes cash back, as a reversal does."


def test_wealthsimple_cash_repeated_as_a_quantity_is_not_shares() -> None:
    reversed_, moved, stock = wealthsimple(
        "2026-01-07,A1,Dividend,-,XYZ,CAD,-3,,,-3",
        "2026-01-08,A1,MoneyMovement,EFT,,CAD,1000,,,1000",
        "2026-01-09,A1,Dividend,-,XYZ,CAD,4,,,0",
    )

    assert (reversed_.quantity, reversed_.moves_shares) == (None, False)
    assert (moved.quantity, moved.amount) == (None, Decimal(1000))
    assert (stock.quantity, stock.moves_shares) == (Decimal(4), True)


@pytest.mark.parametrize(
    ("line", "refusal", "moves_shares"),
    [
        ("2024-01-02,A1,MoneyMovement,EFT,,CAD,,,,500", "This kind of row is not imported.", False),
        ("2024-01-02,A1,Split,,XYZ,CAD,10,,,", "This kind of row is not imported.", True),
        (
            "2024-01-02,A1,Trade,SHORT,XYZ,CAD,10,5,1,-51",
            "This trade is neither a BUY nor a SELL.",
            True,
        ),
        (
            "2024-01-02,A1,Trade,BUY,XYZ,CAD,,5,1,-51",
            "A trade needs a quantity and a unit price.",
            True,
        ),
        (
            "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,0,1,-51",
            "A trade needs a quantity and a unit price.",
            True,
        ),
        (
            "2024-01-02,A1,SecurityTransfer,TransferIn,XYZ,CAD,,,,30",
            "The quantity is missing.",
            True,
        ),
        (
            "2024-01-02,A1,SecurityTransfer,TransferIn,,CAD,3,,,30",
            "This transfer names no security.",
            False,
        ),
        (
            "2024-01-02,A1,SecurityTransfer,Internal,XYZ,CAD,3,,,30",
            "This transfer is neither in nor out.",
            True,
        ),
        (
            "2024-01-02,A1,Dividend,ReturnOfCapital,XYZ,CAD,12.5,,,12.50",
            "This kind of row is not imported.",
            False,
        ),
        (
            "2024-01-02,A1,Dividend,DRIP,XYZ,CAD,0.5,,,12.50",
            "This kind of row is not imported.",
            True,
        ),
        (
            "2024-01-02,A1,Dividend,-,XYZ,CAD,0.5,,,12.50",
            "Its quantity is not its cash, so it may be shares.",
            True,
        ),
        (
            '2024-01-02,A1,Dividend,-,XYZ,CAD,0.5,,,"1,000"',
            "The net cash amount is not a plain number.",
            True,
        ),
        (
            '2024-01-02,A1,Dividend,-,XYZ,CAD,"1,000",,,"1,000"',
            "The net cash amount is not a plain number.",
            False,
        ),
    ],
)
def test_wealthsimple_refuses_what_it_cannot_read(
    line: str, refusal: str, moves_shares: bool
) -> None:
    [row] = wealthsimple(line)

    assert (row.event_type, row.refusal, row.moves_shares) == (None, refusal, moves_shares)


@pytest.mark.parametrize(
    "economics",
    [
        "BUY,SPY,USD,1,2.50,0,-250",
        "BUY,XYZ,CAD,5,61.25,0,306.25",
        "SELL,XYZ,CAD,-10,5,0,5000",
        "SELL,XYZ,CAD,-5,61.25,0,-306.25",
    ],
)
def test_wealthsimple_refuses_a_trade_whose_cash_contradicts_it(economics: str) -> None:
    [row] = wealthsimple(f"2024-01-02,A1,Trade,{economics}")

    assert row.refusal == "Its cash does not match its quantity and unit price."
    assert row.moves_shares


@pytest.mark.parametrize(("direction", "read"), [("LONG", True), ("", True), ("SHORT", False)])
def test_wealthsimple_reads_only_trades_of_shares_held_long(direction: str, read: bool) -> None:
    [row] = wealthsimple(
        f"2024-01-02,A1,Trade,SELL,XYZ,CAD,-10,5,0,50,{direction}", header=f"{WS_HEADER},direction"
    )

    assert (row.event_type == Side.SELL, row.moves_shares) == (read, not read)


@pytest.mark.parametrize("column", [6, 7, 8, 9])
@pytest.mark.parametrize("cell", NOT_NUMBERS)
def test_wealthsimple_refuses_a_cell_that_is_not_a_plain_number(column: int, cell: str) -> None:
    [row] = wealthsimple(with_cell("2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51", column, cell))

    assert row.event_type is None
    assert row.refusal is not None and "plain number" in row.refusal
    assert cell not in row.refusal


def test_wealthsimple_skips_the_as_of_line_and_blank_rows() -> None:
    rows = wealthsimple(
        "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51",
        ",,,,,,,,,",
        "",
        '"As of 2024-03-31 21:14 GMT-04:00"',
    )

    assert len(rows) == 1


def test_the_sample_export_reads_as_expected() -> None:
    rows = WealthsimpleCsv().parse((FIXTURES / "wealthsimple_activities.csv").read_text())

    assert [row.event_type for row in rows] == [
        None,
        "BUY",
        "BUY",
        "DIVIDEND",
        "TRANSFER_IN",
        "SELL",
        "BUY",
        None,
        None,
    ]


def test_wealthsimple_keeps_the_signs_that_show_a_cancellation() -> None:
    costly, unsigned, bought_back, sold_back = wealthsimple(
        "2024-01-02,A1,Trade,SELL,XYZ,CAD,-5,1.00,9.99,-4.99",
        "2024-01-02,A1,Trade,SELL,XYZ,CAD,5,6,0,30",
        "2024-01-02,A1,Trade,BUY,XYZ,CAD,-5,61.25,0,306.25",
        "2024-01-02,A1,Trade,SELL,XYZ,CAD,5,61.25,0,-306.25",
    )

    assert (costly.quantity, costly.amount) == (Decimal(-5), Decimal("-4.99"))
    assert (unsigned.quantity, unsigned.amount) == (Decimal(-5), Decimal(30))
    assert (bought_back.event_type, bought_back.quantity) == (Side.BUY, Decimal(-5))
    assert (sold_back.event_type, sold_back.quantity) == (Side.SELL, Decimal(5))


def test_a_wealthsimple_dividend_of_shares_marks_its_position() -> None:
    [row] = wealthsimple("2025-02-08,A1,Dividend,,XYZ,CAD,0.5,,,")

    assert (row.event_type, row.moves_shares, row.quantity) == (None, True, Decimal("0.5"))


def test_a_file_with_bare_carriage_returns_is_read() -> None:
    rows = WealthsimpleCsv().parse(
        "\r".join([WS_HEADER, "2024-01-02,A1,Trade,BUY,XYZ,CAD,10,5,1,-51", ""])
    )

    assert [row.event_type for row in rows] == [Side.BUY]


def test_a_refused_row_keeps_the_numbers_that_can_be_read() -> None:
    [short, comma] = wealthsimple(
        "2024-01-02,A1,Trade,SHORT,XYZ,CAD,10,5,-1,-51",
        '2024-01-02,A1,Trade,BUY,XYZ,CAD,100,50,0,"-5,000.00"',
    )

    assert economics(short) == (None, Decimal(10), Decimal(5), Decimal(1), Decimal(-51))
    assert economics(comma) == (None, Decimal(100), Decimal(50), Decimal(0), None)
