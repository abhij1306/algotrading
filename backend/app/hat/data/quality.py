"""The nightly data-quality gate (HAT-DATA-060..065, HAT-DEC-I14).

Four checks decide whether a day's data may be scanned: `coverage` (at least 99% of the active
universe listed by that day has a bar; 97% in a short special session such as Muhurat trading, in
which more thin stocks go without a trade), `ohlc` (no fetched row broke a row check), `big_moves`
(every move over 20% is explained by a stored corporate action or excluded from the day's scans)
and `index_snapshot` (NIFTY 500 and India VIX are stored). The checks are pure functions;
`gate_body` is the `quality.gate` job body for `run_job`. It writes one `hat_quality_check` row per check and, in
the same transaction, hands the result to the `Verdict` hook `daily` wires
(`daily.nightly.quality_verdict`): on a FAIL `quality.failed` and the data-health kill (bots
take no entry; exits and stops go on), on a pass the clearing of that kill (HAT-RISK-063). A
failed gate fails its job, so the steps that follow it do not run (HAT-OPS-021), and raises one
alert through the `Notifier` protocol.

The quarantine (PR 33, design review item 12): an unexplained mover does not fail the day. It is
quarantined (`hat_quality_quarantine`, since the trade date), listed in the `big_moves` row's
`excluded` with the standing quarantines, and alerted once (`quality.quarantined`). It stays out
of every scan until a corporate action with ex-date `since` is stored for it or the owner clears
it (`python -m app.hat.data.quarantine`). The check fails only when the day's unexplained movers
are more than `QUARANTINE_CAP_PERCENT` of the active universe, which is a data error rather than
odd stocks; then nothing new is quarantined.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..clock import Clock
from ..models import (
    HatCorporateAction,
    HatEvent,
    HatInstrument,
    HatJobRun,
    HatQualityCheck,
    HatQualityQuarantine,
    HatTradingCalendar,
)
from ..notify import LogNotifier, Notifier
from ..ops.jobs import JobError, JobResult, RunStatus, SessionFactory
from ..time import utc_now
from .corporate_actions import PRICE_NEUTRAL_TYPES
from .ingest import JOB_INGEST, has_required_indices, moved_over_limit
from .store import DATASET_BARS, DataStore
from .universe import active_members

JOB_QUALITY = "quality.gate"
COVERAGE_PERCENT = 99  # [A] HAT-DATA-060: at least 99% of the active universe
SHORT_COVERAGE_PERCENT = 97  # [A] the same in a session shorter than `SHORT_SESSION`
SHORT_SESSION = timedelta(hours=3)  # a Muhurat session is about an hour
CHECK_COVERAGE = "coverage"
CHECK_OHLC = "ohlc"
CHECK_BIG_MOVES = "big_moves"
CHECK_INDEX = "index_snapshot"
CHECK_NAMES = (CHECK_COVERAGE, CHECK_OHLC, CHECK_BIG_MOVES, CHECK_INDEX)
STATUS_PASS = "PASS"  # noqa: S105
STATUS_FAIL = "FAIL"

QUARANTINE_CAP_PERCENT = 1  # the day fails above 1% of the universe unexplained (HAT-DATA-062)
RELEASED_BY_ACTION = "corporate_action"
RELEASED_BY_OWNER = "owner"

CODE_FAILED = "quality_failed"
CODE_QUARANTINED = "quality.quarantined"  # one alert per newly quarantined instrument
CODE_NO_INGEST = "quality_no_ingest"
CODE_NO_RUN = "quality_no_run"

# What a gate's result does besides its check rows, in the gate's own transaction: called as
# `(session, run_id, result, trade_date, now)`, True when this FAIL is news (the gate alerts then).
# `daily` wires it (`daily.nightly.quality_verdict`: the data-health kill and `quality.failed`).
Verdict = Callable[[Session, uuid.UUID, "GateResult", date, datetime], bool]


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return STATUS_PASS if self.passed else STATUS_FAIL


@dataclass(frozen=True)
class GateResult:
    checks: tuple[Check, ...]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failed_names(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]


def coverage_check(universe: int, stored: int, percent: int = COVERAGE_PERCENT) -> Check:
    """FAIL iff stored / universe < `percent`, by exact integer arithmetic (HAT-DATA-060). An
    empty universe cannot be covered."""
    passed = universe >= 1 and stored * 100 >= universe * percent
    detail = {"universe": universe, "stored": stored, "percent": percent}
    return Check(CHECK_COVERAGE, passed, detail)


def coverage_percent(open_at: datetime | None, close_at: datetime | None) -> int:
    """The coverage a session needs: less when its recorded hours are those of a short one."""
    if open_at is None or close_at is None or close_at - open_at >= SHORT_SESSION:
        return COVERAGE_PERCENT
    return SHORT_COVERAGE_PERCENT


def ohlc_check(violations: int) -> Check:
    """FAIL iff at least one fetched row failed the row checks (HAT-DATA-061)."""
    return Check(CHECK_OHLC, violations == 0, {"violations": violations})


def big_move_keys(rows: Iterable[tuple[object, Decimal | None, Decimal | None]]) -> list[object]:
    """Keys of the (key, close, prev_close) rows that moved more than 20% in the day. A row with
    no usable `prev_close` has no move to judge."""
    return [key for key, close, prev in rows if moved_over_limit(close, prev)]


def big_moves_check(
    moved: Collection[object],
    explained: Collection[object],
    excluded: Collection[object],
    universe: int,
) -> Check:
    """The `big_moves` check (HAT-DATA-062). A mover with no corporate action on the trade date
    that is not already excluded is unexplained. The check FAILs iff the unexplained are more
    than QUARANTINE_CAP_PERCENT of the universe; on a pass they join the day's exclusion list
    (`excluded` in the detail: the given exclusions plus the unexplained), to be quarantined."""
    unexplained = sorted((k for k in moved if k not in explained and k not in excluded), key=str)
    passed = len(unexplained) * 100 <= universe * QUARANTINE_CAP_PERCENT
    out = {str(k) for k in excluded} | ({str(k) for k in unexplained} if passed else set())
    detail = {
        "moved": len(moved),
        "unexplained": [str(k) for k in unexplained],
        "excluded": sorted(out),
        "cap_percent": QUARANTINE_CAP_PERCENT,
    }
    return Check(CHECK_BIG_MOVES, passed, detail)


def index_snapshot_check(index_names: Iterable[str]) -> Check:
    """FAIL iff the day's index rows lack NIFTY 500 or India VIX (HAT-DATA-063)."""
    names = sorted({n.upper() for n in index_names})
    return Check(CHECK_INDEX, has_required_indices(names), {"indices": len(names)})


