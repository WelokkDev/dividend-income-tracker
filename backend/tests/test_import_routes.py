import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.market.demo import DemoProvider
from app.models import (
    Activity,
    ImportRun,
    Instrument,
    SourceAccount,
    SourceRow,
    SourceSymbol,
    TradeDetail,
)
from tests.helpers import add_account, add_instruments, statements

URL = "/api/imports"
FIXTURES = Path(__file__).parent / "fixtures"
WEALTHSIMPLE = (FIXTURES / "wealthsimple_activities.csv").read_bytes()
WS = "wealthsimple_csv"
OWN_PAGE = {"X-Requested-With": "divtracker"}
WS_HEADER = (
    "transaction_date,activity_type,activity_sub_type,symbol,currency,quantity,unit_price,"
    "commission,net_cash_amount"
)


TWO_ACCOUNTS = f"""account_id,{WS_HEADER}
U1,2025-01-07,Trade,BUY,OAKU,USD,20,31.10,1,-623
U1,2025-01-07,Trade,BUY,OAKU,USD,20,31.10,1,-623
U1,2025-01-15,Trade,BUY,MAPL,CAD,30,66.20,1.50,-1987.50
U1,2025-01-16,Trade,BUY,MAPL,USD,10,48.50,1,-486
U1,2025-03-03,Trade,SELL,OAKU,USD,-10,33.40,1,333
U1,2025-03-05,Trade,CANCEL,ELMW,USD,-5,80,0,400
U2,2025-03-06,Trade,BUY,BRCH,CAD,12,62,1,-745
"""


@pytest.fixture
def account(session: Session) -> int:
    account_id = add_account(session)
    session.commit()
    return account_id


def upload(
    client: TestClient,
    source: str,
    content: bytes | str,
    accounts: dict[str, int] | None = None,
) -> Any:
    data = {"source": source}
    if accounts is not None:
        data["accounts"] = json.dumps(accounts)
    files = {"file": ("export.csv", content, "text/csv")}
    return client.post(URL, data=data, files=files, headers=OWN_PAGE)


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def holdings(client: TestClient) -> dict[str, dict[str, Any]]:
    body = client.get("/api/holdings").json()
    return {row["symbol_id"]: row for row in body["holdings"]}


def test_sources_are_the_file_adapters_by_name(client: TestClient) -> None:
    assert client.get(f"{URL}/sources").json() == [
        {"key": WS, "name": "Wealthsimple"},
    ]


def test_an_account_the_file_names_must_be_linked_before_anything_is_stored(
    session: Session, client: TestClient, account: int
) -> None:
    response = upload(client, WS, WEALTHSIMPLE)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "needs_accounts",
        "accounts": [{"source_account": "WS-TFSA-1", "rows": 9}],
    }
    assert [count(session, model) for model in (SourceRow, ImportRun, Activity, Instrument)] == [
        0,
        0,
        0,
        0,
    ]


def test_a_file_with_a_date_that_cannot_be_read_stores_nothing(
    session: Session, client: TestClient, account: int
) -> None:
    lines = [f"{day}/01/2025,Trade,BUY,BRCH,CAD,10,5,0,-50" for day in ("06", "16")]

    response = upload(client, WS, "\n".join([WS_HEADER, *lines]), {"": account})

    assert response.status_code == 422
    assert response.json()["detail"].startswith("A date is not in the format this export uses.")
    assert (count(session, SourceRow), count(session, Activity)) == (0, 0)


