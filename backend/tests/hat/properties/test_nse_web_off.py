"""NSE's web off (`nse_web`), the bhavcopy MCP's bars (`mcp_bars`) and the MCP transport over
replicas without affinity. Small hand-built inputs; nothing reaches a network."""

from __future__ import annotations

import json
import random
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from app.hat.data import mcp_bars, nse_web
from app.hat.data.fyers_master import fyers_listings
from app.hat.data.mcp_client import HttpTransport, McpTransportError

DAY = date(2026, 10, 30)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.nseindia.com/api/holiday-master?type=trading",
        "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
        "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
        "https://NSEINDIA.COM./x",
        "https://www.niftyindices.com/Backpage/getTotalReturnIndexString",
    ],
)
def test_nse_web_is_refused_unless_switched_on(url: str) -> None:
    """Harm: one request from this machine to a host NSE blocks (the owner's rule)."""
    assert nse_web.refused(url, {})
    assert nse_web.refused(url, {"HAT_NSE_WEB": "no"})
    with pytest.raises(nse_web.NseWebOffError):
        nse_web.guard(url, {})
    assert not nse_web.refused(url, {"HAT_NSE_WEB": "1"})


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.nseindia.in/bhavcopy/cm/mcp",
        "https://public.fyers.in/sym_details/NSE_CM.csv",
        "https://notnseindia.com/x",
        "https://nseindia.com.example/x",
    ],
)
def test_other_hosts_pass_the_guard(url: str) -> None:
    nse_web.guard(url, {})


FYERS = (
    "101,RELIANCE LTD,0,1,0.1,INE002A01018,s,d,,NSE:RELIANCE-EQ,10,10,1,RELIANCE,1\n"
    "102,3I INFOTECH,0,1,0.01,INE748C01038,s,d,,NSE:3IINFOLTD-BE,10,10,2,3IINFOLTD,2\n"
    "103,SOME FUT,0,1,0.1,XX,s,d,,NSE:NIFTY-INDEX,10,10,3,NIFTY,3\n"
    "104,A GSEC,0,1,0.1,IN0020230085,s,d,,NSE:GS2033-GS,10,10,4,GS2033,4\n"
)


def test_fyers_master_gives_the_isin_of_each_equity_symbol_and_series() -> None:
    listed = fyers_listings(FYERS)
    assert listed == {("RELIANCE", "EQ"): "INE002A01018", ("3IINFOLTD", "BE"): "INE748C01038"}
    isin_of = mcp_bars.isin_lookup(listed, {"OLDCO": "INE000X01011", "RELIANCE": "INE999Z01019"})
    assert isin_of("RELIANCE", "EQ") == "INE002A01018"  # the master's, over the stored one
    assert isin_of("3IINFOLTD", "EQ") == "INE748C01038"  # a series move the master lags
    assert isin_of("OLDCO", "BZ") == "INE000X01011"  # not in the master: the last session's
    assert isin_of("NEWCO", "EQ") is None
    assert mcp_bars.universe(listed, {"OLDCO": "x"}) == ["3IINFOLTD", "OLDCO", "RELIANCE"]


def test_a_fyers_master_that_lost_the_market_is_refused() -> None:
    """Harm: a changed or broken master (no CSV, other columns) read as a market with fewer
    stocks, the dropped ones never asked of the MCP."""
    from app.hat.data.fyers_master import master_refused

    listed = fyers_listings(FYERS)
    assert master_refused(listed, ["INE002A01018", "INE748C01038"]) is None
    assert master_refused(fyers_listings("<html>Access Denied</html>"), []) == (
        "fyers_master_unreadable: no equity listing"
    )
    shifted = "\n".join(",".join(r.split(",")[1:]) for r in FYERS.splitlines())  # a column less
    assert master_refused(fyers_listings(shifted), ["INE002A01018"]) is not None
    many = [f"INE{i:03d}Z01018" for i in range(10)]
    assert master_refused(listed, many) == "fyers_master_short: 0 of the last session's 10 ISINs"


def _row(symbol: str, series: str = "EQ", day: str = "2026-10-30", **kw: object) -> dict:
    row = {
        "symbol": symbol,
        "series": series,
        "open": 100.0,
        "high": 105.5,
        "low": 99.05,
        "close": 104.0,
        "prevClose": 100.0,
        "volume": 1000,
        "totalTradedValue": 103456.78,
        "date": day,
    }
    return {**row, **kw}


