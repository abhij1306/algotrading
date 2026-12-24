"""Seams of the order path over Postgres and the real Fyers adapter on `FakeBroker`: a
manage-only withdraw cancels resting entries only (Q2), and a sale's day stop is cancelled only
once the broker shows it cancelled, else it stays and the owner is told URGENT. A day order of an
earlier session that ended unseen is settled from the holdings, a sale left resting is told, and a
flatten sells what another sale left."""

from datetime import datetime, time, timedelta
from decimal import Decimal

import hat_db_builders as b
import pytest
from hat.fakes.broker import FakeBroker
from sqlalchemy import Connection, select, text
from sqlalchemy.orm import Session

from app.hat.engine.live_trades import BrokerFill, request_flatten, resolve_sale
from app.hat.engine.owner import OwnerCommand
from app.hat.execution.entry_cancel import EntryCancel
from app.hat.execution.fills import FillSync
from app.hat.execution.fyers_adapter import FyersHatBroker
from app.hat.execution.gtt_upkeep import GttUpkeep
from app.hat.execution.guard import ExecutionGuard
from app.hat.execution.manage import ManagerConfig, TradeManager
from app.hat.execution.mpp import MarketProtection
from app.hat.execution.position_desk import PositionDesk
from app.hat.execution.protect import ALERT_STOP_CANCEL_UNACKED, StopDesk
from app.hat.execution.tags import encode_tag
from app.hat.models import HatHoldingBaseline, HatOrder, HatPosition
from app.hat.notify import RecordingNotifier
from app.hat.risk.kill_ops import trip_kill
from app.hat.risk.sessions import SessionCalendar
from app.hat.telegram.render import URGENT_ALERTS
from app.hat.time import IST

pytestmark = pytest.mark.postgres

NOW = datetime.combine(b.TRADE_DAY, time(11, 0), tzinfo=IST)


def session_on(conn: Connection) -> Session:
    return b.session(conn, join_transaction_mode="create_savepoint")


def adapter(fake: FakeBroker) -> FyersHatBroker:
    return FyersHatBroker(fake, instruments=lambda: [("TCS", "NSE:TCS-EQ")])  # type: ignore[arg-type]


def _real_order(conn: Connection, w: dict, signal_id: object, **values: object) -> object:
    return b.order(conn, w, signal_id, is_virtual=False, status="placed", placed_at=NOW, **values)


def test_execution__a_withdraw_cancels_resting_entries_only(conn: Connection) -> None:
    """Q2: a manual kill's withdraw (`EntryCancel.withdraw`) cancels the bot's resting entry and
    leaves its resting day stop and GTT exits alone: no cancel of either reaches the broker."""
    w = b.world(conn)
    held = b.signal(conn, w)
    position = b.position(conn, w, held, is_virtual=False)
    stop = {"side": "sell", "position_id": position, "trigger_price": Decimal("95")}
    _real_order(conn, w, held, purpose="stop_day", order_type="sl_m", broker_order_id="S-1", **stop)
    _real_order(conn, w, held, purpose="stop_gtt", order_type="gtt", broker_order_id="G-1", **stop)
    entry = b.signal(conn, w, playbook="breakout")
    _real_order(conn, w, entry, purpose="entry", broker_order_id="E-1")
    fake = FakeBroker()
    with session_on(conn) as session:
        trip_kill(session, scope="bot", bot_id=w["bot"], reason="manual", now=NOW)
        assert EntryCancel(adapter(fake)).withdraw(session, w["account"], NOW) == 1
    assert fake.calls == [("cancel_order", "E-1")]


def _stop_row(status: int, tag: str) -> dict[str, object]:
    return {
        "id": "S-1",
        "orderTag": tag,
        "symbol": "NSE:TCS-EQ",
        "side": -1,
        "qty": 10,
        "filledQty": 0,
        "status": status,
        "productType": "CNC",
        "type": 3,
    }