def test_an_export_goes_upload_map_commit_and_holdings_update(
    session: Session, client: TestClient, account: int
) -> None:
    response = upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})

    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "imported",
        "results": [
            {
                "account_id": account,
                "account_name": "TFSA",
                "portfolio_name": "Mine",
                "added": 5,
                "merged": 0,
                "known": 0,
                "held": 1,
                "refused": 3,
                "first_date": "2025-01-06",
                "last_date": "2025-03-20",
            }
        ],
        "left_out": 0,
    }
    held = holdings(client)
    assert {symbol_id: row["quantity"] for symbol_id, row in held.items()} == {
        "BRCH_CAD": "25",
        "CDAR.B_CAD": "25",
        "SPRC_CAD": "100.5",
    }
    assert (held["SPRC_CAD"]["cost_basis"], held["CDAR.B_CAD"]["cost_basis"]) == ("1240.73", None)
    assert client.get(f"{URL}/symbols").json() == [
        {
            "source": WS,
            "source_name": "Wealthsimple",
            "symbol": "BIRCH",
            "currency": "CAD",
            "rows": 1,
        }
    ]

    mapped = client.post(
        f"{URL}/symbols",
        json={"source": WS, "symbol": "birch", "currency": "CAD", "target": "brch"},
    )

    assert mapped.status_code == 201, mapped.text
    assert mapped.json() == {"symbol_id": "BRCH_CAD", "committed": 1, "held": 0}
    assert holdings(client)["BRCH_CAD"]["quantity"] == "35"
    assert client.get(f"{URL}/symbols").json() == []
    income = client.get("/api/income").json()["items"]
    assert [(row["event_type"], row["net"]["value"]) for row in income] == [("DIVIDEND", "10.05")]
    transfers = client.get("/api/transfers").json()
    assert [(row["direction"], row["quantity"]) for row in transfers] == [("TRANSFER_IN", "25")]


def test_the_same_file_again_creates_nothing_and_needs_no_accounts(
    session: Session, client: TestClient, account: int
) -> None:
    upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})
    before = [count(session, model) for model in (SourceRow, ImportRun, Activity)]

    [result] = upload(client, WS, WEALTHSIMPLE).json()["results"]

    assert (result["added"], result["merged"], result["known"], result["held"]) == (0, 0, 9, 0)
    assert [count(session, model) for model in (SourceRow, ImportRun, Activity)] == before


def test_each_account_in_a_file_goes_to_the_account_it_is_linked_to(
    session: Session, client: TestClient, account: int
) -> None:
    other = add_account(session, "Margin", "Other")
    session.commit()

    needs = upload(client, WS, TWO_ACCOUNTS, {"U1": account}).json()
    done = upload(client, WS, TWO_ACCOUNTS, {"U1": account, "U2": other}).json()

    assert needs == {
        "status": "needs_accounts",
        "accounts": [{"source_account": "U2", "rows": 1}],
    }
    first, second = done["results"]
    assert (first["account_id"], first["added"], first["refused"]) == (account, 5, 1)
    assert (second["account_id"], second["added"]) == (other, 1)
    assert {
        (row["account_id"], symbol_id): row["quantity"]
        for symbol_id, row in holdings(client).items()
    } == {
        (account, "MAPL_CAD"): "60",
        (account, "MAPL_USD"): "20",
        (account, "OAKU_USD"): "30",
        (other, "BRCH_CAD"): "12",
    }
    assert count(session, ImportRun) == 2
    assert {
        link.source_account: link.account_id for link in session.scalars(select(SourceAccount))
    } == {
        "U1": account,
        "U2": other,
    }


def test_two_accounts_of_a_file_may_feed_one_account(
    session: Session, client: TestClient, account: int
) -> None:
    [result] = upload(client, WS, TWO_ACCOUNTS, {"U1": account, "U2": account}).json()["results"]

    assert result["added"] == 6
    assert upload(client, WS, TWO_ACCOUNTS).json()["results"][0]["known"] == 7


def test_an_upload_and_a_mapping_take_the_import_lock_before_reading_anything(
    session: Session, client: TestClient, account: int
) -> None:
    body = {"source": WS, "symbol": "BIRCH", "currency": "CAD", "target": "BRCH"}

    with statements(session) as uploading:
        upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})
    with statements(session) as mapping:
        client.post(f"{URL}/symbols", json=body)

    for seen in (uploading, mapping):
        first = next(sql for sql in seen if "SAVEPOINT" not in sql)
        assert "pg_advisory_xact_lock" in first


