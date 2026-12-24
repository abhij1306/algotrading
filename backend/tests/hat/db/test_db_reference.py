"""DB checks for the reference tables."""

import hat_db_builders as b
import hat_db_rules as rules
import pytest
from sqlalchemy import Connection, text

from app.hat.data.instrument_names import instrument_symbols, instruments_named

pytestmark = pytest.mark.postgres


@pytest.mark.postgres
def test_reference__instrument_unique(conn: Connection) -> None:
    rules.check_reference__instrument_unique(conn)


@pytest.mark.postgres
def test_reference__broker_symbol_unique(conn: Connection) -> None:
    rules.check_reference__broker_symbol_unique(conn)


@pytest.mark.postgres
def test_reference__corporate_action_unique(conn: Connection) -> None:
    rules.check_reference__corporate_action_unique(conn)


@pytest.mark.postgres
def test_reference__announcement_guid_unique(conn: Connection) -> None:
    rules.check_reference__announcement_guid_unique(conn)


@pytest.mark.postgres
def test_reference__band_pct_check(conn: Connection) -> None:
    rules.check_reference__band_pct_check(conn)


@pytest.mark.postgres
def test_reference__instrument_names_read_both_ways(conn: Connection) -> None:
    """The fill sync, the reconciliation and the entry watch read names through these: a lookup
    that finds a row returns it."""
    instrument_id = b.world(conn)["instrument"]
    symbol = conn.execute(
        text("SELECT symbol FROM hat_instrument WHERE id = :id"), {"id": instrument_id}
    ).scalar_one()
    with b.session(conn, join_transaction_mode="create_savepoint") as session:
        assert instrument_symbols(session, [instrument_id]) == {instrument_id: symbol}
        assert instruments_named(session, [symbol]) == {instrument_id: symbol}
