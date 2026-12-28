"""Tests for battery-analysis notebook setup and data preparation."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analysis_helpers  # noqa: E402
import analysis_setup  # noqa: E402
import nb_utils  # noqa: E402
import save_results  # noqa: E402


def _raw_results() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "run_id": ["T04", "T04", "OTHER"],
            "scenario_id": ["scenario_b", "scenario_a", "scenario_a"],
            "reqs_in": [100, 100, 100],
            "reqs_out": [90, 91, 92],
            "batch": [8, 4, 2],
            "policy": ["online_2f", "offline_random_slot", "online_hazard"],
            "carb_saving": [50.123456, 45.987654, 30.123456],
            "elapsed_s": [10.123456, 11.123456, 12.123456],
            "error": [0.123456, 1.234567, 0.987654],
            "thresh": [0.55, 1.44, 0.95],
            "carb_cost": [100.123456, 110.123456, 120.123456],
            "reqs_fallback_assigned": [2, 1, 0],
            "paral": [1, 1, 1],
            "solver_ms": [0.123456, 0.234567, 0.345678],
            "peak_concurrent_workers": [1, 1, 1],
            "avg_concurrent_workers": [1.0, 1.0, 1.0],
            "baseline_carb_cost": [200.123456, 220.123456, 240.123456],
            "path": ["T04/rep1", "T04/rep2", "OTHER/rep1"],
        }
    )


def test_results_directory_is_resolved_relative_to_the_aggregator():
    assert save_results.RESULTS_DIR == (
        Path(save_results.__file__).resolve().parent / "results"
    )


def test_prepare_analysis_data_normalizes_only_the_analysis_copy(monkeypatch):
    source = _raw_results()
    original = source.copy(deep=True)
    color_sources = []
    monkeypatch.setattr(
        analysis_helpers,
        "set_scenario_color_source",
        color_sources.append,
    )

    df_all, df = analysis_setup.prepare_analysis_data(source)

    pd.testing.assert_frame_equal(source, original)
    assert df_all["policy"].tolist() == ["hazard", "offline_random_slotflav", "2f"]
    assert df_all["thresh"].tolist() == [1.0, 1.4, 0.6]
    assert df_all["carb_saving"].tolist() == [30.123456, 45.987654, 50.123456]
    assert df_all["fallback"].tolist() == [0, 1, 2]
    assert df_all.columns[df_all.columns.get_loc("fallback") + 1] == "paral"
    assert "reqs_fallback_assigned" not in df_all
    assert "peak_concurrent_workers" not in df_all
    assert df["path"].tolist() == ["T04/rep2", "T04/rep1"]
    assert color_sources[0] is not source
    pd.testing.assert_frame_equal(color_sources[0], df_all)


def test_prepare_analysis_data_rejects_missing_presentation_columns():
    with pytest.raises(ValueError, match="peak_concurrent_workers"):
        analysis_setup.prepare_analysis_data(pd.DataFrame({"path": ["T04"]}))


def test_aggregate_analysis_data_runs_and_validates_the_saved_aggregate(
    monkeypatch,
    tmp_path,
):
    calls = []
    source = _raw_results()
    monkeypatch.setattr(analysis_setup, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(
        save_results,
        "aggregate_and_save",
        lambda **kwargs: calls.append(kwargs) or source,
    )
    monkeypatch.setattr(
        nb_utils,
        "require_output_schema",
        lambda path, *, schema_name: calls.append((path, schema_name)),
    )
    monkeypatch.setattr(
        analysis_helpers,
        "set_scenario_color_source",
        lambda data: None,
    )

    df_all = analysis_setup.aggregate_analysis_data(prefix_regex=r"^T04")

    assert calls[0] == {
        "prefix_regex": r"^T04",
        "sort_by": analysis_setup.SORTING_CRITERIA,
    }
    assert calls[1] == (
        tmp_path / "aggregated_battery_results.csv",
        "carbonshift.battery-aggregate",
    )
    assert len(df_all) == 3