def test_a_form_another_website_could_send_is_refused(
    session: Session, client: TestClient, account: int
) -> None:
    form = {"source": WS, "accounts": json.dumps({"WS-TFSA-1": account})}

    response = client.post(URL, data=form, files={"file": ("export.csv", WEALTHSIMPLE)})
    asked = client.options(
        URL,
        headers={
            "Origin": "https://elsewhere.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-requested-with",
        },
    )

    assert response.status_code == 403
    assert "access-control-allow-origin" not in asked.headers
    assert count(session, SourceRow) == 0


def test_a_link_cannot_be_changed(session: Session, client: TestClient, account: int) -> None:
    other = add_account(session, "Margin", "Other")
    session.commit()
    upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})

    response = upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": other})

    assert response.status_code == 409
    assert response.json()["detail"] == "WS-TFSA-1 already feeds another account."


def test_rows_that_name_no_account_are_placed_each_time(
    session: Session, client: TestClient, account: int
) -> None:
    add_instruments(session, "BRCH_CAD")
    session.commit()
    content = f"{WS_HEADER}\n2025-01-08,Trade,BUY,BRCH,CAD,40,61.25,0,-2450.00\n"

    needs = upload(client, WS, content).json()
    done = upload(client, WS, content, {"": account}).json()
    again = upload(client, WS, content).json()

    assert needs == {"status": "needs_accounts", "accounts": [{"source_account": "", "rows": 1}]}
    assert done["results"][0]["added"] == 1
    assert again == needs
    assert count(session, SourceAccount) == 0


def test_a_file_without_a_needed_column_is_refused_naming_it(
    session: Session, client: TestClient, account: int
) -> None:
    content = WEALTHSIMPLE.replace(b",unit_price,", b",cost,").replace(b",quantity,", b",units,")

    response = upload(client, WS, content, {"WS-TFSA-1": account})

    assert response.status_code == 422
    assert response.json()["detail"] == "This file is missing the columns: quantity, unit_price."
    assert count(session, SourceRow) == 0


@pytest.mark.parametrize(
    ("source", "content", "accounts", "status", "detail"),
    [
        ("nobody_csv", WEALTHSIMPLE, "{}", 404, "Source not found"),
        (WS, b"\xff\xfe\x00bad", "{}", 422, "The file is not UTF-8 text."),
        (
            WS,
            WS_HEADER.encode() + b'\n"' + b"x" * 140_000 + b'"\n',
            "{}",
            422,
            "The file is not a CSV that can be read.",
        ),
        (WS, WEALTHSIMPLE, "[1]", 422, "`accounts` must map account names to account ids."),
        (WS, WEALTHSIMPLE, "{", 422, "`accounts` must map account names to account ids."),
        (WS, WEALTHSIMPLE, '{"WS-TFSA-1": 999999}', 404, "Account not found"),
        (WS, WEALTHSIMPLE, '{"WS-TFSA-1": 2147483648}', 404, "Account not found"),
    ],
)
def test_an_upload_that_cannot_be_read_or_placed_is_refused(
    session: Session,
    client: TestClient,
    source: str,
    content: bytes,
    accounts: str,
    status: int,
    detail: str,
) -> None:
    response = client.post(
        URL,
        data={"source": source, "accounts": accounts},
        files={"file": ("export.csv", content, "text/csv")},
        headers=OWN_PAGE,
    )

    assert (response.status_code, response.json()["detail"]) == (status, detail)
    assert count(session, SourceRow) == 0


def test_an_outage_refuses_the_whole_upload_instead_of_reading_as_unknown_tickers(
    session: Session, client: TestClient, demo: DemoProvider, account: int
) -> None:
    with patch.object(demo, "lookup", side_effect=ConnectionError):
        response = upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})

    assert response.status_code == 502
    assert response.json()["detail"] == "Demo could not be reached. Try again."
    assert [count(session, model) for model in (SourceRow, ImportRun, SourceAccount, Activity)] == [
        0,
        0,
        0,
        0,
    ]