def test_mcp_rows_are_read_as_the_bhavcopy_parser_reads_a_file() -> None:
    """The equity series only, the session's date, an ISIN, the row check, one row per ISIN by
    series rank. Harm: a bar the archive file would not give (a debt series, a wrong day, a high
    below the close) stored as raw, which is never rewritten."""
    isins = {"AAA": "INE000A01011", "BBB": "INE000B01011", "CCC": "INE000C01011"}
    rows = [
        _row("AAA"),
        _row("AAA", "BL", close=104.5, high=105.5),  # a block window: EQ ranks first
        _row("BBB", "N1"),  # a debt series
        _row("BBB", day="2026-10-29"),
        _row("CCC", high=103.0),  # high below the close
        _row("DDD"),  # no ISIN
    ]
    day = mcp_bars.parse_mcp_day(DAY, rows, lambda s, _r: isins.get(s))
    parsed = day.parsed
    assert [(r.symbol, r.series) for r in parsed.rows] == [("AAA", "EQ")]
    bar = parsed.rows[0]
    assert (bar.isin, bar.open, bar.low, bar.close) == (
        "INE000A01011",
        Decimal("100"),
        Decimal("99.05"),
        Decimal("104"),
    )
    assert bar.traded_value == Decimal("103456.78")
    assert (parsed.skipped_series, parsed.wrong_date, parsed.invalid) == (1, 1, 1)
    assert parsed.other_series == 1
    assert day.unmapped == [("DDD", "EQ")]


def test_a_stock_that_traded_the_session_before_is_missing_only_with_a_reason() -> None:
    """Checked by name, not count. Explained: the MCP's history of the symbol holds the session
    before (so today it did not trade), or the MCP does not know the symbol and Fyers no longer
    lists the ISIN (it left the market). Harm: a stock the MCP lost dropped from a session that
    is stored for good and never asked again."""
    before = date(2026, 10, 29)
    previous = {
        "INE000A01011": "AAA",  # traded today
        "INE000B01011": "BBB",  # no trade today: its history has the day before
        "INE000C01011": "CCC",  # delisted: the MCP does not know it, Fyers no longer lists it
        "INE000D01011": "DDD",  # lost: the MCP does not know it, Fyers still lists it
        "INE000E01011": "EEE",  # lost: its history lacks the day before
    }
    seen = {"AAA": {before, DAY}, "BBB": {before}, "EEE": {date(2026, 10, 28)}}
    listed = {"INE000A01011", "INE000B01011", "INE000D01011", "INE000E01011"}
    lost = mcp_bars.unexplained(previous, {"INE000A01011"}, seen, before, listed)
    assert lost == [("INE000D01011", "DDD"), ("INE000E01011", "EEE")]
    assert mcp_bars.unexplained(previous, set(previous), seen, before, listed) == []


def test_the_bhavcopy_mcp_has_a_public_default_and_can_be_turned_off() -> None:
    """Harm: an update that cannot fetch bars until the owner edits .env, or no way to stop it."""
    from app.hat.data.mcp_client import DEFAULT_ENDPOINTS, SERVER_BHAVCOPY, endpoints_from_env

    default = DEFAULT_ENDPOINTS[SERVER_BHAVCOPY]
    assert endpoints_from_env({}) == {SERVER_BHAVCOPY: default}
    assert endpoints_from_env({"HAT_MCP_BHAVCOPY_URL": " "}) == {SERVER_BHAVCOPY: default}
    assert endpoints_from_env({"HAT_MCP_BHAVCOPY_URL": "http://x.invalid"}) == {
        SERVER_BHAVCOPY: "http://x.invalid"
    }
    assert endpoints_from_env({"HAT_MCP_BHAVCOPY_URL": "off"}) == {}
    assert not nse_web.refused(default, {})


def test_a_session_is_whole_only_near_the_last_sessions_size() -> None:
    """Harm: a partition written while the MCP has loaded part of the day's bhavcopy (raw bars
    are immutable)."""
    assert mcp_bars.whole(2952, 2950)
    assert mcp_bars.whole(2700, 2950)
    assert not mcp_bars.whole(2600, 2950)
    assert not mcp_bars.whole(0, None)
    assert mcp_bars.whole(10, None)


