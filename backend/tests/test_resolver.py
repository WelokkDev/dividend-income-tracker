from dataclasses import replace
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.market.demo import LISTINGS, DemoProvider
from app.instruments.registry import Unlisted, ensure_instrument, provider_symbols
from app.instruments.resolver import delete_mapping, mappings, resolve, save_mapping
from app.models import CorporateAction, Instrument, ProviderSymbol, Quote, SourceSymbol
from tests.helpers import add_instruments

SOURCE = "some_broker"


def _instruments(session: Session) -> list[str]:
    return list(session.scalars(select(Instrument.symbol_id).order_by(Instrument.symbol_id)))


def test_a_saved_mapping_wins_without_asking_the_provider(
    session: Session, demo: DemoProvider
) -> None:
    add_instruments(session, "BRCH_CAD", "BIRCH_CAD")
    save_mapping(session, SOURCE, "BIRCH", "CAD", "BRCH_CAD")

    with patch.object(demo, "lookup", side_effect=ConnectionError) as lookup:
        assert resolve(session, demo, SOURCE, "BIRCH", "CAD") == "BRCH_CAD"

    lookup.assert_not_called()


def test_a_mapping_belongs_to_its_source_and_currency(session: Session, demo: DemoProvider) -> None:
    add_instruments(session, "BRCH_CAD", "MAPL_USD")
    save_mapping(session, SOURCE, "PIPE", "USD", "MAPL_USD")

    assert resolve(session, demo, SOURCE, "PIPE", "USD") == "MAPL_USD"
    assert resolve(session, demo, "another_broker", "PIPE", "USD") is None
    assert resolve(session, demo, SOURCE, "PIPE", "CAD") is None


def test_a_tracked_ticker_resolves_without_asking_the_provider(
    session: Session, demo: DemoProvider
) -> None:
    add_instruments(session, "BRCH_CAD")

    with patch.object(demo, "lookup", side_effect=ConnectionError):
        assert resolve(session, demo, SOURCE, "BRCH", "CAD") == "BRCH_CAD"

    assert _instruments(session) == ["BRCH_CAD"]
    assert mappings(session) == []


def test_a_new_ticker_is_tracked_from_the_listing_in_its_currency(
    session: Session, demo: DemoProvider
) -> None:
    with patch.object(demo, "lookup", wraps=demo.lookup) as lookup:
        assert resolve(session, demo, SOURCE, "MAPL", "USD") == "MAPL_USD"

    assert lookup.call_count == 1
    assert _instruments(session) == ["MAPL_USD"]
    assert session.get_one(ProviderSymbol, ("demo", "MAPL_USD")).provider_symbol == "DEMO:MAPL@USD"
    assert session.scalars(select(CorporateAction.symbol_id)).all() == ["MAPL_USD"]
    assert mappings(session) == []


def test_a_ticker_in_both_currencies_resolves_by_the_rows_currency(
    session: Session, demo: DemoProvider
) -> None:
    add_instruments(session, "MAPL_USD", "MAPL_CAD")

    assert resolve(session, demo, SOURCE, "MAPL", "CAD") == "MAPL_CAD"
    assert resolve(session, demo, SOURCE, "MAPL", "USD") == "MAPL_USD"


def test_a_ticker_only_in_the_other_currency_does_not_resolve(
    session: Session, demo: DemoProvider
) -> None:
    add_instruments(session, "BRCH_CAD")

    assert resolve(session, demo, SOURCE, "BRCH", "USD") is None
    assert resolve(session, demo, SOURCE, "OAKU", "CAD") is None
    assert _instruments(session) == ["BRCH_CAD"]
    assert mappings(session) == []


@pytest.mark.parametrize(
    ("symbol", "currency"), [("NOPE", "CAD"), ("BRCH", "GBP"), ("BRK B", "USD"), ("", "CAD")]
)
def test_what_nothing_lists_does_not_resolve_and_creates_nothing(
    session: Session, demo: DemoProvider, symbol: str, currency: str
) -> None:
    assert resolve(session, demo, SOURCE, symbol, currency) is None

    assert _instruments(session) == []


def test_a_provider_that_cannot_answer_raises(session: Session, demo: DemoProvider) -> None:
    with (
        patch.object(demo, "lookup", side_effect=ConnectionError),
        pytest.raises(ConnectionError),
    ):
        resolve(session, demo, SOURCE, "MAPL", "USD")


def test_a_new_ticker_whose_splits_cannot_be_fetched_raises(
    session: Session, demo: DemoProvider
) -> None:
    with (
        patch.object(demo, "splits", side_effect=ConnectionError),
        pytest.raises(ConnectionError),
    ):
        resolve(session, demo, SOURCE, "MAPL", "USD")


def test_a_listing_that_belongs_to_another_instrument_does_not_resolve(
    session: Session, demo: DemoProvider
) -> None:
    ensure_instrument(session, demo, LISTINGS["DEMO:MAPL@CAD"])
    taken = replace(LISTINGS["DEMO:MAPL@CAD"], symbol="MAPX")

    with patch.object(demo, "lookup", return_value=[taken]):
        assert resolve(session, demo, SOURCE, "MAPX", "CAD") is None

    assert _instruments(session) == ["MAPL_CAD"]


def test_saving_a_mapping_again_replaces_it_and_deleting_says_whether_it_existed(
    session: Session,
) -> None:
    add_instruments(session, "BRCH_CAD", "SPRC_CAD")
    save_mapping(session, SOURCE, "BIRCH", "CAD", "SPRC_CAD")
    save_mapping(session, SOURCE, "BIRCH", "CAD", "BRCH_CAD")

    assert [(m.source, m.symbol, m.currency, m.symbol_id) for m in mappings(session)] == [
        (SOURCE, "BIRCH", "CAD", "BRCH_CAD")
    ]
    assert delete_mapping(session, SOURCE, "BIRCH", "CAD") is True
    assert delete_mapping(session, SOURCE, "BIRCH", "CAD") is False


def test_a_mapping_never_crosses_currencies(session: Session) -> None:
    add_instruments(session, "MAPL_USD")
    session.add(SourceSymbol(source=SOURCE, symbol="MAPL", currency="CAD", symbol_id="MAPL_USD"))

    with pytest.raises(IntegrityError):
        session.flush()


def test_an_unlisted_instrument_is_inactive_and_never_fetched(
    session: Session, demo: DemoProvider
) -> None:
    with (
        patch.object(demo, "lookup", side_effect=ConnectionError),
        patch.object(demo, "quotes", side_effect=ConnectionError),
    ):
        symbol_id = ensure_instrument(session, demo, Unlisted("GONE", "CAD"))

        assert provider_symbols(session, demo) == {}

    instrument = session.get_one(Instrument, symbol_id)
    assert (instrument.symbol_id, instrument.active) == ("GONE_CAD", False)
    assert session.scalars(select(ProviderSymbol)).all() == []
    assert session.scalars(select(Quote)).all() == []


def test_adding_a_tracked_instrument_as_unlisted_leaves_it_as_it_is(
    session: Session, demo: DemoProvider
) -> None:
    ensure_instrument(session, demo, LISTINGS["DEMO:BRCH@CAD"])

    assert ensure_instrument(session, demo, Unlisted("BRCH", "CAD")) == "BRCH_CAD"

    instrument = session.get_one(Instrument, "BRCH_CAD")
    assert (instrument.display_name, instrument.active) == ("Birch Bank", True)
