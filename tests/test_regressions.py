"""Boundary cases the main suites did not pin down.

Every case here came from an audit finding: a wrong result that a passing test
suite still allowed.  Keeping them together makes the exact failure mode
visible instead of burying it in a feature test.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from rancho.agronomy import AgronomyModel
from rancho.climate import build_soil_field
from rancho.engine import run_id_for
from rancho.scenario import ScenarioConfig, WeatherConfig
from rancho.weather import OpenMeteoClient, WeatherError, _column

# ---------------------------------------------------------------------------
# Spatial irrigation coverage
# ---------------------------------------------------------------------------


def test_uniform_soil_still_honours_irrigation_coverage() -> None:
    """A constant field_capacity used to make the quantile mask all-True."""
    cfg = ScenarioConfig(
        crop="tomato",
        rows=8,
        cols=8,
        soil_pattern="uniform",
        irrigation=True,
        irrigation_coverage=0.5,
    )
    soil = build_soil_field(
        cfg.soil,
        rows=cfg.rows,
        cols=cfg.cols,
        pattern=cfg.soil_pattern,
        variation=cfg.soil_variation,
        seed=cfg.seed,
        elevation=np.zeros((cfg.rows, cfg.cols)),
    )
    zone = AgronomyModel._irrigation_zone(cfg, soil)
    share = float(zone.mean())
    assert 0.4 <= share <= 0.6, f"uniform soil served {share:.0%} instead of 50%"


# ---------------------------------------------------------------------------
# Config validation that `model_copy(update=)` used to bypass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("rows", "cols"), [(0, 34), (200, 34), (26, 200)])
def test_with_grid_rejects_out_of_range_geometry(rows: int, cols: int) -> None:
    cfg = ScenarioConfig()
    with pytest.raises(ValueError):
        cfg.with_grid(rows, cols)


def test_sowing_doy_366_rejected_in_a_non_leap_year() -> None:
    with pytest.raises(ValueError, match="只有 365 天"):
        ScenarioConfig(
            sowing_doy=366,
            weather=WeatherConfig(source="open-meteo", year=2025),
        )


def test_sowing_doy_366_allowed_in_a_leap_year() -> None:
    cfg = ScenarioConfig(
        sowing_doy=366,
        weather=WeatherConfig(source="open-meteo", year=2024),
    )
    assert cfg.sowing_doy == 366


def test_weather_flags_are_part_of_the_cache_key() -> None:
    base = ScenarioConfig()
    assert run_id_for(base) != run_id_for(
        base.model_copy(update={"weather": WeatherConfig(offline=True)})
    )


# ---------------------------------------------------------------------------
# Weather windows and non-finite measurements
# ---------------------------------------------------------------------------


def test_window_past_forecast_horizon_is_rejected_before_the_request() -> None:
    client = OpenMeteoClient()
    start = date.today() + timedelta(days=14)
    with pytest.raises(WeatherError, match="结束日"):
        client.fetch(13.69, -89.22, start, 30)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "NaN"])
def test_non_finite_measurements_become_missing(value: object) -> None:
    parsed = _column({"tmax_c": [20.0, value, 22.0]}, "tmax_c", 3)
    assert parsed[1] is None
    assert all(math.isfinite(number) for number in _interpolate_values(parsed))


def _interpolate_values(values: list[float | None]) -> list[float]:
    from rancho.weather import _interpolate

    return _interpolate(values)[0]


def test_cache_write_failure_does_not_fail_the_fetch(tmp_path: Path, monkeypatch) -> None:
    from rancho import weather as module

    payload = {
        "daily": {
            "time": ["2025-01-01"],
            **{name: [1.0] for name in module.DAILY_FIELDS},
        }
    }
    monkeypatch.setattr(module, "_get_json", lambda *args: payload)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "write_text", fail)
    series = OpenMeteoClient(cache_dir=tmp_path).fetch(13.69, -89.22, date(2025, 1, 1), 1)
    assert len(series.days) == 1


# ---------------------------------------------------------------------------
# Logger parity: the optimisation must not change any rendered value
# ---------------------------------------------------------------------------


def test_fast_logger_changes_no_rendered_value(tmp_path: Path) -> None:
    """The custom_json columns Rancho skips are never read by build_bundle."""
    from contextlib import contextmanager

    import rancho.engine as engine

    cfg = ScenarioConfig(crop="wheat", rows=6, cols=8, days=20)

    def run(fast: bool, root: Path) -> dict[str, Any]:
        if not fast:
            saved = engine.fast_state_logger

            @contextmanager
            def noop():
                yield

            engine.fast_state_logger = noop
        try:
            return engine.run_scenario(cfg, root)
        finally:
            if not fast:
                engine.fast_state_logger = saved

    fast = run(True, tmp_path / "fast")
    slow = run(False, tmp_path / "slow")
    for bundle in (fast, slow):
        bundle.pop("created_at", None)
        bundle["meta"].pop("elapsed_s", None)
    assert json.dumps(fast, sort_keys=True) == json.dumps(slow, sort_keys=True)