def test_one_call_reaches_back_at_most_three_months() -> None:
    assert mcp_bars.months_for(DAY, DAY) == 1
    assert mcp_bars.months_for(date(2026, 9, 1), DAY) == 3
    with pytest.raises(ValueError, match="mcp_span_too_long"):
        mcp_bars.months_for(date(2026, 7, 1), DAY)


def test_rows_are_grouped_by_their_own_date() -> None:
    answers = {"BBB": [_row("BBB")], "AAA": [_row("AAA", day="2026-10-29"), _row("AAA")]}
    by_day = mcp_bars.rows_by_day(answers)
    assert [r["symbol"] for r in by_day[DAY]] == ["AAA", "BBB"]
    assert [r["symbol"] for r in by_day[date(2026, 10, 29)]] == ["AAA"]


class Replicas:
    """Two replicas behind one address, each request to one of them in turn: a session lives
    only on the replica that opened it, and a request for it elsewhere answers 404 (as the NSE
    servers did on 2026-11-02, about half of all requests). Each request goes to a replica at
    random (seeded)."""

    class Response:
        def __init__(self, status: int, text: str = "", headers: dict | None = None) -> None:
            self.status_code, self.text, self.headers = status, text, headers or {}

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)  # noqa: S311 - a seeded routing fixture
        self.sessions: dict[str, int] = {}
        self.requests = 0

    def post(
        self, _url: str, *, json: Mapping[str, Any], headers: Mapping[str, str], **_k: object
    ) -> Replicas.Response:
        self.requests += 1
        replica = self.rng.randrange(2)
        method, session = json.get("method"), headers.get("Mcp-Session-Id")
        if method == "initialize":
            opened = f"r{replica}-{len(self.sessions)}"
            self.sessions[opened] = replica
            body = {"jsonrpc": "2.0", "id": json["id"], "result": {"protocolVersion": "x"}}
            return self.Response(200, _text(body), {"mcp-session-id": opened})
        if self.sessions.get(session) != replica:
            return self.Response(404)
        if method == "notifications/initialized":
            return self.Response(202)
        result = {"content": [{"type": "text", "text": _text({"ok": True})}], "isError": False}
        return self.Response(200, _text({"jsonrpc": "2.0", "id": json["id"], "result": result}))


def _text(value: object) -> str:
    return json.dumps(value)


@pytest.mark.parametrize("seed", range(5))
def test_calls_succeed_across_replicas_on_pooled_sessions(seed: int) -> None:
    """Harm: half the day's calls lost to another replica's 404, the bars of a session never
    whole, or hours of retries."""
    server = Replicas(seed)
    transport = HttpTransport({"nse-bhavcopy": "http://fixture.invalid"}, post=server.post)
    answered = 0
    for _ in range(200):
        try:
            answered += transport.call("nse-bhavcopy", "get_stock_history", {}) == {"ok": True}
        except McpTransportError:
            pass  # the client's retries take the rare call every session missed
    assert answered >= 195
    assert 1 <= transport.pool_size("nse-bhavcopy") <= 4
    assert len(server.sessions) <= 40  # sessions are reused, not opened per call


def test_a_call_fails_when_no_session_is_ever_found() -> None:
    def post(_url: str, *, json: Mapping[str, Any], **_k: object) -> Replicas.Response:
        if json.get("method") == "initialize":
            body = {"jsonrpc": "2.0", "id": json["id"], "result": {}}
            return Replicas.Response(200, _text(body), {"mcp-session-id": "s"})
        return Replicas.Response(404)

    transport = HttpTransport({"nse-bhavcopy": "http://fixture.invalid"}, post=post)
    with pytest.raises(McpTransportError):
        transport.call("nse-bhavcopy", "get_stock_history", {})


class Stateless:
    """A server that keeps no sessions (NSE's since December 2026): `initialize` answers 200
    with no session id and any replica answers `tools/call` sent with no session header; a
    call that carries one is refused, as a stateless server has no such session."""

    def __init__(self) -> None:
        self.methods: list[str] = []
        self.sent_session = False

    def post(
        self, _url: str, *, json: Mapping[str, Any], headers: Mapping[str, str], **_k: object
    ) -> Replicas.Response:
        self.methods.append(str(json.get("method")))
        if "Mcp-Session-Id" in headers:
            self.sent_session = True
            return Replicas.Response(400)
        if json.get("method") == "initialize":
            body = {"jsonrpc": "2.0", "id": json["id"], "result": {"protocolVersion": "x"}}
            return Replicas.Response(200, _text(body))
        result = {"content": [{"type": "text", "text": _text({"ok": True})}], "isError": False}
        return Replicas.Response(200, _text({"jsonrpc": "2.0", "id": json["id"], "result": result}))