def _desk(fake: FakeBroker, notifier: RecordingNotifier) -> StopDesk:
    return StopDesk(
        adapter(fake),
        ExecutionGuard(today=lambda: b.TRADE_DAY),
        positions=PositionDesk(),
        tick_for=lambda _s, _p: Decimal("0.05"),
        notifier=notifier,
        sleep=lambda _s: None,
    )


def test_execution__a_sales_stop_is_cancelled_only_once_the_broker_shows_it(
    conn: Connection,
) -> None:
    """Stop-to-market is cancel, then sell: `make_room` frees the shares only once the book
    shows the day stop cancelled. With no acknowledgement in the bounded wait it holds the sale
    back, keeps the stop working on HAT's book and raises URGENT `stop.cancel_unacked`; nothing
    is placed either way (the sale is the caller's, after a True)."""
    w = b.world(conn)
    held = b.signal(conn, w)
    position = b.position(conn, w, held, is_virtual=False)
    tag = encode_tag(held, "stop_day", 0)
    row_id = _real_order(
        conn,
        w,
        held,
        purpose="stop_day",
        side="sell",
        order_type="sl_m",
        broker_order_id="S-1",
        position_id=position,
        trigger_price=Decimal("95"),
        tag=tag,
    )
    fake = FakeBroker(orders=[_stop_row(6, tag)])
    notifier = RecordingNotifier()
    with session_on(conn) as session:
        desk = _desk(fake, notifier)
        assert not desk.make_room(session, position, 0, NOW)
        row = session.get(HatOrder, row_id)
        assert row is not None
        assert row.status == "placed"
        assert [code for code, _, _ in notifier.alerts] == [ALERT_STOP_CANCEL_UNACKED]
        assert ALERT_STOP_CANCEL_UNACKED in URGENT_ALERTS
        assert ("cancel_order", "S-1") in fake.calls
        assert not any(name.startswith("place") for name, _ in fake.calls)

        fake.orders = [_stop_row(1, tag)]
        assert desk.make_room(session, position, 0, NOW)
        session.refresh(row)
        assert row.status == "cancelled"
        assert not any(name.startswith("place") for name, _ in fake.calls)


def test_execution__a_stop_lost_to_an_unanswered_cancel_is_placed_again(
    conn: Connection,
) -> None:
    """The cancel's answer is lost and no read shows the stop: the sale waits, URGENT
    `stop.cancel_unacked` goes, and the stop is restored. Asked to modify to its own trigger, the
    broker refuses (the stop is gone), so the row ends cancelled and `protect` places a new stop."""
    w = b.world(conn)
    held = b.signal(conn, w)
    position = b.position(conn, w, held, is_virtual=False)
    row_id = _real_order(
        conn,
        w,
        held,
        purpose="stop_day",
        side="sell",
        order_type="sl_m",
        broker_order_id="S-1",
        position_id=position,
        trigger_price=Decimal("95"),
        tag=encode_tag(held, "stop_day", 0),
    )
    fake = FakeBroker(
        orders=[],
        cancel_reply={"s": "error", "message": "Fyers cancel timeout/unavailable"},
        modify_reply={"s": "error", "message": "Order already cancelled"},
    )
    notifier = RecordingNotifier()
    with session_on(conn) as session:
        assert not _desk(fake, notifier).make_room(session, position, 0, NOW)
        row = session.get(HatOrder, row_id)
        assert row is not None
        assert row.status == "cancelled"
        assert [code for code, _, _ in notifier.alerts][0] == ALERT_STOP_CANCEL_UNACKED
        names = [name for name, _ in fake.calls]
        assert names.index("cancel_order") < names.index("modify_order")
        assert any(name.startswith("place") for name in names[names.index("modify_order") :])


NEXT_DAY = b.TRADE_DAY + timedelta(days=1)


def _at(hour: int, minute: int, day: object = b.TRADE_DAY) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=IST)  # type: ignore[arg-type]


CALENDAR = SessionCalendar.from_rows(
    [(day, True, _at(9, 15, day), _at(15, 30, day)) for day in (b.TRADE_DAY, NEXT_DAY)]
)


