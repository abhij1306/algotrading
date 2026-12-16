"""The daily bars from the NSE bhavcopy MCP, for a machine NSE's archive refuses (`nse_web`).

    python -m app.hat.data.mcp_bars --from YYYY-MM-DD --to YYYY-MM-DD [--dry-run]

The MCP's `get_stock_history` serves the CM bhavcopy's rows (symbol, series, open, high, low,
close, previous close, volume, traded value) per symbol, up to three months a call. A session's
bars are those rows of every symbol that can trade: the symbols of the last stored session and
the equity symbols of Fyers' public symbol master (`fyers_master`, which also names each
symbol's ISIN). The rows go through the bhavcopy parser's checks (`parse_mcp_day`: the equity
series only, a readable ISIN, numbers and row check, one row per ISIN by series rank) and
`bhavcopy.to_bar_rows` into the day's partition, source `mcp`, as the archive build writes it;
unknown ISINs are registered inactive (`history_build.DbCatalog`), and the symbol history is
seeded from the bars as `history_cli` does.

A session is written only whole: every symbol answered (rows or `mcp_no_data`), each row has an
ISIN, and the session has at least `MIN_SHARE` of the rows of the stored session before it (the
MCP loads a session's bhavcopy in the evening; before that it has no row of it). The rows a
session was built from are kept once under `raw/` (`raw_name`), so a rerun rebuilds from them and
asks nothing.

A session the MCP does not carry (a special session such as Muhurat trading: no row of it at all
while the MCP has a whole later session) does not hold the later ones up: it is reported
`manual`, naming NSE's bhavcopy file of the day, its address and the import command, and the
later whole sessions are written. So is a hole older than the MCP's three months. A session
whose bhavcopy file the owner handed into the inbox (`update/hand.py`, the archive build's name
`BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip`) is built from that file instead, as the archive
build does: kept under `raw/` by its name, `bhavcopy.parse_bhavcopy`, `to_bar_rows`, source
`bhavcopy`. Exit 0 when every session asked for is stored, `EXIT_MANUAL` when the only ones left
are `manual`, else 1.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from ..money import MONEY_SCALE, exact
from .bhavcopy import BhavcopyError, BhavRow, ParsedDay, archive_name
from .fyers_master import fyers_listings, master_refused
from .identity import best_per_isin
from .mcp_client import CODE_NO_DATA, McpClient, McpError, parse_data_date
from .reference import EQUITY_SERIES, ISIN_RE
from .rowcheck import Candidate, row_ok
from .store import MAX_VOLUME, DataStore

if TYPE_CHECKING:
    from .history_build import InstrumentCatalog

logger = logging.getLogger(__name__)

SOURCE_MCP = "mcp"  # `store.SOURCES`: a bar day read from the bhavcopy MCP
MAX_MONTHS = 3  # `get_stock_history` answers up to three months a call
# [A] A session's rows vary by a few dozen around 2,950 (Oct 2026); far fewer means the MCP has
# not loaded the whole bhavcopy of the day yet.
MIN_SHARE = 0.9
RAW_PREFIX = "mcp_bhavcopy_"
ROUNDS = 2  # [A] rounds of `fetch_history`: one more for the symbols whose call failed
EXIT_MANUAL = 4  # every session left needs NSE's file from the owner's hand (`manual`)


def raw_name(day: date) -> str:
    """The kept rows of a session under `raw/`."""
    return f"{RAW_PREFIX}{day.isoformat()}.json"


# --- the ISINs -------------------------------------------------------------------------------


def isin_lookup(
    listed: Mapping[tuple[str, str], str], stored: Mapping[str, str]
) -> Callable[[str, str], str | None]:
    """A row's ISIN: Fyers' for its (symbol, series), else Fyers' one ISIN for the symbol under
    any series (a series move the master has not caught), else the ISIN the symbol had in the
    last stored session; None when none names it."""
    by_symbol: dict[str, set[str]] = {}
    for (symbol, _series), isin in listed.items():
        by_symbol.setdefault(symbol, set()).add(isin)

    def isin_of(symbol: str, series: str) -> str | None:
        found = listed.get((symbol, series))
        if found is not None:
            return found
        isins = by_symbol.get(symbol, set())
        if len(isins) == 1:
            return next(iter(isins))
        return stored.get(symbol)

    return isin_of


def universe(listed: Mapping[tuple[str, str], str], stored: Mapping[str, str]) -> list[str]:
    """The symbols asked for: every Fyers equity symbol and every symbol of the last session."""
    return sorted({s for s, _ in listed} | set(stored))


def months_for(first: date, last: date) -> int:
    """The `months` one `get_stock_history` call ending at `last` needs to reach `first`; a span
    longer than `MAX_MONTHS` raises ValueError (the archive tools fill a longer gap)."""
    months = max(1, math.ceil(((last - first).days + 1) / 28))
    if months > MAX_MONTHS:
        raise ValueError("mcp_span_too_long")
    return months


# --- one session's rows -----------------------------------------------------------------------


@dataclass
class McpDay:
    """A session's parse and what kept it from being whole."""

    parsed: ParsedDay
    unmapped: list[tuple[str, str]] = field(default_factory=list)  # (symbol, series), no ISIN