def test_a_stateless_server_is_called_without_a_session() -> None:
    """Harm: every bars call failing `mcp_transport` because the server gave no session id."""
    server = Stateless()
    transport = HttpTransport({"nse-bhavcopy": "http://fixture.invalid"}, post=server.post)
    for _ in range(20):
        assert transport.call("nse-bhavcopy", "get_stock_history", {}) == {"ok": True}
    assert server.methods == ["initialize"] + ["tools/call"] * 20  # one handshake, no misses
    assert not server.sent_session
    assert transport.is_stateless("nse-bhavcopy")
    assert transport.pool_size("nse-bhavcopy") == 0


def test_a_failed_stateless_call_initializes_again() -> None:
    """A server that turns stateful again gets sessions on the next call."""
    stateful = Replicas(0)
    stateless = Stateless()
    server = {"now": stateless.post}

    def post(url: str, **k: object) -> Replicas.Response:
        return server["now"](url, **k)

    transport = HttpTransport({"nse-bhavcopy": "http://fixture.invalid"}, post=post)
    assert transport.call("nse-bhavcopy", "get_stock_history", {}) == {"ok": True}
    server["now"] = stateful.post
    with pytest.raises(McpTransportError):  # the sessionless call another server refuses
        transport.call("nse-bhavcopy", "get_stock_history", {})
    assert not transport.is_stateless("nse-bhavcopy")
    answered = 0
    for _ in range(20):
        try:
            answered += transport.call("nse-bhavcopy", "get_stock_history", {}) == {"ok": True}
        except McpTransportError:
            pass
    assert answered >= 18
    assert 1 <= transport.pool_size("nse-bhavcopy") <= 4


@pytest.mark.parametrize("failure", ["network", "rpc_error"])
def test_any_failed_stateless_call_initializes_again(failure: str) -> None:
    """A stateless call that fails without an HTTP error (the network, or a 200 answer that is
    a JSON-RPC error) also makes the next call initialize again."""
    stateless = Stateless()
    broken = {"on": False}

    def post(url: str, **k: Any) -> Replicas.Response:  # noqa: ANN401 - the fixture's kwargs
        if broken["on"] and k["json"].get("method") == "tools/call":
            broken["on"] = False
            if failure == "network":
                raise ConnectionError("reset")
            body = {"jsonrpc": "2.0", "id": k["json"]["id"], "error": {"code": -32000}}
            return Replicas.Response(200, _text(body))
        return stateless.post(url, **k)

    transport = HttpTransport({"nse-bhavcopy": "http://fixture.invalid"}, post=post)
    assert transport.call("nse-bhavcopy", "get_stock_history", {}) == {"ok": True}
    broken["on"] = True
    with pytest.raises(McpTransportError):
        transport.call("nse-bhavcopy", "get_stock_history", {})
    assert not transport.is_stateless("nse-bhavcopy")
    assert transport.call("nse-bhavcopy", "get_stock_history", {}) == {"ok": True}
    assert stateless.methods.count("initialize") == 2


MUHURAT = date(2026, 11, 8)  # a Sunday session the MCP carries no row of
FRI, MON, TUE = date(2026, 11, 6), date(2026, 11, 9), date(2026, 11, 10)


def test_a_session_with_no_row_while_a_later_one_is_whole_is_absent() -> None:
    """Harm: a session the MCP never carries holds every later session's bars up for good; or a
    session the MCP has not loaded yet (no later one either) is given up as absent."""
    assert mcp_bars.absent(MUHURAT, {FRI: 2950, MON: 2940}, 2950)
    assert mcp_bars.absent(MUHURAT, {MON: 2940, TUE: 10}, 2950)  # one later session is enough
    assert not mcp_bars.absent(MUHURAT, {MUHURAT: 5, MON: 2940}, 2950)  # some rows: not whole
    assert not mcp_bars.absent(MUHURAT, {FRI: 2950}, 2950)  # nothing later: not loaded yet
    assert not mcp_bars.absent(MUHURAT, {MON: 100}, 2950)  # the later one is partial too


