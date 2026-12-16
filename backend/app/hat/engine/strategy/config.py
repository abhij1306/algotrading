"""The strategy config model: nine stages, playbooks, criterion instances.

A config is data: criterion instances for universe, setup, trigger and entry filters, one regime
rule, one stop rule per playbook and an exit stack; or, for a rotation strategy, the universe
stage, the regime and a `rotation` block in place of the playbooks and exits (`Rotation`). It
holds no risk, size or capital number
(HAT-BOT-072): those live in the risk policy, and `parse_config` rejects any such key at any
depth with the reason `risk_key` before anything else is read.

`parse_config` accepts the YAML shape of the seeds (single playbook inline, `stage` and `order`
implied by position) and the canonical shape `StrategyConfig.to_json` writes; parsing the
canonical form gives the same config, so `config_hash` of a stored config is stable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from ...confighash import config_hash as _hash
from ...data.index_history import INDEX_NAMES, INDIA_VIX
from ...errors import HatError
from ...risk.policy import POLICY_FIELDS, SEED_POLICY
from ..criteria import PREOPEN, REGISTRY, UnknownCriterionError, get_type
from ..criteria.base import STAGES, dec
from ..criteria.live import (
    DAILY_CLOSE,
    INTRADAY_BREAK,
    LEVEL_OPENING_RANGE,
    NEXT_SESSION,
    TICK_TIMINGS,
    GapUpParams,
    PriceBreaksLevelParams,
    level_names,
)

PRICE_BREAKS_LEVEL = "price_breaks_level"
GAP_UP = "gap_up"
VOLUME_PACE = "volume_pace"

DEFAULT_THRESHOLD = 0.6
DEFAULT_PLAYBOOK = "default"
# The setup criteria that publish the pivot `close_vs_pivot` reads (HAT-CRIT-123).
PIVOT_SETUPS = (
    "vcp",
    "book_vcp",
    "book_cheat",
    "book_cup_handle",
    "book_power_play",
    "book_primary_base",
)
MAX_INSTANCES = 40
RISK_KEY = re.compile(
    r"risk|capital|allocation|p_max|position|qty|quantity|leverage|drawdown|stopout"
    r"|cluster_cap|adv_cap|exposure|kill|multiplier|base_weight|equity|notional"
    r"|sizing|(?:^|_)size|stop_price|entry_price",
    re.IGNORECASE,
)


def _policy_key_names() -> frozenset[str]:
    """Every key the risk policy document uses at any depth, bar the per-strategy names under
    `p_max` and `base_weight` and the bare bounds `lo` and `hi`: a config naming one of them is
    trying to set a number that only the policy may hold."""
    names = set(POLICY_FIELDS)

    def walk(node: object) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key not in ("p_max", "base_weight"):
                    names.add(str(key))
                    walk(value)

    walk(SEED_POLICY)
    return frozenset(names - {"lo", "hi"})


POLICY_KEYS = _policy_key_names()
NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class ConfigError(HatError):
    """A strategy config was refused. `problems` lists `(path, code)` pairs; neither carries
    submitted values."""

    def __init__(self, problems: Sequence[tuple[str, str]]) -> None:
        super().__init__("invalid strategy config")
        self.problems = tuple(problems)

    @property
    def codes(self) -> set[str]:
        return {code for _, code in self.problems}


class Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, frozen=True)


# --- criterion instances ----------------------------------------------------------------------


class Instance(Model):
    """HAT-CRIT-020: the seven fields. `weight` counts only for `mode = score`."""

    type: str
    stage: Literal["universe", "setup", "trigger", "entry_filter"]
    mode: Literal["hard", "score"] = "hard"
    weight: float = Field(default=1.0, ge=0, le=1000)
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    order: int = Field(ge=0, le=10_000)

    @model_validator(mode="after")
    def _check(self) -> Instance:
        try:
            ctype = get_type(self.type)
        except UnknownCriterionError:
            raise ValueError("unknown_type") from None
        if self.stage != ctype.stage and self.stage not in ctype.extra_stages:
            raise ValueError("wrong_stage")
        if self.mode == "score" and self.stage != "setup":
            raise ValueError("score_outside_setup")
        if self.mode == "score" and self.weight <= 0:
            raise ValueError("score_needs_weight")
        # Normalise: every parameter explicit, so the stored config and its hash do not depend
        # on which defaults the submitter left out.
        normal = ctype.params.model_validate(self.params).model_dump(mode="json")
        object.__setattr__(self, "params", normal)
        return self


def _sorted_unique(instances: list[Instance]) -> list[Instance]:
    orders = [i.order for i in instances]
    if len(set(orders)) != len(orders):
        raise ValueError("duplicate_order")
    return sorted(instances, key=lambda i: i.order)


class SetupStage(Model):
    threshold: float = Field(default=DEFAULT_THRESHOLD, ge=0, le=1)
    criteria: list[Instance] = Field(default_factory=list, max_length=MAX_INSTANCES)
    # A pre-open playbook whose hard setup criteria are all off passes its setup gate only when
    # it says so here (`live_entry.ep_gate`); without it, it fails closed.
    allow_empty: bool = Field(default=False, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def _check(self) -> SetupStage:
        object.__setattr__(self, "criteria", _sorted_unique(self.criteria))
        # HAT-CRIT-123: `close_vs_pivot` is a gate, so hard only, and reads the pivot of an
        # enabled `vcp` or `book_vcp` evaluated before it; without one it could never pass, and
        # the playbook would silently stop trading.
        pivot_seen = False
        for instance in self.criteria:
            if instance.type == "close_vs_pivot" and instance.mode != "hard":
                raise ValueError("close_vs_pivot_not_hard")
            if instance.enabled and instance.type in PIVOT_SETUPS:
                pivot_seen = True
            if instance.enabled and instance.type == "close_vs_pivot" and not pivot_seen:
                raise ValueError("close_vs_pivot_needs_vcp")
        return self


# --- regime, stop and exit rules --------------------------------------------------------------


class _Rule(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class CloseAboveSma(_Rule):
    """The close above its `sma`-session SMA and, unless `rising_days` is 0 (no slope test), the
    SMA above its value `rising_days` sessions earlier."""

    rule: Literal["close_above_sma_and_rising"]
    sma: int = Field(default=50, ge=2, le=400)
    rising_days: int = Field(default=10, ge=0, le=252)


class FastAboveSlow(_Rule):
    rule: Literal["sma_fast_above_slow_both_rising"]
    fast: int = Field(default=10, ge=2, le=400)
    slow: int = Field(default=20, ge=2, le=400)
    # Both SMAs above their value 3 sessions earlier: owner default;
    # one session let a single down tick of the slow SMA flip the gate for a night.
    rising_days: int = Field(default=3, ge=1, le=252)

    @model_validator(mode="after")
    def _check(self) -> FastAboveSlow:
        if self.fast >= self.slow:
            raise ValueError("fast_not_below_slow")
        return self


class BreadthAbove(_Rule):
    """The market breadth (`breadth_daily.breadth_pct`, the share of the ranked universe above
    its SMA50), averaged over the last `smooth_days` sessions, at least `min_pct`; once on, off
    only when it falls below `off_below_pct` (left out: `min_pct`, no hysteresis). Reads no
    index: the regime's `index` still names the market the backtest runs on."""

    rule: Literal["breadth_above"]
    min_pct: float = Field(default=50.0, ge=0, le=100)
    off_below_pct: float | None = Field(default=None, ge=0, le=100, exclude_if=lambda v: v is None)
    smooth_days: int = Field(default=1, ge=1, le=60)

    @model_validator(mode="after")
    def _check(self) -> BreadthAbove:
        if self.off_below_pct is not None and self.off_below_pct > self.min_pct:
            raise ValueError("off_below_above_min_pct")
        return self