def evaluate(
    *,
    universe: int,
    stored: int,
    violations: int,
    moved: Collection[object],
    explained: Collection[object],
    excluded: Collection[object],
    index_names: Iterable[str],
    percent: int = COVERAGE_PERCENT,
) -> GateResult:
    """All four checks, always in the order of `CHECK_NAMES`: a missing check is never a pass."""
    return GateResult(
        (
            coverage_check(universe, stored, percent),
            ohlc_check(violations),
            big_moves_check(moved, explained, excluded, universe),
            index_snapshot_check(index_names),
        )
    )


# --- the database side ------------------------------------------------------------------------


def persist(
    session: Session,
    run_id: uuid.UUID,
    result: GateResult,
    trade_date: date,
    clock: Clock | None,
    verdict: Verdict,
) -> bool:
    """Write the gate's rows and its consequences in the caller's transaction (HAT-DATA-064,
    065): one row per check, then `verdict` (the health kill and `quality.failed` on a FAIL, the
    kill's clearing on a pass). True when this FAIL is news (the caller alerts then)."""
    session.execute(delete(HatQualityCheck).where(HatQualityCheck.job_run_id == run_id))
    for check in result.checks:
        session.add(
            HatQualityCheck(
                job_run_id=run_id, check_name=check.name, status=check.status, detail=check.detail
            )
        )
    session.flush()
    now = utc_now(clock) if clock is not None else utc_now()
    return verdict(session, run_id, result, trade_date, now)