def test_the_rows_that_were_not_recorded_are_listed_with_their_reasons(
    session: Session, client: TestClient, account: int
) -> None:
    upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})

    everything = client.get(f"{URL}/rows").json()
    held = client.get(f"{URL}/rows", params={"outcome": "held"}).json()
    refused = client.get(f"{URL}/rows", params={"outcome": "refused", "page_size": 10}).json()

    assert (everything["total"], held["total"], refused["total"]) == (4, 1, 3)
    [row] = held["rows"]
    assert {key: row[key] for key in row if key != "id"} == {
        "account_id": account,
        "account_name": "TFSA",
        "portfolio_name": "Mine",
        "source": WS,
        "source_name": "Wealthsimple",
        "date": "2025-03-10",
        "raw_type": "Trade BUY",
        "symbol": "BIRCH",
        "currency": "CAD",
        "symbol_id": None,
        "quantity": "10",
        "amount": "-630.00",
        "outcome": "held",
        "reason": "symbol",
        "moves_shares": True,
    }
    assert [
        (row["date"], row["raw_type"], row["amount"], row["reason"]) for row in refused["rows"]
    ] == [
        ("2025-03-20", "AdministrativePayment FEE", "-1.25", "This kind of row is not imported."),
        (
            "2025-03-14",
            "Dividend",
            "-3.10",
            "It pays nothing or takes cash back, as a reversal does.",
        ),
        ("2025-01-06", "MoneyMovement EFT", "5000.00", "This kind of row is not imported."),
    ]


def test_a_mapping_is_saved_listed_and_deleted(
    session: Session, client: TestClient, account: int
) -> None:
    body = {"source": WS, "symbol": " birch ", "currency": "CAD", "target": "BRCH"}

    created = client.post(f"{URL}/symbols", json=body)
    replaced = client.post(f"{URL}/symbols", json={**body, "target": "SPRC"})

    assert (created.status_code, replaced.status_code) == (201, 201)
    assert created.json() == {"symbol_id": "BRCH_CAD", "committed": 0, "held": 0}
    assert client.get(f"{URL}/mappings").json() == [
        {
            "source": WS,
            "source_name": "Wealthsimple",
            "symbol": "BIRCH",
            "currency": "CAD",
            "symbol_id": "SPRC_CAD",
        }
    ]
    key = {"source": WS, "symbol": "BIRCH", "currency": "CAD"}
    assert client.delete(f"{URL}/mappings", params=key).status_code == 204
    missing = client.delete(f"{URL}/mappings", params=key)
    assert (missing.status_code, missing.json()["detail"]) == (404, "Mapping not found")
    assert client.get(f"{URL}/mappings").json() == []


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"currency": "GBP"}, 422),
        ({"symbol_id": "BRCH_USD"}, 422),
        ({"symbol": "  "}, 422),
        ({"target": "not a ticker"}, 422),
        ({"target": "NOPE"}, 404),
        ({"target": "OAKU"}, 404),
    ],
)
def test_a_mapping_that_cannot_be_made_writes_nothing(
    session: Session, client: TestClient, change: dict[str, str], status: int
) -> None:
    body = {"source": WS, "symbol": "BIRCH", "currency": "CAD", "target": "BRCH", **change}

    response = client.post(f"{URL}/symbols", json=body)

    assert response.status_code == status, response.text
    assert [count(session, model) for model in (SourceSymbol, Instrument)] == [0, 0]


def test_a_symbol_nothing_lists_can_be_added_without_market_data(
    session: Session, client: TestClient, demo: DemoProvider, account: int
) -> None:
    content = (
        f"{WS_HEADER}\n"
        "2025-01-08,Trade,BUY,GONE,CAD,40,2.50,0,-100.00\n"
        "2025-06-02,Trade,SELL,GONE,CAD,-40,0.10,0,4.00\n"
    )
    upload(client, WS, content, {"": account})
    body = {"source": WS, "symbol": "GONE", "currency": "CAD", "target": "GONE"}

    refused = client.post(f"{URL}/symbols", json=body)
    with patch.object(demo, "lookup", side_effect=ConnectionError):
        added = client.post(f"{URL}/symbols", json={**body, "unlisted": True})

    assert (refused.status_code, refused.json()["detail"]) == (
        404,
        "GONE in CAD is not listed by Demo",
    )
    assert added.status_code == 201, added.text
    assert added.json() == {"symbol_id": "GONE_CAD", "committed": 2, "held": 0}
    assert session.get_one(Instrument, "GONE_CAD").active is False
    closed = client.get("/api/holdings", params={"include_closed": "true"}).json()["holdings"]
    assert [(row["symbol_id"], row["quantity"], row["realized_pnl_cad"]) for row in closed] == [
        ("GONE_CAD", "0", "-96.00")
    ]