class AlwaysOn(_Rule):
    """No regime gate: new longs on every session, whatever the index or breadth (a research
    variant without the regime). Reads no index."""

    rule: Literal["always_on"]


# The closed set of strategy regime rules, one model each; `regime_gate.RULES` maps each to its
# function, as `stops` maps each stop rule to its planner.
RegimeRuleModel = CloseAboveSma | FastAboveSlow | BreadthAbove | AlwaysOn
RegimeRule = Annotated[RegimeRuleModel, Field(discriminator="rule")]
_REGIME_RULE: TypeAdapter[RegimeRuleModel] = TypeAdapter(RegimeRule)
# The indices a regime may read: those the store ingests, less India VIX (not a price index).
REGIME_INDICES = tuple(name for name in INDEX_NAMES if name != INDIA_VIX)


class Regime(Model):
    """HAT-BOT-053: one index the store holds and one rule with parameters (`RegimeRule`)."""

    index: str
    rule: str
    params: dict[str, Any]

    @model_validator(mode="after")
    def _check(self) -> Regime:
        if self.index not in REGIME_INDICES:
            raise ValueError("unknown_regime_index")
        model = self.parsed()
        object.__setattr__(self, "params", model.model_dump(exclude={"rule"}))
        return self

    def parsed(self) -> RegimeRuleModel:
        """The rule as its model (`RegimeRule`), its parameters validated."""
        return _REGIME_RULE.validate_python({**self.params, "rule": self.rule})


class StopBelowFinalContractionLow(Model):
    """`min_pct` (0 = off) skips a stop nearer the entry than that percentage
    (`stop_too_narrow`, HAT-EXEC-050)."""

    rule: Literal["below_final_contraction_low"]
    buffer_pct: float = Field(default=0.5, ge=0, le=50)
    max_pct: float = Field(default=8.0, gt=0, le=100)
    min_pct: float = Field(default=0.0, ge=0, lt=100)

    @model_validator(mode="after")
    def _check(self) -> StopBelowFinalContractionLow:
        if self.min_pct >= self.max_pct:
            raise ValueError("min_pct_not_below_max_pct")
        return self


# An optional stop-width cap on the rules without one of their own: the stop is skipped
# (`stop_too_wide`) when it is more than `max_pct` percent below the entry. Left out of the
# canonical form when unset, so the stored configs' hashes do not change.
WidthCap = Field(default=None, gt=0, le=100, exclude_if=lambda v: v is None)


class StopLowOfDay(Model):
    rule: Literal["low_of_day"]
    buffer_ticks: int = Field(default=1, ge=0, le=100)
    max_pct: float | None = WidthCap


class StopPctBelowEntry(Model):
    rule: Literal["pct_below_entry"]
    pct: float = Field(gt=0, lt=100)


class StopAtrMultiple(Model):
    rule: Literal["atr_multiple"]
    days: int = Field(ge=1, le=252)
    multiple: float = Field(gt=0, le=100)
    max_pct: float | None = WidthCap


class StopSwingLow(Model):
    rule: Literal["swing_low"]
    lookback_days: int = Field(ge=1, le=252)
    max_pct: float | None = WidthCap