def _number(raw: object) -> object:
    return exact(raw, floats=True, places=MONEY_SCALE)


def _volume(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return None


def parse_mcp_day(
    day: date, rows: Iterable[Mapping[str, object]], isin_of: Callable[[str, str], str | None]
) -> McpDay:
    """The session's `get_stock_history` rows as the bhavcopy parser reads a file
    (`bhavcopy.parse_bhavcopy`): the equity series only, the row's date the session's, an ISIN,
    readable numbers within the row check, then one row per ISIN by series rank. A row without
    an ISIN is listed in `unmapped`, never written."""
    out = McpDay(ParsedDay(day))
    parsed = out.parsed
    seen: set[tuple[str, str]] = set()
    kept: list[BhavRow] = []
    for raw in rows:
        series = str(raw.get("series") or "").strip().upper()
        symbol = str(raw.get("symbol") or "").strip().upper()
        if series not in EQUITY_SERIES:
            parsed.skipped_series += 1
            continue
        if parse_data_date(raw.get("date")) != day:
            parsed.wrong_date += 1
            continue
        isin = isin_of(symbol, series) if symbol else None
        if isin is None:
            out.unmapped.append((symbol, series))
            continue
        open_, high, low, close, prev = (
            _number(raw.get(k)) for k in ("open", "high", "low", "close", "prevClose")
        )
        volume = _volume(raw.get("volume"))
        if (
            not ISIN_RE.match(isin)
            or open_ is None
            or high is None
            or low is None
            or close is None
            or prev is None
            or volume is None
            or volume >= MAX_VOLUME
            or not row_ok(Candidate(day, open_, high, low, close, prev, volume), day)  # type: ignore[arg-type]
        ):
            parsed.invalid += 1
            continue
        if (isin, series) in seen:
            parsed.duplicates += 1
            continue
        seen.add((isin, series))
        value = exact(raw.get("totalTradedValue"), floats=True, places=MONEY_SCALE)
        kept.append(
            BhavRow(day, isin, series, symbol, open_, high, low, close, prev, volume, value)
        )  # type: ignore[arg-type]
    best = best_per_isin(kept, lambda r: r.isin, lambda r: r.series)
    parsed.other_series = len(kept) - len(best)
    parsed.rows = best
    return out


def rows_by_day(answers: Mapping[str, Sequence[Mapping[str, object]]]) -> dict[date, list[dict]]:
    """Every answered row by its date, each symbol's in answer order, symbols sorted."""
    out: dict[date, list[dict]] = {}
    for symbol in sorted(answers):
        for row in answers[symbol]:
            day = parse_data_date(row.get("date"))
            if day is not None:
                out.setdefault(day, []).append(dict(row))
    return out


def unexplained(
    previous: Mapping[str, str],
    today: set[str],
    seen: Mapping[str, set[date]],
    before: date,
    listed: set[str],
) -> list[tuple[str, str]]:
    """The (ISIN, symbol) pairs that traded in the previous session `before` (`previous`, ISIN
    -> symbol) and have no bar today, with nothing to explain it. A pair is explained when the
    MCP's history of its symbol (`seen`, the days it answered) holds `before`: the MCP has the
    symbol, so a day without its row is the bhavcopy's (no trade); or when the MCP does not
    know the symbol and Fyers' master no longer lists the ISIN (`listed`): it left the market.
    Anything else (a symbol the MCP lost, a row it has not loaded yet) leaves the day unwritten."""
    out = []
    for isin, symbol in sorted(previous.items()):
        if isin in today:
            continue
        days = seen.get(symbol, set())
        if before in days or (not days and isin not in listed):
            continue
        out.append((isin, symbol))
    return out


def whole(rows: int, before: int | None) -> bool:
    """Whether a session of `rows` rows can be the whole bhavcopy: some rows, and at least
    `MIN_SHARE` of the previous stored session's when there is one."""
    return rows > 0 and (before is None or rows >= MIN_SHARE * before)


def absent(day: date, counts: Mapping[date, int], before: int | None) -> bool:
    """Whether the MCP does not carry the session `day` (`manual`): it answered no row of it at
    all (`counts`, the rows answered per day) while a later session's rows could be whole. A
    session the MCP has not loaded yet has no later session either, so it is not absent."""
    return counts.get(day, 0) == 0 and any(d > day and whole(n, before) for d, n in counts.items())


def comparison_day(
    candidates: Iterable[date], day: date, answered: Collection[date]
) -> date | None:
    """The session `unexplained` compares `day` with: the latest of `candidates` (the stored
    sessions and those parsed in this run) before `day` that the MCP answered rows for, so a
    session built from a handed file (which the MCP lacks) is passed over. None without one."""
    return max((d for d in candidates if d < day and d in answered), default=None)


def window_start(day: date, stored: Collection[date]) -> date:
    """The first day a fetch for sessions from `day` asks for: the two stored sessions before it
    (rows of the session before explain the day's gaps; the one before that stands in when the
    MCP lacks it), else `day`."""
    earlier = sorted(d for d in stored if d < day)[-2:]
    return earlier[0] if earlier else day


def split_late(fresh: Sequence[date], stored: Collection[date]) -> tuple[list[date], date | None]:
    """The holes (sessions before the newest stored one) too old for one `get_stock_history`
    window ending at the last fresh session, which are `manual`, and the window's first day
    (None when nothing is left to ask). A span of new sessions too long for one window raises
    ValueError (`months_for`: the archive tools fill a long stop)."""
    newest = max(stored, default=None)
    days, late = list(fresh), []
    while days:
        first = window_start(days[0], stored)
        try:
            months_for(first, days[-1])
        except ValueError:
            if newest is None or days[0] >= newest:
                raise
            late.append(days.pop(0))
            continue
        return late, first
    return late, None


# --- the fetch --------------------------------------------------------------------------------


@dataclass
class Fetched:
    answers: dict[str, list[dict]] = field(default_factory=dict)  # symbol -> rows (no trade: [])
    failed: list[str] = field(default_factory=list)  # symbols whose call failed


def fetch_history(client: McpClient, symbols: Sequence[str], first: date, last: date) -> Fetched:
    """`get_stock_history` of each symbol over [first, last], up to four calls in flight (the
    client's limit). `mcp_no_data` is a symbol with no row there; any other error fails it, and
    the failed symbols are asked again, `ROUNDS` rounds in all."""
    months = months_for(first, last)

    def one(symbol: str) -> tuple[str, list[dict] | None]:
        try:
            return symbol, client.stock_history(symbol, last, months)
        except McpError as exc:
            return symbol, ([] if exc.code == CODE_NO_DATA else None)

    out = Fetched(failed=list(symbols))
    for _round in range(ROUNDS):  # the MCP fails a few calls in a few thousand, at random
        asked, out.failed = out.failed, []
        for symbol, rows in client.map_calls([(lambda s=s: one(s)) for s in asked]):
            if rows is None:
                out.failed.append(symbol)
            else:
                out.answers[symbol] = [r for r in rows if _in(r, first, last)]
        if not out.failed:
            break
    return out


def _in(row: Mapping[str, object], first: date, last: date) -> bool:
    day = parse_data_date(row.get("date"))
    return day is not None and first <= day <= last


# --- the command line -------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m app.hat.data.mcp_bars", description=__doc__)
    p.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    p.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
    p.add_argument("--dry-run", action="store_true", help="fetch and parse, write nothing")
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - the MCP and the DB
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from ..settings import operator_settings

    settings = operator_settings()  # before the database module, which reads .env too
    from sqlalchemy import select

    from app.database import HatDataSessionLocal

    from ..models import HatMarket
    from .calendar import session_calendar
    from .store import DATASET_BARS, DataStore

    store = DataStore(settings.data_root, memory_limit=settings.duckdb_memory)
    with HatDataSessionLocal() as session:
        calendar = session_calendar(session)
        market_id = session.scalar(select(HatMarket.id).where(HatMarket.code == "NSE"))
    stored_days = set(store.days(DATASET_BARS))
    todo = sorted(
        d
        for d in (calendar.trading_days() if calendar is not None else [])
        if args.start <= d <= args.end and d not in stored_days
    )
    if not todo:
        _say("mcp_bars: every session stored")
        return 0
    if market_id is None:
        sys.stderr.write("mcp_bars_no_market\n")
        return 2
    handed = {d: p for d in todo if (p := _handed(settings.data_root, d)) is not None}
    fresh = [d for d in todo if d not in handed and not store.raw_exists(raw_name(d))]
    try:
        late, first = split_late(fresh, stored_days)
    except ValueError:
        sys.stderr.write("mcp_span_too_long: fill more than three months with history_cli\n")
        return 2
    run = _Run(store, late=set(late))
    asked = [d for d in fresh if d not in run.late]
    if asked and first is not None:
        failed = _fetch(run, asked, first, stored_days)
        if failed is not None:
            return failed
    return _build(run, todo, handed, market_id, dry_run=args.dry_run)


@dataclass
class _Run:
    """What one run fetched and parsed, shared by its sessions."""

    store: DataStore
    late: set[date] = field(default_factory=set)  # holes beyond the MCP's window: manual
    by_day: dict[date, list[dict]] = field(default_factory=dict)  # the answered rows by day
    isins: dict[str, str] = field(default_factory=dict)  # "symbol|series" -> ISIN
    seen: dict[str, set[date]] = field(default_factory=dict)  # symbol -> days the MCP answered
    listed_isins: set[str] = field(default_factory=set)
    parsed: dict[date, dict[str, str]] = field(default_factory=dict)  # MCP day -> ISIN -> symbol


def _fetch(  # pragma: no cover - the MCP
    run: _Run, asked: Sequence[date], first: date, stored_days: Collection[date]
) -> int | None:
    """Ask the MCP for every symbol over [first, last asked]; an exit code when it cannot."""
    from ..settings import process_env
    from .fyers_master import download_nse_cm
    from .mcp_client import client_from_env

    client = client_from_env(process_env())
    if client is None:
        sys.stderr.write("mcp_not_configured: no bhavcopy MCP endpoint (.env.example)\n")
        return 2
    before = max((d for d in stored_days if d < asked[0]), default=None)
    stored = _symbol_isins(run.store, before)
    listed = fyers_listings(download_nse_cm())
    refused = master_refused(listed, stored.values())
    if refused is not None:
        sys.stderr.write(refused + "\n")
        return 2
    run.listed_isins = set(listed.values())
    symbols = universe(listed, stored)
    _say(f"mcp_bars: {len(symbols)} symbols for {asked[0]}..{asked[-1]} (from {first})", True)
    fetched = fetch_history(client, symbols, first, asked[-1])
    if fetched.failed:
        _say(f"mcp_bars: {len(fetched.failed)} symbols failed: {fetched.failed[:20]}")
        return 1
    run.by_day = rows_by_day(fetched.answers)
    run.seen = {
        symbol: {d for r in rows if (d := parse_data_date(r.get("date"))) is not None}
        for symbol, rows in fetched.answers.items()
    }
    isin_of = isin_lookup(listed, stored)
    run.isins = {
        f"{r['symbol']}|{r['series']}": isin
        for rows in run.by_day.values()
        for r in rows
        if (isin := isin_of(str(r.get("symbol", "")), str(r.get("series", "")))) is not None
    }
    return None


def _build(  # noqa: C901, PLR0912, PLR0915 - one ordered loop  # pragma: no cover - DB, store
    run: _Run,
    todo: Sequence[date],
    handed: Mapping[date, Path],
    market_id: object,
    *,
    dry_run: bool,
) -> int:
    """Build, check and (unless `dry_run`) write each session in order; the exit code."""
    from app.database import HatDataSessionLocal

    from ..ids import uuid7
    from .history_build import DbCatalog
    from .renames import renames_from_bars
    from .store import DATASET_BARS
    from .symbol_history import seed_symbol_history
    from .update import hand

    store = run.store
    catalog = DbCatalog(HatDataSessionLocal, market_id)
    run_id = str(uuid7())
    counts = {d: len(rows) for d, rows in run.by_day.items()}
    answered = {d for days in run.seen.values() for d in days}
    code, manual_days = 0, []
    for day in todo:
        before = max((d for d in store.days(DATASET_BARS) if d < day), default=None)
        prior = store.read_bars(before).height if before is not None else None
        if day in handed:
            if not _from_file(store, catalog, run_id, day, handed[day], dry_run=dry_run):
                code = 1
                break
            continue
        if day in run.late:
            _say(f"{day}: a hole older than the MCP's three months: manual")
            manual_days.append(day)
            continue
        fetched_now = not store.raw_exists(raw_name(day))
        if not fetched_now:
            kept = json.loads(store.read_raw(raw_name(day)))
            rows, used = kept["rows"], kept["isins"]
        else:
            rows = run.by_day.get(day, [])
            used = {
                f"{r['symbol']}|{r['series']}": run.isins.get(f"{r['symbol']}|{r['series']}")
                for r in rows
            }
            used = {k: v for k, v in used.items() if v is not None}
        result = parse_mcp_day(day, rows, lambda s, r, used=used: used.get(f"{s}|{r}"))
        parsed = result.parsed
        line = (
            f"{day}: {len(rows)} rows, {len(parsed.rows)} bars, invalid {parsed.invalid},"
            f" other series {parsed.other_series}, unmapped {len(result.unmapped)}"
        )
        if fetched_now and absent(day, counts, prior):
            _say(f"{line}: the MCP has later sessions but no row of this one: manual")
            manual_days.append(day)
            continue  # a later session does not wait for a session the MCP lacks
        if result.unmapped or not whole(len(parsed.rows), prior):
            _say(f"{line}: not whole (previous session {prior} bars), not written")
            code = 1
            break  # a later session waits for this one, as the archive build's order does
        if fetched_now:
            base = comparison_day({*store.days(DATASET_BARS), *run.parsed}, day, answered)
            if base is not None:
                previous = run.parsed.get(base) or _isin_symbols(store, base)
                today = {r.isin for r in parsed.rows}
                lost = unexplained(previous, today, run.seen, base, run.listed_isins)
                if lost:
                    _say(f"{line}: {len(lost)} of {base}'s stocks missing: {lost[:20]}")
                    _say(f"{day}: not written; the next run asks again")
                    code = 1
                    break
        run.parsed[day] = {r.isin: r.symbol for r in parsed.rows}
        if dry_run:
            _say(f"{line} (dry run)")
            continue
        body = json.dumps({"rows": rows, "isins": used}, sort_keys=True).encode()
        store.store_raw(raw_name(day), body)
        if not _write(store, catalog, run_id, parsed, SOURCE_MCP, line):
            code = 1
            break
    if manual_days:
        files = [hand.bhavcopy(d) for d in manual_days]
        _say(f"mcp_bars: manual: {hand.manual('bars', files, 'NSE bhavcopy needed')}")
        code = code or EXIT_MANUAL
    if not dry_run:
        with HatDataSessionLocal() as session:
            seed_symbol_history(session, market_id, renames_from_bars(store))
            session.commit()
    return code


def _handed(root: Path, day: date) -> Path | None:
    """The inbox's bhavcopy file of `day`, None when the owner has not handed it over."""
    from .update.hand import find

    try:
        name = archive_name(day)
    except BhavcopyError:
        return None  # a day with no bhavcopy format (before ISINs, or the 2024 format gap)
    return find(root, name)


def _from_file(  # noqa: PLR0913  # pragma: no cover - the store and the DB
    store: DataStore,
    catalog: InstrumentCatalog,
    run_id: str,
    day: date,
    path: Path,
    *,
    dry_run: bool,
) -> bool:
    """Build `day` from NSE's bhavcopy file the owner handed over, as the archive build does:
    the file kept under `raw/` by its name, `parse_bhavcopy`, source `bhavcopy`. False when it
    was not written (unreadable, no row, kept under that name with other bytes)."""
    from .bhavcopy import SOURCE_BHAVCOPY, parse_bhavcopy
    from .store import StoreError

    data = path.read_bytes()
    try:
        parsed = parse_bhavcopy(day, data)
    except BhavcopyError as exc:
        _say(f"{day}: handed {path.name} unreadable ({exc.code}), not written")
        return False
    line = (
        f"{day}: handed {path.name}, {len(parsed.rows)} bars, invalid {parsed.invalid},"
        f" wrong date {parsed.wrong_date}, other series {parsed.other_series}"
    )
    if not parsed.rows:
        _say(f"{line}: no row of the day, not written")
        return False
    if dry_run:
        _say(f"{line} (dry run)")
        return True
    try:
        store.store_raw(path.name, data)
    except StoreError:
        _say(f"{line}: raw/{path.name} already kept with other bytes, not written")
        return False
    return _write(store, catalog, run_id, parsed, SOURCE_BHAVCOPY, line)


def _write(  # noqa: PLR0913  # pragma: no cover - the store and the DB
    store: DataStore,
    catalog: InstrumentCatalog,
    run_id: str,
    parsed: ParsedDay,
    source: str,
    line: str,
) -> bool:
    """Register the day's unknown ISINs and write its bars; False when a row has no instrument."""
    from .bhavcopy import to_bar_rows

    unknown = [r for r in parsed.rows if catalog.lookup(r.isin) is None]
    if unknown:
        catalog.register(unknown)
    bars, unresolved = to_bar_rows(parsed, catalog.lookup, run_id, source)
    if unresolved or not bars:
        _say(f"{line}: {len(unresolved)} without an instrument, not written")
        return False
    store.write_bars(parsed.day, bars)
    _say(f"{line}: written")
    return True


def _say(line: str, flush: bool = False) -> None:  # noqa: FBT001, FBT002 - a print
    sys.stdout.write(line + "\n")
    if flush:
        sys.stdout.flush()


def _isin_symbols(store, day: date) -> dict[str, str]:  # noqa: ANN001 - DataStore
    """ISIN -> symbol of the stored session `day`."""
    bars = store.read_bars(day)
    return dict(zip(bars["isin"].to_list(), bars["symbol"].to_list(), strict=True))


def _symbol_isins(store, day: date | None) -> dict[str, str]:  # noqa: ANN001 - DataStore
    """Symbol -> ISIN of the stored session `day` (none without one)."""
    if day is None:
        return {}
    bars = store.read_bars(day)
    return dict(zip(bars["symbol"].to_list(), bars["isin"].to_list(), strict=True))


if __name__ == "__main__":
    sys.exit(main())
