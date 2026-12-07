"""Tests for reusable battery-analysis notebook helpers."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest
from matplotlib.colors import to_rgb

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analysis_helpers  # noqa: E402


def test_average_repeated_runs_means_floats_and_preserves_non_averaged_values():
    repeated = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"] * 3,
            "run_id": ["T51"] * 3,
            "policy": ["2f"] * 3,
            "batch": [200] * 3,
            "reqs_in": [1000] * 3,
            "reqs_fallback_assigned": [2, 4, 6],
            "elapsed_s": [1.0, 2.0, 3.0],
            "carb_saving": [10.0, 20.0, 30.0],
            "path": ["rep01", "rep02", "rep03"],
        }
    )

    result = analysis_helpers.average_repeated_runs(
        repeated,
        ["scenario_id", "run_id", "policy", "batch"],
    )

    assert len(result) == 1
    assert result.loc[0, "elapsed_s"] == 2.0
    assert result.loc[0, "carb_saving"] == 20.0
    assert result.loc[0, "reqs_fallback_assigned"] == 2
    assert result["reqs_fallback_assigned"].dtype.kind in "iu"
    assert result.loc[0, "reqs_in"] == 1000
    assert result["reqs_in"].dtype.kind in "iu"
    assert result.loc[0, "policy"] == "2f"
    assert result.loc[0, "path"] == "rep01"


def test_average_repeated_runs_rejects_missing_grouping_columns():
    with pytest.raises(ValueError, match="grouping columns"):
        analysis_helpers.average_repeated_runs(
            pd.DataFrame({"scenario_id": ["scenario_a"]}),
            ["scenario_id", "run_id"],
        )


def test_display_by_scenario_accepts_scenario_id_index(monkeypatch):
    displayed = []
    data = pd.DataFrame(
        {"carb_saving": [10.0, 20.0]},
        index=pd.MultiIndex.from_tuples(
            [(0.5, "scenario_a"), (0.5, "scenario_b")],
            names=["thresh", "scenario_id"],
        ),
    )
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_COLORS", False)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_HEADINGS", False)

    analysis_helpers.display_by_scenario(data)

    assert len(displayed) == 2
    assert [frame["scenario_id"].iloc[0] for frame in displayed] == [
        "scenario_a",
        "scenario_b",
    ]
    assert all("thresh" in frame.columns for frame in displayed)


def test_setting_scenario_color_source_rebuilds_a_stale_palette(monkeypatch):
    scenario_ids = [
        "scen_1500_92_FLAT_IP_L",
        "scen_1800_230_FLAT_IP_L",
        "scen_2000_120_FLAT_IP_L",
    ]
    source = pd.DataFrame({"scenario_id": scenario_ids})

    cached_ids = [f"previous_scenario_{index}" for index in range(14)]
    cached_colors = analysis_helpers.sns.husl_palette(
        n_colors=len(cached_ids),
        s=0.5,
        l=0.36,
    ).as_hex()
    monkeypatch.setattr(
        analysis_helpers,
        "_SCENARIO_COLOR_MAP",
        dict(zip(cached_ids, cached_colors)),
    )
    monkeypatch.setattr(analysis_helpers, "_SCENARIO_COLOR_MAP_THEME", "dark")
    monkeypatch.setattr(analysis_helpers, "SCENARIO_COLOR_THEME", "dark")
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_COLORS", True)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_HEADINGS", False)
    monkeypatch.setattr(analysis_helpers, "_SCENARIO_COLOR_SOURCE", None)
    monkeypatch.setattr(analysis_helpers, "_display", lambda _: None)

    analysis_helpers.set_scenario_color_source(source)
    analysis_helpers.display_by_scenario(source)

    colors = [
        to_rgb(analysis_helpers._SCENARIO_COLOR_MAP[scenario_id])
        for scenario_id in scenario_ids
    ]
    assert set(analysis_helpers._SCENARIO_COLOR_MAP) == set(scenario_ids)
    assert all(
        sum((left - right) ** 2 for left, right in zip(color_a, color_b)) ** 0.5
        > 0.2
        for index, color_a in enumerate(colors)
        for color_b in colors[index + 1 :]
    )