def test_a_session_built_from_a_handed_file_is_never_the_comparison_base() -> None:
    """The stocks missing on a day are judged against the latest session the MCP answered: a
    session from a handed file (no MCP row) would make every stock look lost."""
    answered = {FRI, MON}
    assert mcp_bars.comparison_day([FRI, MUHURAT], MON, answered) == FRI
    assert mcp_bars.comparison_day([FRI, MUHURAT, MON], TUE, answered) == MON
    assert mcp_bars.comparison_day([MUHURAT], MON, answered) is None


def test_the_fetch_reaches_two_stored_sessions_back() -> None:
    stored = {date(2026, 11, 5), FRI}
    assert mcp_bars.window_start(MON, stored) == date(2026, 11, 5)
    assert mcp_bars.window_start(MON, set()) == MON


def test_a_hole_too_old_for_one_window_is_manual_and_a_long_stop_still_refused() -> None:
    """A hole the MCP cannot reach any more is left to the owner's file, the newer sessions
    asked for; a long run of new sessions is still the archive tools' (history_cli)."""
    stored = {date(2026, 6, 4), date(2026, 6, 5), date(2026, 12, 11), date(2026, 12, 14)}
    late, first = mcp_bars.split_late([date(2026, 6, 8), date(2026, 12, 15)], stored)
    assert late == [date(2026, 6, 8)]
    assert first == date(2026, 12, 11)  # the two stored sessions before 2026-12-15
    near = {date(2026, 11, 5), FRI, date(2026, 12, 14)}
    assert mcp_bars.split_late([MUHURAT, date(2026, 12, 15)], near) == ([], date(2026, 11, 5))
    with pytest.raises(ValueError, match="mcp_span_too_long"):
        mcp_bars.split_late([date(2026, 6, 8), date(2026, 12, 15)], {date(2026, 6, 5)})


def test_a_handed_bhavcopy_is_named_and_read_as_the_archive_build_reads_it() -> None:
    """The file the owner downloads for the Muhurat session parses through the archive build's
    parser (UDiFF on a Sunday too)."""
    from hat_bhav_support import render_udiff

    from app.hat.data.bhavcopy import BhavRow, parse_bhavcopy
    from app.hat.data.update import hand

    wanted = hand.bhavcopy(MUHURAT)
    assert wanted.name == "BhavCopy_NSE_CM_0_0_0_20261108_F_0000.csv.zip"
    assert wanted.url == (
        "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_20261108_F_0000.csv.zip"
    )
    d = Decimal
    row = BhavRow(
        MUHURAT,
        "INE002A01018",
        "EQ",
        "RELIANCE",
        d(1321),
        d(1326),
        d(1319),
        d(1324),
        d(1320),
        9,
        d(12000),
    )
    parsed = parse_bhavcopy(MUHURAT, render_udiff(MUHURAT, [row], other_series=2))
    assert [(r.isin, r.close, r.prev_close) for r in parsed.rows] == [
        ("INE002A01018", d(1324), d(1320))
    ]
    assert parsed.skipped_series == 2


def test_a_symbol_whose_call_failed_is_asked_once_more() -> None:
    """Harm: one random MCP failure in some 3,000 calls holds every session's bars up."""
    from app.hat.data.mcp_client import CODE_NO_DATA, CODE_TRANSPORT, McpError

    class Flaky:
        def __init__(self, fails: dict[str, int]) -> None:
            self.fails, self.asked = fails, []

        def stock_history(self, symbol: str, _end: date, _months: int) -> list[dict]:
            self.asked.append(symbol)
            if symbol == "GONE":
                raise McpError(CODE_NO_DATA, attempts=1)
            if self.fails.get(symbol, 0) > 0:
                self.fails[symbol] -= 1
                raise McpError(CODE_TRANSPORT, attempts=4)
            return [{"date": MON.isoformat(), "symbol": symbol}]

        def map_calls(self, work: list) -> list:
            return [w() for w in work]

    client = Flaky({"SAMHI": 1, "DOWN": 9})
    got = mcp_bars.fetch_history(client, ["DOWN", "GONE", "RELIANCE", "SAMHI"], FRI, MON)  # type: ignore[arg-type]
    assert got.answers["SAMHI"] == [{"date": MON.isoformat(), "symbol": "SAMHI"}]
    assert got.answers["GONE"] == []
    assert got.failed == ["DOWN"]
    assert client.asked.count("RELIANCE") == 1
    assert client.asked.count("DOWN") == mcp_bars.ROUNDS