StopRule = Annotated[
    StopBelowFinalContractionLow
    | StopLowOfDay
    | StopPctBelowEntry
    | StopAtrMultiple
    | StopSwingLow,
    Field(discriminator="rule"),
]
Fraction = Field(default=1.0, gt=0, le=1)
# A trail's start: the rule fires only once the position's best price since entry (`ExitView.peak`)
# has reached +`start_r` R; unset, it trails from the entry. Left out of the canonical form when
# unset, so the stored configs' hashes do not change.
TrailStart = Field(default=None, gt=0, le=100, exclude_if=lambda v: v is None)


class ExitHardStop(Model):
    rule: Literal["hard_stop"]
    enabled: bool = True


class ExitBreakeven(Model):
    rule: Literal["move_stop_to_breakeven"]
    at_r: float | None = Field(default=None, gt=0, le=100)
    after: Literal["partial"] | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> ExitBreakeven:
        if (self.at_r is None) == (self.after is None):
            raise ValueError("breakeven_needs_one_trigger")
        return self


class ExitStepTrail(Model):
    """A live-phase stop ratchet in R (initial risk): once the price is +k x `step_r` R above the
    entry (k = 1, 2, ...), the stop is the initial stop plus k x `move_r` R, raised only (step 1.5,
    move 1: -1R -> 0R at +1.5R -> +1R at +3R). `move_r` is at most `step_r`, so the stop stays at
    least 1R under the price that set it. It never sells and never counts as fired: it acts each
    time it would raise the stop."""

    rule: Literal["step_trail"]
    step_r: float = Field(gt=0, le=100)
    move_r: float = Field(gt=0, le=100)
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> ExitStepTrail:
        if self.move_r > self.step_r:
            raise ValueError("move_r_above_step_r")
        return self


class ExitPartialAtR(Model):
    rule: Literal["partial_at_r"]
    at_r: float = Field(gt=0, le=100)
    sell_fraction: float = Fraction
    enabled: bool = True


class ExitPartialAfterDays(Model):
    rule: Literal["partial_after_days"]
    days: int = Field(ge=1, le=252)
    sell_fraction: float = Fraction
    only_if_profit: bool = False
    enabled: bool = True


class ExitVsSma(Model):
    """A close-phase exit against the `sma`-session SMA, evaluated on the live price in the
    session's close window (decisions.md "Square-off before the closing auction"); the window is
    the session's, never a rule's."""

    sma: int = Field(ge=2, le=400)
    sell_fraction: float = Fraction
    enabled: bool = True


class ExitCloseBelowSma(ExitVsSma):
    """`grace_sessions` N: no exit in the first N sessions after the entry session (the stops
    still act); unset, the rule acts from the entry. Left out of the canonical form when unset."""

    rule: Literal["close_below_sma"]
    start_r: float | None = TrailStart
    grace_sessions: int | None = Field(default=None, ge=1, le=252, exclude_if=lambda v: v is None)
    # `above_stop`: the rule acts only while the SMA is above the position's current stop (QM:
    # trail "once they surpass your initial stop"); until then only the stop applies. Left out of
    # the canonical form when off.
    above_stop: bool = Field(default=False, exclude_if=lambda v: not v)


class ExitCloseAboveSma(ExitVsSma):
    """The mean-reversion target: the price back above a short SMA (Connors' 5-day line)."""

    rule: Literal["close_above_sma"]


class ExitCloseBelowEma(Model):
    """The close-phase exit under the `ema`-session EMA (`criteria.pullback.ema`, seeded over
    `EMA_WARMUP` x `ema` closes), the live price standing in for the session's close, as
    `close_below_sma` reads its SMA."""

    rule: Literal["close_below_ema"]
    ema: int = Field(ge=2, le=60)
    sell_fraction: float = Fraction
    start_r: float | None = TrailStart
    enabled: bool = True


class ExitTrailingSwingLow(Model):
    rule: Literal["trailing_swing_low"]
    lookback_days: int = Field(ge=1, le=252)
    sell_fraction: float = Fraction
    start_r: float | None = TrailStart
    enabled: bool = True


class ExitTrailingAtr(Model):
    """A close-phase exit under the best price since entry less `multiple` x ATR(`days`) (a
    chandelier trail)."""

    rule: Literal["trailing_atr"]
    days: int = Field(ge=1, le=252)
    multiple: float = Field(gt=0, le=100)
    sell_fraction: float = Fraction
    start_r: float | None = TrailStart
    enabled: bool = True


class ExitPctGainTarget(Model):
    rule: Literal["pct_gain_target"]
    pct: float = Field(gt=0, le=10_000)
    sell_fraction: float = Fraction
    enabled: bool = True


class ExitTimeStop(Model):
    rule: Literal["time_stop"]
    days: int = Field(ge=1, le=252)
    min_r: float = Field(default=0.0, ge=0, le=100)
    enabled: bool = True


class ExitEarlyFailure(Model):
    """A close-phase full exit of a position that has not reached +`min_r` R (its best price since
    entry, `ExitView.peak`) after `days` sessions held."""

    rule: Literal["early_failure"]
    days: int = Field(ge=1, le=252)
    min_r: float = Field(default=0.5, gt=0, le=100)
    enabled: bool = True


class ExitMaxHold(Model):
    """A close-phase full exit after `days` sessions held, whatever the price."""

    rule: Literal["max_hold"]
    days: int = Field(ge=1, le=1000)
    enabled: bool = True


class ExitRegime(Model):
    rule: Literal["regime_exit"]
    sell_fraction: float = Fraction
    enabled: bool = False


