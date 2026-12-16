"""The rotation's low-volatility blend at its seam (`engine.rotation.volatilities`,
`lowvol_blend`, `ranking`): the key is set through a run override and left out of the canonical
form when unset, and the ranking it gives is the reference study's (variant I1 of the defensive
partner test: score 0.5 z(riskadj) + 0.5 z(-vol) over the night's scored names, vol the sample
deviation of the last 252 daily total returns) for the same closes. Also `compare --offsets`'
refusal of runs read from different data (`same_but_offset`)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from app.hat.backtest.compare import same_but_offset
from app.hat.backtest.overrides import Overrides, parse_set
from app.hat.engine import rotation
from app.hat.engine.strategy.config import LowVolBlend, Rotation, parse_config
from app.hat.engine.strategy.versions import seed_config

BLEND = '{"weight": 0.5, "sessions": 252}'


def test_the_key_is_left_out_unset_and_set_through_a_run_override() -> None:
    assert "lowvol_blend" not in Rotation().model_dump(mode="json")
    base = seed_config("momentum-rotation")
    found = Overrides(sets=(parse_set(f"rotation.lowvol_blend={BLEND}"),)).apply_config(base)
    assert found.to_json()["rotation"]["lowvol_blend"] == {"weight": 0.5, "sessions": 252}
    assert found.hash() != base.hash()
    assert parse_config(found.to_json()).hash() == found.hash()


@pytest.mark.parametrize("fields", [{"weight": 0}, {"weight": 1.5}, {"sessions": 10}])
def test_a_blend_out_of_range_is_refused(fields: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        LowVolBlend.model_validate(fields)


def test_the_window_grows_only_for_a_blend_longer_than_the_lookbacks() -> None:
    plain = rotation.window_rows(Rotation())
    assert rotation.window_rows(Rotation(lowvol_blend={"sessions": 252})) == plain
    assert rotation.window_rows(Rotation(lowvol_blend={"sessions": 400})) == 400 + 1 + 10


def test_volatility_reads_the_last_sessions_raw_returns_and_skips_a_missing_bar() -> None:
    closes = np.array(
        [
            [50.0, 100.0, 100.0],  # outside the window of 3 sessions
            [100.0, 100.0, np.nan],
            [110.0, np.nan, np.nan],
            [99.0, 105.0, np.nan],
            [99.0, 110.25, 100.0],
        ]
    )
    found = rotation.volatilities(closes, 3)
    assert found[0] == pytest.approx(np.std([0.10, -0.10, 0.0], ddof=1))
    # the returns beside the missing bar are left out, not carried over: one return is too few
    assert math.isnan(found[1])
    assert math.isnan(found[2])


def _study_i1(closes: np.ndarray, rules: Rotation) -> list[int]:
    """The reference: the columns the study's I1 ranks, best first, from its own formulas."""
    base = rotation.scores(closes, rules)
    cols = [int(c) for c in np.flatnonzero(np.isfinite(base))]
    cols.sort(key=lambda c: (-base[c], c))
    w = closes[-253:][:, cols]
    with np.errstate(divide="ignore", invalid="ignore"):
        rr = w[1:] / w[:-1] - 1
    vol = np.nanstd(rr, axis=0, ddof=1)

    def zs(x: np.ndarray) -> np.ndarray:
        m = np.isfinite(x)
        out = np.full(len(x), np.nan)
        out[m] = (x[m] - x[m].mean()) / x[m].std(ddof=1)
        return out

    sc = 0.5 * zs(base[cols]) + 0.5 * zs(-vol)
    order = np.lexsort((np.arange(len(cols)), -np.nan_to_num(sc, nan=-1e9)))
    return [cols[j] for j in order if np.isfinite(sc[j])]


def test_the_blended_ranking_is_the_reference_studys() -> None:
    rules = Rotation(lowvol_blend={"weight": 0.5, "sessions": 252})
    rows, names = rotation.window_rows(rules), 40
    rng = np.random.default_rng(7)
    sigma = rng.uniform(0.005, 0.04, names)
    drift = rng.uniform(-0.001, 0.002, names)
    closes = 100 * np.cumprod(1 + drift + sigma * rng.standard_normal((rows, names)), axis=0)
    closes[rng.random((rows, names)) < 0.01] = np.nan  # scattered missing bars
    closes[:-100, 3] = np.nan  # too few bars: not scored, its volatility counts for no one
    passers = [f"n{c:02d}" for c in range(names)]
    found = [name for name, _ in rotation.ranking(passers, closes, rules)]
    assert found == [passers[c] for c in _study_i1(closes, rules)]
    assert "n03" not in found
    plain = [name for name, _ in rotation.ranking(passers, closes, Rotation())]
    assert sorted(found) == sorted(plain)
    assert found != plain


def test_full_weight_ranks_the_scored_names_by_low_volatility_alone() -> None:
    rules = Rotation(lowvol_blend={"weight": 1, "sessions": 252})
    rows = rotation.window_rows(rules)
    steps = np.where(np.arange(rows) % 2 == 0, 1.0, -1.0)[:, None] * [0.03, 0.01, 0.02]
    closes = 100 * np.cumprod(1 + 0.002 + steps, axis=0)
    ranks = rotation.ranking(["hi", "lo", "mid"], closes, rules)
    assert [name for name, _ in ranks] == ["lo", "mid", "hi"]


def test_full_weight_ranks_on_volatility_even_when_the_scores_have_no_spread() -> None:
    values = np.array([1.0, 1.0, 1.0, np.nan])  # zero spread: the score z-scores are all NaN
    vol = np.array([0.03, 0.01, 0.02, 0.001])
    found = rotation.lowvol_blend(values, vol, LowVolBlend(weight=1))
    assert np.argsort(-found[:3]).tolist() == [1, 2, 0]
    assert math.isnan(found[3])  # not scored: not ranked, however low its volatility


def _run(offset: int, snapshot: str) -> dict[str, object]:
    rotation_keys = {"top_n": 20, "offset_sessions": offset}
    return {
        "config": {"resolved": {"strategy": {"rotation": rotation_keys}}},
        "data": {"period_start": "2013-01-01", "period_end": "2021-12-31",
                 "universe": "NIFTY500", "data_snapshot_id": snapshot},
    }  # fmt: skip


def test_an_offset_sweep_over_a_data_revision_is_refused() -> None:
    # compare --offsets: a changed data snapshot must not pass as an offset effect
    same_but_offset([_run(0, "a"), _run(5, "a")])
    with pytest.raises(ValueError, match="offsets_data_differs"):
        same_but_offset([_run(0, "a"), _run(5, "b")])