def test_a_refused_side_shows_on_holdings_as_a_held_row(
    session: Session, client: TestClient, account: int
) -> None:
    add_instruments(session, "ELMW_USD")
    session.commit()

    upload(client, WS, TWO_ACCOUNTS, {"U1": account, "U2": account})

    row = holdings(client)["ELMW_USD"]
    assert (row["quantity"], row["unknown"]) == (
        None,
        {"cause": "held", "date": "2025-03-05", "kind": None},
    )


def test_no_get_calls_the_provider(
    session: Session, client: TestClient, demo: DemoProvider, account: int
) -> None:
    upload(client, WS, WEALTHSIMPLE, {"WS-TFSA-1": account})

    with (
        patch.object(demo, "lookup", side_effect=AssertionError),
        patch.object(demo, "quotes", side_effect=AssertionError),
        patch.object(demo, "fx_rates", side_effect=AssertionError),
        patch.object(demo, "splits", side_effect=AssertionError),
    ):
        for path in ("/sources", "/rows", "/symbols", "/mappings"):
            assert client.get(f"{URL}{path}").status_code == 200


def test_identical_rows_of_two_accounts_feeding_one_are_never_dropped_as_seen(
    session: Session, client: TestClient, account: int
) -> None:
    add_instruments(session, "BRCH_CAD")
    session.commit()
    header = WS_HEADER.replace("transaction_date,", "transaction_date,account_id,")
    row = "Trade,BUY,BRCH,CAD,1,61.25,0,-61.25"

    first = upload(client, WS, f"{header}\n2025-01-08,WS-A,{row}\n", {"WS-A": account})
    second = upload(client, WS, f"{header}\n2025-01-08,WS-B,{row}\n", {"WS-B": account})

    [one], [two] = first.json()["results"], second.json()["results"]
    assert (one["added"], two["added"], two["known"], two["held"]) == (1, 0, 0, 1)
    assert holdings(client)["BRCH_CAD"]["quantity"] is None


def test_an_account_with_nothing_to_import_is_left_out_not_asked_about(
    session: Session, client: TestClient, account: int
) -> None:
    header = WS_HEADER.replace("transaction_date,", "transaction_date,account_id,")
    deposits = [
        "2025-01-09,WS-CHEQUING,MoneyMovement,EFT,,CAD,,,,500",
        "2025-01-10,WS-CHEQUING,MoneyMovement,EFT,,CAD,,,,250",
    ]
    trade = "2025-01-08,WS-TFSA-1,Trade,BUY,BRCH,CAD,40,61.25,0,-2450.00"

    needs = upload(client, WS, "\n".join([header, trade, *deposits])).json()
    done = upload(client, WS, "\n".join([header, trade, *deposits]), {"WS-TFSA-1": account}).json()

    assert needs["accounts"] == [{"source_account": "WS-TFSA-1", "rows": 1}]
    assert (done["results"][0]["added"], done["left_out"]) == (1, 2)
    assert (count(session, SourceRow), count(session, SourceAccount)) == (1, 1)

    nothing = upload(client, WS, "\n".join([header, *deposits])).json()

    assert nothing == {"status": "imported", "results": [], "left_out": 2}


@pytest.mark.parametrize(
    "row", ["Split,,BRCH,CAD,40,,,", "Dividend,REINVEST,BRCH,CAD,10.05,,,10.05"]
)
def test_an_account_whose_only_row_names_a_security_unread_is_asked_about(
    client: TestClient, row: str
) -> None:
    content = f"{WS_HEADER}\n2025-01-08,{row}\n"

    assert upload(client, WS, content).json()["status"] == "needs_accounts"