class _Held:
    """An open real position of 100 TCS shares (stop 95) and its account's `TradeManager` over
    `FakeBroker`; `now` is the clock everything reads."""

    def __init__(self, conn: Connection, now: datetime) -> None:
        self.conn, self.at = conn, now
        self.w = b.world(conn)
        conn.execute(
            text("update hat_instrument set symbol = 'TCS' where id = :i"),
            {"i": self.w["instrument"]},
        )
        self.signal = b.signal(conn, self.w, state="Open", qty=100)
        self.position = b.position(conn, self.w, self.signal, is_virtual=False, qty_open=100)
        self.fake = FakeBroker()
        self.notifier = RecordingNotifier()
        broker = adapter(self.fake)
        guard = ExecutionGuard(today=lambda: self.at.astimezone(IST).date())
        desk = StopDesk(
            broker,
            guard,
            positions=PositionDesk(clock=self),
            tick_for=lambda _s, _p: Decimal("0.05"),
            calendar=CALENDAR,
            notifier=self.notifier,
            sleep=lambda _s: None,
        )
        upkeep = GttUpkeep(desk)
        mpp = MarketProtection(broker, desk, self.notifier)
        fills = FillSync(broker, desk, self.notifier, mpp=mpp, upkeep=upkeep, clock=self)
        config = ManagerConfig(upkeep, notifier=self.notifier, sending=self)
        self.manager = TradeManager(broker, guard, desk, fills, config, calendar=CALENDAR)

    def now(self) -> datetime:
        return self.at

    def order(self, purpose: str, broker_id: str, qty: int = 100) -> str:
        """A live sale or day stop sent at 10:01 on the trade day; its tag."""
        tag = encode_tag(self.signal, purpose, 0)  # type: ignore[arg-type]
        stop = purpose == "stop_day"
        b.order(
            self.conn,
            self.w,
            self.signal,
            is_virtual=False,
            status="placed",
            placed_at=_at(10, 1),
            purpose=purpose,
            side="sell",
            order_type="SL-M" if stop else "MARKET",
            trigger_price=Decimal(95) if stop else None,
            qty=qty,
            broker_order_id=broker_id,
            position_id=self.position,
            tag=tag,
        )
        return tag

    def owner_holds(self, qty: int) -> None:
        b.add(
            self.conn,
            HatHoldingBaseline,
            broker_account_id=self.w["account"],
            symbol="TCS",
            recorded_at=_at(10, 15),
            qty=qty,
        )

    def holdings(self, qty: int) -> None:
        self.fake.holdings = [
            {"symbol": "NSE:TCS-EQ", "quantity": qty, "costPrice": 100, "ltp": 90}
        ]

    def sync(self, session: Session) -> None:
        self.manager.sync(session, self.w["account"], self.at)
        session.expire_all()

    def orders(self, session: Session) -> dict[str, tuple[str, int]]:
        rows = session.scalars(select(HatOrder).where(HatOrder.position_id == self.position))
        return {row.purpose: (row.status, row.qty) for row in rows}

    def alerts(self) -> list[tuple[str, object]]:
        return [(code, detail.get("code")) for code, _day, detail in self.notifier.alerts]


@pytest.mark.parametrize("purpose", ["stop_day", "exit_full"])
@pytest.mark.parametrize(
    ("held", "own", "status", "open_qty"),
    [
        (100, 0, "expired", 100),  # never sold: a GTT covers it before the open
        (0, 0, "filled", 0),  # sold while HAT was down
        (150, 50, "expired", 100),  # the owner's 50 are not HAT's
        (100, 100, "filled", 0),  # sold: the 100 still held are the owner's
    ],
)
def test_execution__a_day_order_that_ended_unseen_is_settled_from_the_holdings(
    conn: Connection, purpose: str, held: int, own: int, status: str, open_qty: int
) -> None:
    """HAT was down when yesterday's day stop or sale ended, and today's order book does not show
    it: it neither counts as protection nor holds the stops and exits back."""
    rig = _Held(conn, _at(8, 41, NEXT_DAY) if open_qty else _at(9, 15, NEXT_DAY))
    rig.order(purpose, "X-1")
    rig.owner_holds(own)
    rig.holdings(held)
    with session_on(conn) as session:
        rig.sync(session)
        orders = rig.orders(session)
        assert orders[purpose] == (status, 100)
        position = session.get(HatPosition, rig.position)
        assert position is not None
        assert position.qty_open == open_qty
        assert orders.get("stop_gtt") == (("placed", 100) if open_qty else None)
        if status == "filled":
            assert ("sale.settled_from_holdings", "sold") in rig.alerts()