class ExitTopSignal(Model):
    """S1 plan Addendum F: a nightly full exit at the next open after a session whose decline is
    the largest daily % decline of the last `lookback` sessions on the largest volume of them,
    or, with `stage4`, a session that closed in stage 4 (the close below a falling SMA200,
    against 21 sessions before). In no stack unless added."""

    rule: Literal["top_signal"]
    lookback: int = Field(default=252, ge=2, le=500)
    stage4: bool = True
    enabled: bool = True


class ExitTennisBall(Model):
    """S1 plan Addendum G: once the best price since entry reached +`at_r` R, `sessions` sessions
    without a new closing high (from the entry session on) move the stop up to breakeven
    (never down); evaluated at the close. In no stack unless added."""

    rule: Literal["tennis_ball"]
    at_r: float = Field(default=1.0, gt=0, le=100)
    sessions: int = Field(default=10, ge=1, le=252)
    enabled: bool = True


ExitRuleModel = (
    ExitHardStop
    | ExitBreakeven
    | ExitStepTrail
    | ExitPartialAtR
    | ExitPartialAfterDays
    | ExitCloseBelowSma
    | ExitCloseAboveSma
    | ExitCloseBelowEma
    | ExitTrailingSwingLow
    | ExitTrailingAtr
    | ExitPctGainTarget
    | ExitTimeStop
    | ExitEarlyFailure
    | ExitMaxHold
    | ExitRegime
    | ExitTopSignal
    | ExitTennisBall
)
ExitRule = Annotated[
    ExitRuleModel,
    Field(discriminator="rule"),
]


# --- rotation ---------------------------------------------------------------------------------


class ScaleDown(Model):
    """A rotation's mid-period scale-down (`engine.rotation.scale_down_fires`): each session's
    close reads `checks`, regime rules (`RegimeRule`) on the strategy's regime index and the
    market breadth; with `when` `any_off` (or `all_off`) one check off (or every one) fires it.
    On a close that is not a rebalance close, a fire trims every holding to `keep_fraction` of
    its shares at the next session's 09:20, once per rebalance period; on a rebalance close it
    sizes that rebalance on `keep_fraction` of the sleeve's capital. The next rebalance whose
    close does not fire restores full size: never mid-period, so a check that flips back and
    forth trades at most once a period. Partial by design: the book never goes to all-cash."""

    checks: list[RegimeRule] = Field(min_length=1, max_length=4)
    when: Literal["any_off", "all_off"] = "any_off"
    keep_fraction: float = Field(gt=0, lt=1)


class Liquidity(Model):
    """A rotation's relative liquidity floor (`engine.rotation.liquidity_tiers`): each decision
    night the day's universe members with a bar that night are ordered by the median traded
    value of their last `days` bars; a name may be bought only in the top `entry_pct` percent of
    them, and is ranked (so a holding is kept while it ranks within the buffer) in the top
    `hold_pct` percent, at least `entry_pct`: a holding is not sold on a liquidity dip between
    the two. It applies to the names passing the universe stage, so a rupee floor there
    (`min_turnover`) still sells a holding under it: replace that floor by disabling it."""

    entry_pct: float = Field(gt=0, le=100)
    hold_pct: float = Field(gt=0, le=100)
    days: int = Field(default=20, ge=5, le=252)

    @model_validator(mode="after")
    def _check(self) -> Liquidity:
        if self.hold_pct < self.entry_pct:
            raise ValueError("hold_pct_below_entry_pct")
        return self


class InverseBeta(Model):
    """A rotation's position weights by inverse beta (`engine.rotation.betas`,
    `target_weights`): each target's beta to the NIFTY 500 TRI over the `sessions` daily returns
    ending on the decision close, at least `floor`; the weights are 1 / beta, scaled so the
    targets take the share of the capital equal weights would (all of it with `top_n`
    targets)."""

    sessions: int = Field(default=252, ge=60, le=504)
    floor: float = Field(default=0.5, gt=0, le=2)


class LowVolBlend(Model):
    """A rotation's low-volatility blend (`engine.rotation.lowvol_blend`): each name ranks on
    (1 - `weight`) z(its score) + `weight` z(-volatility), both z-scores across the names scored
    that night, the volatility the sample deviation of its daily total returns over the last
    `sessions` sessions ending on the decision close."""

    weight: float = Field(default=0.5, gt=0, le=1)
    sessions: int = Field(default=252, ge=20, le=504)


MAX_BUFFER = 1000  # the deepest hold buffer a rotation may have, a wide book's included