def test_a_linked_account_keeps_its_cash_rows(
    session: Session, client: TestClient, account: int
) -> None:
    session.add(SourceAccount(source=WS, source_account="A", account_id=account))
    session.commit()
    header = WS_HEADER.replace("transaction_date,", "transaction_date,account_id,")

    done = upload(client, WS, f"{header}\n2025-01-09,A,MoneyMovement,EFT,,CAD,,,,500\n").json()

    assert (done["results"][0]["refused"], done["left_out"]) == (1, 0)


def test_an_fx_outage_refuses_the_whole_upload_and_a_retry_records_the_rates(
    session: Session, client: TestClient, demo: DemoProvider, account: int
) -> None:
    add_instruments(session, "OAKU_USD")
    session.commit()
    content = f"{WS_HEADER}\n2025-01-08,Trade,BUY,OAKU,USD,10,5,0,-50\n"

    with patch.object(demo, "fx_rates", side_effect=ConnectionError):
        down = upload(client, WS, content, {"": account})
        stored = [count(session, model) for model in (SourceRow, ImportRun, Activity)]
    back = upload(client, WS, content, {"": account}).json()

    assert (down.status_code, stored) == (502, [0, 0, 0])
    assert down.json()["detail"] == "Demo could not be reached. Try again."
    assert back["results"][0]["added"] == 1
    assert session.scalars(select(TradeDetail.fx_rate_to_cad)).one() is not None


def test_closes_are_all_fetched_before_any_account_is_locked(
    session: Session, client: TestClient, demo: DemoProvider, account: int
) -> None:
    other = add_account(session, "Margin", "Other")
    add_instruments(session, "BRCH_CAD", "OAKU_USD")
    session.commit()
    header = WS_HEADER.replace("transaction_date,", "transaction_date,account_id,")
    content = (
        f"{header}\n2025-01-08,A,Trade,BUY,BRCH,CAD,10,5,0,-50\n"
        "2025-01-08,B,Trade,BUY,OAKU,USD,10,5,0,-50\n"
    )

    with statements(session) as seen:
        upload(client, WS, content, {"A": account, "B": other})

    def at(*words: str) -> list[int]:
        return [i for i, sql in enumerate(seen) if all(word in sql for word in words)]

    closes, locks = at("INTO fx_rates"), at("FROM accounts", "FOR UPDATE")
    links = at("INTO source_accounts")
    assert (len(closes), len(locks), len(links)) == (1, 2, 1)
    assert closes < min(locks, links)


def test_a_file_with_an_unclosed_quote_is_refused_instead_of_losing_rows(
    session: Session, client: TestClient, account: int
) -> None:
    content = (
        f'{WS_HEADER}\n2025-01-08,Trade,BUY,"BRCH,CAD,40,61.25,0,-2450.00\n'
        "2025-01-09,Trade,BUY,BRCH,CAD,10,61.25,0,-612.50\n"
    )

    response = upload(client, WS, content, {"": account})

    assert response.status_code == 422
    assert response.json()["detail"] == "The file is not a CSV that can be read."
    assert count(session, SourceRow) == 0


def test_a_security_added_without_market_data_asks_for_its_splits(
    session: Session, client: TestClient, account: int
) -> None:
    upload(client, WS, f"{WS_HEADER}\n2025-01-08,Trade,BUY,GONE,CAD,10,5,0,-50\n", {"": account})
    body = {"source": WS, "symbol": "GONE", "currency": "CAD", "target": "GONE", "unlisted": True}
    client.post(f"{URL}/symbols", json=body)

    actions = client.get("/api/instruments/GONE_CAD/corporate-actions").json()

    assert actions["provider_reports_splits"] is False


def test_an_unlisted_ticker_is_added_without_an_exchange_suffix(
    session: Session, client: TestClient
) -> None:
    def add(target: str) -> Any:
        body = {"source": WS, "symbol": "GONE", "currency": "CAD", "target": target}
        return client.post(f"{URL}/symbols", json={**body, "unlisted": True})

    for target in ("GONE.TO", "gone.v", "GONE.CN", "GONE.NE"):
        assert add(target).status_code == 422
    assert count(session, Instrument) == 0
    for target in ("GONE.UN", "GONE.PR.V", "GONE.PF.V"):
        assert add(target).json()["symbol_id"] == f"{target}_CAD"