def _run_id(session: Session, job: str, trade_date: date) -> uuid.UUID | None:
    return session.scalar(
        select(HatJobRun.id).where(HatJobRun.job == job, HatJobRun.trade_date == trade_date)
    )


def gate_failed(session: Session, trade_date: date) -> bool | None:
    """Whether the quality gate of `trade_date` failed: False when its run succeeded, True when it
    failed, None when that run did not finish or does not exist (so entries fail closed)."""
    status = session.scalar(
        select(HatJobRun.status).where(
            HatJobRun.job == JOB_QUALITY, HatJobRun.trade_date == trade_date
        )
    )
    if status == RunStatus.SUCCEEDED.value:
        return False
    if status == RunStatus.FAILED.value:
        return True
    return None


def ingest_summary(session: Session, trade_date: date) -> Mapping[str, Any] | None:
    """The payload of the `ingest.completed` event of the day's ingest run, or None."""
    run_id = _run_id(session, JOB_INGEST, trade_date)
    if run_id is None:
        return None
    event = session.scalar(
        select(HatEvent)
        .where(HatEvent.aggregate_id == run_id, HatEvent.event_type == "ingest.completed")
        .order_by(HatEvent.id.desc())
    )
    return event.payload if event is not None else None


def standing_quarantine(session: Session, trade_date: date, now: datetime) -> set[str]:
    """The instruments still quarantined for `trade_date`: every open quarantine since that day or
    earlier, less those whose corporate action with ex-date `since` is now stored (released
    here, in the caller's transaction). A price-neutral row (a dividend, PR 47) explains no
    price move."""
    explained = (
        select(HatCorporateAction.id)
        .where(
            HatCorporateAction.instrument_id == HatQualityQuarantine.instrument_id,
            HatCorporateAction.ex_date == HatQualityQuarantine.since,
            HatCorporateAction.action_type.not_in(PRICE_NEUTRAL_TYPES),
        )
        .exists()
    )
    standing = set()
    for row, action in session.execute(
        select(HatQualityQuarantine, explained).where(
            HatQualityQuarantine.released_at.is_(None), HatQualityQuarantine.since <= trade_date
        )
    ):
        if action:
            row.released_at = now
            row.released_by = RELEASED_BY_ACTION
        else:
            standing.add(str(row.instrument_id))
    session.flush()
    return standing


def quarantine(
    session: Session, instruments: Iterable[str], trade_date: date, now: datetime
) -> None:
    """Quarantine each instrument from `trade_date` on (in the caller's transaction)."""
    for instrument in instruments:
        if session.get(HatQualityQuarantine, (uuid.UUID(instrument), trade_date)) is None:
            session.add(
                HatQualityQuarantine(
                    instrument_id=uuid.UUID(instrument), since=trade_date, quarantined_at=now
                )
            )
    session.flush()


def gate_inputs(
    session: Session, store: DataStore, trade_date: date, summary: Mapping[str, Any]
) -> dict[str, Any]:
    """What `evaluate` needs, read from the universe, the day's stored bars, the corporate
    actions and the index rows."""
    members = {str(m.instrument_id) for m in active_members(session, listed_by=trade_date)}
    frame = store.read_bars(trade_date)
    rows = [
        (r["instrument_id"], r["close"], r["prev_close"])
        for r in frame.select("instrument_id", "close", "prev_close").to_dicts()
    ]
    explained = {  # a dividend's row changes no price, so it explains no move (HAT-DATA-062)
        str(i)
        for i in session.scalars(
            select(HatCorporateAction.instrument_id).where(
                HatCorporateAction.ex_date == trade_date,
                HatCorporateAction.action_type.not_in(PRICE_NEUTRAL_TYPES),
            )
        )
    }
    hours = session.execute(
        select(HatTradingCalendar.open_at, HatTradingCalendar.close_at).where(
            HatTradingCalendar.day == trade_date
        )
    ).first()
    return {
        "percent": coverage_percent(*hours) if hours else COVERAGE_PERCENT,
        "universe": len(members),
        "stored": len({r[0] for r in rows} & members),
        "violations": int(summary.get("violations", 0)),
        "moved": set(big_move_keys(rows)),
        "explained": explained,
        "index_names": [r.index_name for r in store.read_index(trade_date)],
    }