def test_execution__shares_missing_from_the_holdings_before_the_open_are_not_taken_as_sold(
    conn: Connection,
) -> None:
    """A holdings book not refreshed yet at 08:41 changes nothing; the read after the open does."""
    rig = _Held(conn, _at(8, 41, NEXT_DAY))
    rig.order("stop_day", "X-1")
    rig.owner_holds(0)
    with session_on(conn) as session:
        rig.sync(session)
        assert rig.orders(session) == {"stop_day": ("placed", 100)}
        assert rig.alerts() == []
        rig.at = _at(9, 15, NEXT_DAY)
        rig.holdings(100)
        rig.sync(session)
        assert "sale.settled_from_holdings" not in [code for code, _ in rig.alerts()]
        position = session.get(HatPosition, rig.position)
        assert position is not None
        assert position.qty_open == 100


def test_execution__an_unseen_order_changes_nothing_while_the_owners_shares_are_unknown(
    conn: Connection,
) -> None:
    """No holding baseline: no stop and no sale goes out (either could sell the owner's shares),
    the owner is told, and the contract note booked as no fill frees the position."""
    rig = _Held(conn, _at(9, 30, NEXT_DAY))
    tag = rig.order("stop_day", "X-1")
    rig.holdings(100)
    with session_on(conn) as session:
        rig.sync(session)
        report = rig.manager.flatten(session, rig.w["account"], rig.at)
        assert (report.sent, report.waiting) == (0, 1)
        assert rig.orders(session) == {"stop_day": ("placed", 100)}
        assert not any(name.startswith("place") for name, _ in rig.fake.calls)
        assert ("stop.not_placed", "earlier_order_unsettled") in rig.alerts()

        evening = _at(20, 0, NEXT_DAY)
        owner = OwnerCommand(chat_id=1, now=evening, calendar=CALENDAR)
        no_fill = BrokerFill(0, Decimal(0), "N1", _at(15, 30))
        resolve_sale(session, tag, no_fill, "N1", owner)
        rig.at = evening
        rig.sync(session)
        assert rig.orders(session) == {"stop_day": ("expired", 100), "stop_gtt": ("placed", 100)}


def _sale_row(tag: str, status: int, qty: int, filled: int) -> dict[str, object]:
    row = {**_stop_row(status, tag), "id": "X-1", "qty": qty, "filledQty": filled, "type": 2}
    return {**row, "limitPrice": 94}


def test_execution__a_sale_left_resting_is_told_once(conn: Connection) -> None:
    """With the re-send off a market sale resting unfilled is left alone, but never silently."""
    rig = _Held(conn, _at(10, 5))
    rig.fake.orders = [_sale_row(rig.order("exit_full", "X-1"), 6, 100, 0)]
    with session_on(conn) as session:
        rig.sync(session)
        rig.sync(session)
        assert rig.alerts() == [("sale.unfilled", "sale_resting")]
        assert not any(name.startswith(("place", "cancel")) for name, _ in rig.fake.calls)


def test_execution__a_flatten_sells_what_another_sale_left(conn: Connection) -> None:
    """`/flatten` while a partial exit works: the rest is sold once that sale's fills are booked,
    never while the trade book lags it (the open quantity still counts the shares it sold)."""
    rig = _Held(conn, _at(11, 0))
    tag = rig.order("exit_partial", "X-1", qty=33)
    rig.fake.orders = [_sale_row(tag, 6, 33, 0)]
    with session_on(conn) as session:
        report = rig.manager.flatten(session, rig.w["account"], rig.at)
        assert (report.positions, report.sent, report.waiting) == (1, 0, 1)

        rig.fake.orders = [_sale_row(tag, 2, 33, 33)]
        rig.at = _at(11, 1)
        rig.sync(session)
        assert "flatten" not in rig.orders(session)  # the trade book has not shown the sale yet

        trade = {"tradeNumber": "T-1", "orderNumber": "X-1", "orderTag": tag, "tradedQty": 33}
        trade |= {"symbol": "NSE:TCS-EQ", "side": -1, "tradePrice": 105}
        rig.fake.tradebook = [trade]
        rig.at = _at(11, 2)
        rig.sync(session)
        assert rig.orders(session)["flatten"] == ("placed", 67)