def wide_buffer_rank(buffer_rank: int, top_n: int, wide_top_n: int) -> int:
    """A wide book's hold buffer (`WideBook`): `buffer_rank` raised in proportion to `wide_top_n`
    over `top_n`, rounded up."""
    return -(-buffer_rank * wide_top_n // top_n)


# The fewest sessions a period of each cadence has (holidays included): the tranches' offsets
# must fit inside it, so every tranche trades once a period.
MIN_PERIOD_SESSIONS = {"month_end": 15, "fortnight": 6, "weekly": 3}


class WideBook(Model):
    """A rotation's wider book in a weak market (`engine.rotation.widened`): on a rebalance
    close where `checks` (regime rules on the strategy's regime index and the market breadth, as
    `ScaleDown` reads them) fire, one off (`any_off`) or every one (`all_off`), that rebalance
    holds `top_n` names, more than the rules' own, its `buffer_rank` raised in proportion
    (rounded up), each an equal share of the same capital: more, smaller positions, never cash.
    Decided on the rebalance close only; the next rebalance whose close does not fire returns
    to the rules' `top_n`. Needs the rules' `reweight` (a held name keeping its old weight would
    leave cash idle). Backtest only: live refuses such a config
    (`rotation_live.WIDE_BOOK_NOT_LIVE`)."""

    top_n: int = Field(ge=2, le=200)
    checks: list[RegimeRule] = Field(min_length=1, max_length=4)
    when: Literal["any_off", "all_off"] = "any_off"


class Tranches(Model):
    """A rotation's staggered rebalance (`engine.rotation.tranche_due`): the book is `count`
    equal sub-books, each its own holdings on its share of the capital; tranche k decides on the
    close `k` x `offset_sessions` sessions after its period's rebalance close (tranche 0 on that
    close) and trades at the next 09:20. Backtest only: live refuses such a config
    (`rotation_live.TRANCHES_NOT_LIVE`)."""

    count: int = Field(ge=2, le=8)
    offset_sessions: int = Field(ge=1, le=20)


class FundamentalQuality(Model):
    """A fundamentals screen's quality floor (`backtest.fundamentals`): a name is dropped when
    its ROCE is below `min_roce` (a fraction: 0.12 is 12%), its debt/equity above `max_gearing`
    (negative equity counts as above any cap), or, with `positive_cfo`, its latest year's cash
    flow from operations is not above 0. Each check is off when unset; at least one is set."""

    min_roce: float | None = Field(default=None, ge=-1, le=10)
    max_gearing: float | None = Field(default=None, ge=0, le=100)
    positive_cfo: bool = False

    @model_validator(mode="after")
    def _check(self) -> FundamentalQuality:
        if self.min_roce is None and self.max_gearing is None and not self.positive_cfo:
            raise ValueError("quality_without_check")
        return self


class FundamentalValue(Model):
    """A fundamentals screen's value cut (`backtest.fundamentals`): the `drop_pct` percent most
    expensive of the eligible names (rounded down) by `multiple`, each priced on the decision
    close, are dropped: `earnings_yield` (TTM profit / market cap) or `ebit_ev` (TTM EBIT /
    enterprise value, the inverse of EV/EBIT). Negative earnings count as the most expensive."""

    multiple: Literal["earnings_yield", "ebit_ev"]
    drop_pct: float = Field(default=20, gt=0, lt=100)


class Fundamentals(Model):
    """A rotation's point-in-time fundamentals screen (`backtest.fundamentals`), applied to the
    names passing the universe stage and the liquidity floor on each decision close: `quality`
    and then `value`, at least one. A figure is read from its public date (the research panel's
    rule: first-published before restated, a restated figure never before its own public date)
    plus `lag_sessions` sessions; one whose period ended more than `max_age_days` before the
    decision close counts as missing. ROCE, debt/equity and EV/EBIT do not apply to a financial
    (a bank, an NBFC, an insurer). A name without a figure a check needs is kept or dropped by
    `missing`; the run counts both in skips.csv. Backtest only: live refuses such a config
    (`rotation_live.FUNDAMENTALS_NOT_LIVE`)."""

    quality: FundamentalQuality | None = Field(default=None, exclude_if=lambda v: v is None)
    value: FundamentalValue | None = Field(default=None, exclude_if=lambda v: v is None)
    lag_sessions: int = Field(default=1, ge=0, le=126)
    max_age_days: int = Field(default=550, ge=90, le=2000)
    missing: Literal["keep", "drop"] = "keep"

    @model_validator(mode="after")
    def _check(self) -> Fundamentals:
        if self.quality is None and self.value is None:
            raise ValueError("fundamentals_without_screen")
        return self


class Rotation(Model):
    """A cross-sectional momentum rotation (`engine.rotation`). On the close of each `rebalance`
    session (the last of its month, of its half month or of its week) every member that passes
    the config's universe stage and has `min_bars` bars in the last `long_sessions` sessions is
    scored on its total-return closes (`score`: `riskadj` the mean of the z-scores of the
    `short_sessions` and `long_sessions` returns over their annualised `vol_sessions`
    volatility, `r6` the short return, `r12_1` the long return without the last `skip_sessions`,
    `hi52` the close over its `long_sessions` high), and at the next open the book holds the top
    `top_n`: a holding stays while it ranks within `buffer_rank` and is eligible, then the best
    names not held fill the rest. Each holding's target is an equal share of the sleeve's
    capital; a buy, top-up or trim under `min_change_pct` percent of the target is skipped, and
    with `reweight` false a held name keeps its size. No stop and no exit rule: a name leaves when
    it falls out of the buffer or the universe. With `market_filter` the regime gate off on the
    rebalance close empties the book. `max_per_industry` (unset: no cap) holds at most that many
    targets per industry (`engine.rotation.select`), the classification the risk policy's industry
    cap reads, point in time; `unknown_industry` says how a name without one counts under it
    (`free`, the default: never capped; `bucket`: every unknown name one industry);
    `scale_down` (unset: off) is the mid-period scale-down (`ScaleDown`). `liquidity` (unset:
    off) is the relative liquidity floor (`Liquidity`); `score_skip` ends both of `riskadj`'s
    returns `skip_sessions` before the decision close (its volatility still ends on it);
    `inverse_beta` (unset: equal weights) weights the targets by 1 / beta (`InverseBeta`);
    `offset_sessions` (0: the rebalance close itself) decides each rebalance that many sessions
    after its period's rebalance close instead (`engine.rotation.rebalance_night`; not with
    `tranches`); `tranches` (unset: one book) staggers the rebalance (`Tranches`);
    `refuse_near_limit` refuses a buy at or within one tick of the day's upper price band and
    holds a sale at or within one tick of its lower one (`engine.rotation.near_limit`);
    `industry_relative` ranks each name on its score less the median score of its industry that
    night (`engine.rotation.industry_relative`); `wide_book` (unset: off) holds more names while
    a breadth rule is off (`WideBook`); `lowvol_blend` (unset: off) ranks on the score blended
    with low volatility, after `industry_relative` (`LowVolBlend`); `fundamentals` (unset: off)
    screens the passers on point-in-time quality and value (`Fundamentals`). All of these are
    left out of the canonical form at their defaults, so stored configs keep their hash."""

    rebalance: Literal["month_end", "fortnight", "weekly"] = "month_end"
    offset_sessions: int = Field(default=0, ge=0, le=20, exclude_if=lambda v: not v)
    score: Literal["riskadj", "r12_1", "r6", "hi52"] = "riskadj"
    short_sessions: int = Field(default=126, ge=5, le=504)
    long_sessions: int = Field(default=252, ge=5, le=504)
    skip_sessions: int = Field(default=21, ge=0, le=126)
    vol_sessions: int = Field(default=252, ge=20, le=504)
    min_bars: int = Field(default=240, ge=1, le=504)
    top_n: int = Field(default=20, ge=1, le=200)
    buffer_rank: int = Field(default=40, ge=1, le=MAX_BUFFER)
    reweight: bool = True
    min_change_pct: float = Field(default=2.0, ge=0, le=100)
    market_filter: bool = False
    max_per_industry: int | None = Field(default=None, ge=1, le=200, exclude_if=lambda v: v is None)
    unknown_industry: Literal["free", "bucket"] = Field(
        default="free", exclude_if=lambda v: v == "free"
    )
    scale_down: ScaleDown | None = Field(default=None, exclude_if=lambda v: v is None)
    liquidity: Liquidity | None = Field(default=None, exclude_if=lambda v: v is None)
    score_skip: bool = Field(default=False, exclude_if=lambda v: not v)
    inverse_beta: InverseBeta | None = Field(default=None, exclude_if=lambda v: v is None)
    tranches: Tranches | None = Field(default=None, exclude_if=lambda v: v is None)
    refuse_near_limit: bool = Field(default=False, exclude_if=lambda v: not v)
    industry_relative: bool = Field(default=False, exclude_if=lambda v: not v)
    wide_book: WideBook | None = Field(default=None, exclude_if=lambda v: v is None)
    lowvol_blend: LowVolBlend | None = Field(default=None, exclude_if=lambda v: v is None)
    fundamentals: Fundamentals | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def _check(self) -> Rotation:
        if self.wide_book is not None:
            if self.wide_book.top_n <= self.top_n:
                raise ValueError("wide_book_not_wider")
            if not self.reweight:
                # a held name would keep its old weight as the book widens or narrows: cash idle
                raise ValueError("wide_book_needs_reweight")
            if wide_buffer_rank(self.buffer_rank, self.top_n, self.wide_book.top_n) > MAX_BUFFER:
                raise ValueError("wide_book_buffer_too_deep")
        if self.score_skip and (
            self.score != "riskadj" or self.skip_sessions >= self.short_sessions
        ):
            raise ValueError("score_skip_needs_riskadj_and_short_above_skip")
        if self.tranches is not None:
            if self.offset_sessions:
                raise ValueError("tranches_with_offset")
            if self.scale_down is not None:
                raise ValueError("tranches_with_scale_down")
            reach = (self.tranches.count - 1) * self.tranches.offset_sessions
            if reach >= MIN_PERIOD_SESSIONS[self.rebalance]:
                raise ValueError("tranches_beyond_period")
        if self.scale_down is not None and not self.reweight:
            # without reweight a held name keeps its size: the restore would never come
            raise ValueError("scale_down_needs_reweight")
        if self.unknown_industry != "free" and self.max_per_industry is None:
            raise ValueError("unknown_industry_without_cap")
        if self.buffer_rank < self.top_n:
            raise ValueError("buffer_rank_below_top_n")
        if self.short_sessions > self.long_sessions or self.skip_sessions >= self.long_sessions:
            raise ValueError("lookbacks_out_of_order")
        if self.min_bars > self.long_sessions:
            raise ValueError("min_bars_above_long_sessions")
        return self


# --- playbooks and the config -----------------------------------------------------------------


def _one_hard_stop(rules: Sequence[ExitRuleModel]) -> None:
    """Every exit stack has exactly one enabled hard stop: the stop fires only through this rule
    in a backtest and in shadow, while live the broker stop always rests; without it the evidence
    is of another strategy."""
    if sum(isinstance(e, ExitHardStop) and e.enabled for e in rules) != 1:
        raise ValueError("one_enabled_hard_stop")


class Playbook(Model):
    """HAT-BOT-050: a named setup, trigger, entry filters and one stop rule. No regime rule or
    sizing value: those are the bot's. `universe` and `exits`, when set, replace the bot's
    universe stage and exit stack for this playbook (`StrategyConfig.universe_for`,
    `exits_for`); left out of the canonical form when unset, so stored configs keep their hash."""

    name: str
    setup: SetupStage
    trigger: list[Instance] = Field(default_factory=list, max_length=MAX_INSTANCES)
    entry_filters: list[Instance] = Field(default_factory=list, max_length=MAX_INSTANCES)
    stop: StopRule
    universe: list[Instance] | None = Field(
        default=None, max_length=MAX_INSTANCES, exclude_if=lambda v: v is None
    )
    exits: list[ExitRule] | None = Field(
        default=None, min_length=1, max_length=20, exclude_if=lambda v: v is None
    )
    # The trigger validity window (S1 setups): a setup first found on night D stays on the
    # watchlist for the sessions D+1..D+`valid_sessions` unless closed, and is armed once
    # (`scan.SetupWindow`); unset, a row is valid for the next session only and the scan finds
    # it afresh each night.
    valid_sessions: int | None = Field(default=None, ge=1, le=20, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def _check(self) -> Playbook:
        if not NAME.match(self.name):
            raise ValueError("bad_name")
        if self.universe is not None:
            if any(i.stage != "universe" for i in self.universe):
                raise ValueError("wrong_stage")
            # the eligible rank is the percentile among the bot's universe stage passers
            if any(i.params.get("basis") == "eligible" for i in self.setup.criteria):
                raise ValueError("eligible_rank_needs_bot_universe")
            object.__setattr__(self, "universe", _sorted_unique(self.universe))
        if self.exits is not None:
            _one_hard_stop(self.exits)
        object.__setattr__(self, "trigger", _sorted_unique(self.trigger))
        object.__setattr__(self, "entry_filters", _sorted_unique(self.entry_filters))
        # A pre-open playbook's candidates come from the gap scan, which has no setup levels:
        # only the opening range can be its trigger level, else it could never trigger.
        if self.preopen and any(
            i.type == PRICE_BREAKS_LEVEL and i.params.get("level") != LEVEL_OPENING_RANGE
            for i in self.trigger
        ):
            raise ValueError("preopen_level_not_opening_range")
        # A stop order rests from 09:20 and a next-session entry buys then: neither waits for a
        # level of the session's own bars, so neither reads the opening range.
        found = self.level_trigger
        if (
            found is not None
            and found.entry_timing in TICK_TIMINGS
            and (self.preopen or LEVEL_OPENING_RANGE in level_names(found.level))
        ):
            raise ValueError("tick_entry_needs_setup_level")
        # Live counts the volume of a bar still in progress up to the trade; the 5-minute replay
        # cannot know how much of a bar came before its trade, so the two could not agree.
        if (
            found is not None
            and found.entry_timing in TICK_TIMINGS
            and any(i.enabled and i.type == VOLUME_PACE for i in self.trigger)
        ):
            raise ValueError("tick_entry_no_volume_pace")
        # Every level a trigger names is one its setup exposes or the opening range (HAT-BOT-071),
        # else the playbook could never trigger.
        exposed = {LEVEL_OPENING_RANGE, *self.setup_levels}
        breaks = [i for i in self.trigger if i.type == PRICE_BREAKS_LEVEL and i.enabled]
        for instance in breaks:
            if not set(level_names(instance.params["level"])) <= exposed:
                raise ValueError("level_not_exposed")
        # One trigger level (HAT-BOT-071): live, the scan and the backtest all read this one
        # instance's expression (`level_expression`), so two could not disagree.
        if len(breaks) > 1:
            raise ValueError("one_trigger_level")
        return self

    @property
    def setup_levels(self) -> tuple[str, ...]:
        """The levels the playbook's enabled setup criteria expose (`CriterionType.levels`), in
        criterion order: the scan stores these with each watchlist row."""
        found: dict[str, None] = {}
        for instance in self.setup.criteria:
            if instance.enabled:
                found.update(dict.fromkeys(get_type(instance.type).levels))
        return tuple(found)

    @property
    def level_trigger(self) -> PriceBreaksLevelParams | None:
        """The parameters of the playbook's enabled `price_breaks_level` trigger, None without
        one (`one_trigger_level`: at most one)."""
        for instance in self.trigger:
            if instance.type == PRICE_BREAKS_LEVEL and instance.enabled:
                return PriceBreaksLevelParams.model_validate(instance.params)
        return None

    @property
    def entry_timing(self) -> str:
        """When the level trigger takes the entry (`PriceBreaksLevelParams.entry_timing`):
        `intraday_break` without one."""
        found = self.level_trigger
        return INTRADAY_BREAK if found is None else found.entry_timing

    @property
    def at_close(self) -> bool:
        """The level trigger enters at the daily close (`entry_timing: daily_close`)."""
        return self.entry_timing == DAILY_CLOSE

    @property
    def on_ticks(self) -> bool:
        """The level trigger fires on a trade (`stop_order`, `next_session`), not on a final
        5-minute bar (`TriggerMonitor.on_tick`)."""
        return self.entry_timing in TICK_TIMINGS

    @property
    def next_session(self) -> bool:
        """The level trigger enters the session after a close above the level (`next_session`):
        its candidates are the previous session's watchlist rows."""
        return self.entry_timing == NEXT_SESSION

    @property
    def level_expression(self) -> str | None:
        """The level of the playbook's enabled `price_breaks_level` trigger, None without one."""
        for instance in self.trigger:
            if instance.type == PRICE_BREAKS_LEVEL and instance.enabled:
                return str(instance.params["level"])
        return None

    @property
    def gap_min_pct(self) -> Decimal | None:
        """The least `min_pct` of the playbook's enabled `gap_up` triggers, None without one."""
        found = [
            dec(GapUpParams.model_validate(i.params).min_pct)
            for i in self.trigger
            if i.type == GAP_UP and i.enabled
        ]
        return min(found, default=None)

    @property
    def preopen(self) -> bool:
        """A pre-open playbook (HAT-BOT-052): one of its criteria, enabled or not, needs the
        pre-open data (`data_needs`), so its candidates come from the gap scan at the open, never
        from the nightly watchlist, and the daily-bar backtest cannot have its trades."""
        instances = (*self.setup.criteria, *self.trigger, *self.entry_filters)
        return any(PREOPEN in get_type(i.type).data_needs for i in instances)


class StrategyConfig(Model):
    bot: str
    market: Literal["NSE"] = "NSE"
    universe: list[Instance] = Field(max_length=MAX_INSTANCES)
    regime: Regime
    playbooks: list[Playbook] = Field(max_length=8)
    exits: list[ExitRule] = Field(max_length=20)
    # A rotation strategy (`Rotation`), which has no playbook and no exit rule. Left out of the
    # canonical form when unset, so the stored configs keep their hash.
    rotation: Rotation | None = Field(default=None, exclude_if=lambda v: v is None)
    # One watchlist row per instrument a night (S1 setups): the first playbook's in config
    # order, recording every setup found for it; the others keep their windows (`scan`).
    one_setup_per_instrument: bool = Field(default=False, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def _check(self) -> StrategyConfig:
        if not NAME.match(self.bot):
            raise ValueError("bad_name")
        object.__setattr__(self, "universe", _sorted_unique(self.universe))
        if self.rotation is not None:
            if self.playbooks or self.exits:
                raise ValueError("rotation_with_playbooks_or_exits")
            return self
        if not self.playbooks:
            raise ValueError("no_playbook")
        names = [p.name for p in self.playbooks]
        if len(set(names)) != len(names):
            raise ValueError("duplicate_playbook")
        _one_hard_stop(self.exits)
        return self

    def universe_for(self, playbook: str) -> list[Instance]:
        """The universe stage of `playbook`: its own when set, else the bot's."""
        own = self.playbook(playbook).universe
        return self.universe if own is None else own

    def exits_for(self, playbook: str) -> list[ExitRule]:
        """The exit stack of `playbook`: its own when set, else the bot's (the bot's for a name
        the config does not have, such as a stored signal's playbook since renamed)."""
        found = next((p for p in self.playbooks if p.name == playbook), None)
        return self.exits if found is None or found.exits is None else found.exits

    def to_json(self) -> dict[str, Any]:
        """The canonical stored form: plain JSON data, every default explicit."""
        return self.model_dump(mode="json")

    def hash(self) -> str:
        return _hash(self.to_json())

    def playbook(self, name: str) -> Playbook:
        for playbook in self.playbooks:
            if playbook.name == name:
                return playbook
        raise ConfigError([(name, "unknown_playbook")])


# --- parsing ----------------------------------------------------------------------------------

_SECTION_STAGE = {"universe": "universe", "trigger": "trigger", "entry_filters": "entry_filter"}


def risk_key_paths(value: object, path: str = "") -> list[str]:
    """Paths of every mapping key, at any depth, that names a risk, size or capital parameter."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and (key in POLICY_KEYS or RISK_KEY.search(key)):
                found.append(where)
            found.extend(risk_key_paths(item, where))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            found.extend(risk_key_paths(item, f"{path}[{index}]"))
    return found


def _instances(raw: object, stage: str) -> object:
    """Fill `stage` and `order` from the section and the position."""
    if not isinstance(raw, list):
        return raw
    out: list[object] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            out.append(item)
            continue
        filled = dict(item)
        filled.setdefault("stage", stage)
        filled.setdefault("order", index)
        out.append(filled)
    return out


def _playbook(raw: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    setup = out.get("setup")
    if isinstance(setup, Mapping):
        setup = dict(setup)
        setup["criteria"] = _instances(setup.get("criteria", []), "setup")
        out["setup"] = setup
    for key in ("trigger", "entry_filters"):
        out[key] = _instances(out.get(key, []), _SECTION_STAGE[key])
    if out.get("universe") is not None:
        out["universe"] = _instances(out["universe"], "universe")
    return out


def normalise_raw(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The seeds' YAML shape (or the canonical one) as the canonical shape's input. `version`
    is not part of a config (the database numbers versions)."""
    out = {k: v for k, v in raw.items() if k != "version"}
    out["universe"] = _instances(out.get("universe", []), "universe")
    if "rotation" in out:  # a rotation strategy has no playbook and no exit rule
        out.setdefault("playbooks", [])
        out.setdefault("exits", [])
    if "playbooks" in out:
        playbooks = out["playbooks"]
        out["playbooks"] = (
            [_playbook(p) if isinstance(p, Mapping) else p for p in playbooks]
            if isinstance(playbooks, list)
            else playbooks
        )
    else:
        inline = {k: out.pop(k) for k in ("setup", "trigger", "entry_filters", "stop") if k in out}
        out["playbooks"] = [_playbook({"name": DEFAULT_PLAYBOOK, **inline})]
    return out


def _problems(error: ValidationError) -> list[tuple[str, str]]:
    problems = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"])
        code = (
            str(item["msg"]).removeprefix("Value error, ")
            if item["type"] == "value_error"
            else (item["type"])
        )
        problems.append((where, code))
    return problems


def parse_config(raw: Mapping[str, Any]) -> StrategyConfig:
    """Validate and normalise a submitted config, or raise `ConfigError` with field-level
    problems and no submitted value. The risk-key scan runs first."""
    if not isinstance(raw, Mapping):
        raise ConfigError([("", "not_a_mapping")])
    risky = risk_key_paths(raw)
    if risky:
        raise ConfigError([(path, "risk_key") for path in risky])
    try:
        return StrategyConfig.model_validate(normalise_raw(raw))
    except ValidationError as error:
        raise ConfigError(_problems(error)) from None


__all__ = [
    "DEFAULT_PLAYBOOK",
    "DEFAULT_THRESHOLD",
    "REGISTRY",
    "STAGES",
    "ConfigError",
    "Instance",
    "Playbook",
    "Rotation",
    "ScaleDown",
    "SetupStage",
    "StrategyConfig",
    "parse_config",
    "risk_key_paths",
]