def gate_body(
    *,
    session_factory: SessionFactory,
    store: DataStore,
    trade_date: date,
    verdict: Verdict,
    notifier: Notifier | None = None,
    excluded: Collection[uuid.UUID | str] = (),
    clock: Clock | None = None,
) -> Callable[[], JobResult]:
    """The `quality.gate` body for `run_job`. It fails (so the next step does not run) when any
    check fails, after committing the check rows and `verdict`'s writes (the event, the kill).
    `excluded` names instruments to keep out of the day's scans besides the quarantine. On a
    passing gate the unexplained movers of `big_moves` are quarantined in the same transaction
    and each is alerted once, after the commit; a failing gate quarantines nothing (its retry, on
    data fixed meanwhile, decides afresh), and a passing one is never run again for its day."""
    sink = notifier if notifier is not None else LogNotifier()
    skipped = {str(i) for i in excluded}

    def body() -> JobResult:
        with session_factory() as session:
            run_id = _run_id(session, JOB_QUALITY, trade_date)
            if run_id is None:
                raise JobError(CODE_NO_RUN)
            summary = ingest_summary(session, trade_date)
            if summary is None or not store.partition_files(DATASET_BARS, trade_date):
                raise JobError(CODE_NO_INGEST)
            result, new = _judge(session, store, trade_date, summary, skipped, clock)
            symbols = _symbols(session, new)
            news = persist(session, run_id, result, trade_date, clock, verdict)
            session.commit()
        for instrument in new:  # only a passing gate quarantines, and it does not run again
            sink.alert(
                CODE_QUARANTINED,
                trade_date,
                {"symbol": symbols.get(instrument, "?"), "instrument": instrument},
            )
        if not result.passed:
            if news:  # a retry failing the same checks again is not alerted again
                sink.alert(CODE_FAILED, trade_date, {"failed": ",".join(result.failed_names)})
            raise JobError(CODE_FAILED)
        return JobResult(rows=len(result.checks))

    return body


def _judge(
    session: Session,
    store: DataStore,
    trade_date: date,
    summary: Mapping[str, Any],
    skipped: set[str],
    clock: Clock | None,
) -> tuple[GateResult, list[str]]:
    """Evaluate the day with the standing quarantines excluded and, on a pass, quarantine the
    unexplained movers (in the caller's transaction). The result and the new quarantines."""
    now = utc_now(clock) if clock is not None else utc_now()
    standing = standing_quarantine(session, trade_date, now)
    result = evaluate(
        excluded=skipped | standing, **gate_inputs(session, store, trade_date, summary)
    )
    if not result.passed:
        return result, []
    moves = next(c for c in result.checks if c.name == CHECK_BIG_MOVES)
    new = list(moves.detail["unexplained"])
    quarantine(session, new, trade_date, now)
    return result, new


def _symbols(session: Session, instruments: Collection[str]) -> dict[str, str]:
    if not instruments:
        return {}
    rows = session.execute(
        select(HatInstrument.id, HatInstrument.symbol).where(
            HatInstrument.id.in_([uuid.UUID(i) for i in instruments])
        )
    )
    return {str(i): symbol for i, symbol in rows}


def excluded_for(session: Session, trade_date: date) -> set[str]:
    """The instrument ids the latest gate of `trade_date` excluded from that day's scans."""
    run_id = _run_id(session, JOB_QUALITY, trade_date)
    if run_id is None:
        return set()
    row = session.get(HatQualityCheck, (run_id, CHECK_BIG_MOVES))
    return set(row.detail.get("excluded", [])) if row is not None else set()