def test_execution__an_earlier_order_waits_for_todays_unbooked_sale(conn: Connection) -> None:
    """Yesterday's dead day stop while today's sale is filled but not in the trade book: shares it
    sold are not taken as the stop's, or they would be counted twice."""
    rig = _Held(conn, _at(10, 5, NEXT_DAY))
    rig.order("stop_day", "S-1")
    rig.owner_holds(0)
    rig.holdings(67)
    owners = _sale_row("", 2, 33, 33) | {"orderTag": ""}  # a sale HAT has no fill for
    rig.fake.orders = [owners]
    with session_on(conn) as session:
        rig.sync(session)
        position = session.get(HatPosition, rig.position)
        assert position is not None
        assert (position.qty_open, rig.orders(session)["stop_day"][0]) == (100, "placed")


def test_execution__two_positions_that_may_have_sold_are_left_to_the_owner(
    conn: Connection,
) -> None:
    rig = _Held(conn, _at(9, 30, NEXT_DAY))
    rig.order("stop_day", "S-1")
    rig.owner_holds(0)
    rig.holdings(100)  # of 200: one of the two stops sold
    first = rig.position
    rig.signal = b.signal(conn, rig.w, state="Open", qty=100, playbook="breakout")
    rig.position = b.position(conn, rig.w, rig.signal, is_virtual=False, qty_open=100)
    rig.order("stop_day", "S-2")
    with session_on(conn) as session:
        rig.sync(session)
        for position_id in (first, rig.position):
            position = session.get(HatPosition, position_id)
            assert position is not None
            assert position.qty_open == 100
        codes = [code for code, _ in rig.alerts()]
        assert codes.count("stop.not_placed") == 2
        assert not any(name.startswith("place") for name, _ in rig.fake.calls)


def test_execution__late_trades_of_a_gtt_sale_that_ended_short_are_booked(
    conn: Connection,
) -> None:
    """A triggered GTT's sale sells 33 and ends, its trades lagging: the GTT ends with it, a
    flatten waits, and once the trades show it sells the 67 left."""
    rig = _Held(conn, _at(11, 0))
    tag = encode_tag(rig.signal, "stop_gtt", 0)  # type: ignore[arg-type]
    b.order(
        conn,
        rig.w,
        rig.signal,
        is_virtual=False,
        status="placed",
        placed_at=_at(10, 1),
        purpose="stop_gtt",
        side="sell",
        order_type="SL",
        price=Decimal("94.05"),
        trigger_price=Decimal(95),
        qty=100,
        broker_order_id="G-1",
        position_id=rig.position,
        tag=tag,
    )
    child = {**_sale_row("", 1, 100, 33), "orderTag": "", "type": 1, "limitPrice": 94.05}
    rig.fake.orders = [child]
    with session_on(conn) as session:
        position = session.get(HatPosition, rig.position)
        assert position is not None
        request_flatten(session, position, rig.at)
        session.commit()
        for minute in (1, 2):
            rig.at = _at(11, minute)
            rig.sync(session)
            assert "flatten" not in rig.orders(session)
        trade = {"tradeNumber": "T-1", "orderNumber": "X-1", "orderTag": "", "tradedQty": 33}
        rig.fake.tradebook = [trade | {"symbol": "NSE:TCS-EQ", "side": -1, "tradePrice": 94.05}]
        rig.fake.orders = [child]
        rig.at = _at(11, 3)
        rig.sync(session)
        assert rig.orders(session)["flatten"] == ("placed", 67)
