"""Tests for reusable battery-analysis notebook helpers."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest
from matplotlib.colors import to_rgb
from pandas.io.formats.style import Styler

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


def test_sort_by_criteria_places_offline_policies_last_lexicographically():
    data = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"] * 5 + ["scenario_b"] * 2,
            "policy": [
                "offline_z",
                "singleton_best",
                "offline_2f",
                "2f",
                "bandit",
                "offline_2f",
                "2f",
            ],
            "batch": [1, 1, 1, 1, 1, 1, 1],
        }
    )

    result = analysis_helpers.sort_by_criteria(
        data,
        ["scenario_id", "policy", "batch"],
    )

    assert result["policy"].tolist() == [
        "2f",
        "bandit",
        "singleton_best",
        "offline_2f",
        "offline_z",
        "2f",
        "offline_2f",
    ]
    assert data["policy"].tolist()[0] == "offline_z"


def test_sort_by_criteria_sorts_carbon_saving_descending_by_default():
    data = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"] * 4,
            "policy": ["2f", "2f", "offline_2f", "offline_2f"],
            "carb_saving": [10.0, 40.0, 20.0, 30.0],
        }
    )
    criteria = ["scenario_id", "policy", "carb_saving"]

    descending = analysis_helpers.sort_by_criteria(data, criteria)
    ascending = analysis_helpers.sort_by_criteria(
        data,
        criteria,
        carb_saving_descending=False,
    )

    assert descending["carb_saving"].tolist() == [40.0, 10.0, 30.0, 20.0]
    assert ascending["carb_saving"].tolist() == [10.0, 40.0, 20.0, 30.0]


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
    frames = [frame.data if isinstance(frame, Styler) else frame for frame in displayed]
    assert [frame["scenario_id"].iloc[0] for frame in frames] == [
        "scenario_a",
        "scenario_b",
    ]
    assert all("thresh" in frame.columns for frame in frames)


def test_display_by_scenario_hides_path_by_default_without_mutating_input(monkeypatch):
    displayed = []
    data = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"],
            "value": [1.234],
            "path": ["T01/rep01"],
        }
    )
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_COLORS", False)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_HEADINGS", False)

    analysis_helpers.display_by_scenario(data)

    assert not analysis_helpers.SHOW_PATH_COLUMN
    assert len(displayed) == 1
    assert "path" not in displayed[0].data.columns
    assert "path" in data.columns


def test_display_by_scenario_can_show_path_for_non_scenario_tables(monkeypatch):
    displayed = []
    data = pd.DataFrame({"value": [1.234], "path": ["T01/rep01"]})
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    monkeypatch.setattr(analysis_helpers, "SHOW_PATH_COLUMN", True)

    analysis_helpers.display_by_scenario(data)

    assert len(displayed) == 1
    assert "path" in displayed[0].data.columns


def test_display_error_threshold_tables_groups_tables_by_threshold(monkeypatch):
    scenario_calls = []
    displayed = []
    top_by_scenario = pd.DataFrame(
        {
            "thresh": [1.0, 0.5, 1.0, 0.5],
            "scenario_id": ["scenario_b", "scenario_a", "scenario_a", "scenario_b"],
            "policy": ["policy_1"] * 4,
            "mean_error": [0.123456] * 4,
        }
    )
    top_overall = pd.DataFrame(
        {
            "thresh": [1.0, 0.5],
            "policy": ["policy_1", "policy_2"],
            "mean_error": [0.654321, 0.123456],
        }
    )
    monkeypatch.setattr(
        analysis_helpers,
        "display_by_scenario",
        lambda data, **kwargs: scenario_calls.append((data.copy(), kwargs)),
    )
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    analysis = {
        "scenario_summary": pd.DataFrame(),
        "overall_summary": pd.DataFrame(),
        "run_id": "T40",
        "table_top_n": 1,
        "top_by_scenario": top_by_scenario,
        "top_overall": top_overall,
    }

    returned_scenario, returned_overall = (
        analysis_helpers.display_error_threshold_tables(analysis)
    )

    assert len(scenario_calls) == 1
    _, kwargs = scenario_calls[0]
    assert kwargs["shade_by"] == "thresh"
    assert kwargs["formatters"]["thresh"] == "{:.1f}"
    assert kwargs["formatters"]["mean_error"] == "{:.2f}"
    overall_tables = [
        value for value in displayed if isinstance(value, Styler)
    ]
    assert len(overall_tables) == 1
    assert overall_tables[0].data["thresh"].tolist() == [0.5, 1.0]
    overall_html = overall_tables[0].to_html()
    assert "0.5" in overall_html
    assert "0.12" in overall_html
    assert "0.65" in overall_html
    assert returned_scenario is top_by_scenario
    assert returned_overall is top_overall


def test_display_by_scenario_shades_and_formats_threshold_groups(monkeypatch):
    displayed = []
    data = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"] * 4,
            "thresh": [1.0, 0.5, 1.0, 0.5],
            "error": [0.123456, 0.234567, 0.345678, 0.456789],
        }
    )
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_COLORS", True)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_HEADINGS", False)
    monkeypatch.setattr(analysis_helpers, "SCENARIO_COLOR_THEME", "dark")
    monkeypatch.setattr(analysis_helpers, "_SCENARIO_COLOR_MAP", {"scenario_a": "#aa0000"})
    monkeypatch.setattr(analysis_helpers, "_SCENARIO_COLOR_MAP_THEME", "dark")

    analysis_helpers.display_by_scenario(
        data,
        shade_by="thresh",
        formatters={"thresh": "{:.1f}", "error": "{:.2f}"},
    )

    assert len(displayed) == 1
    table = displayed[0]
    assert table.data["thresh"].tolist() == [0.5, 0.5, 1.0, 1.0]
    table_html = table.to_html()
    assert "0.5" in table_html
    assert "0.12" in table_html
    assert "0.46" in table_html
    table._compute()
    row_colors = [
        dict(table.ctx[(row, 0)])["background-color"]
        for row in range(len(table.data))
    ]
    assert row_colors[0] == row_colors[1]
    assert row_colors[2] == row_colors[3]
    assert row_colors[0] != row_colors[2]


def test_display_by_scenario_defaults_to_two_decimal_floats(monkeypatch):
    displayed = []
    data = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"],
            "thresh": [0.55],
            "metric": [1.234567],
        }
    )
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_COLORS", False)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_HEADINGS", False)

    analysis_helpers.display_by_scenario(data)

    assert len(displayed) == 1
    table_html = displayed[0].to_html()
    assert "0.6" in table_html
    assert "1.23" in table_html
    assert "1.234567" not in table_html


def test_display_by_scenario_keeps_threshold_at_one_decimal(monkeypatch):
    displayed = []
    data = pd.DataFrame(
        {
            "scenario_id": ["scenario_a"],
            "thresh": [0.55],
            "metric": [1.234567],
        }
    )
    monkeypatch.setattr(analysis_helpers, "_display", displayed.append)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_COLORS", False)
    monkeypatch.setattr(analysis_helpers, "SHOW_SCENARIO_HEADINGS", False)

    analysis_helpers.display_by_scenario(
        data,
        formatters={"thresh": "{:.3f}"},
    )

    table_html = displayed[0].to_html()
    assert "0.6" in table_html
    assert "0.550" not in table_html
    assert "1.23" in table_html


def test_policy_saving_plot_uses_fixed_threshold_ticks(monkeypatch):
    monkeypatch.setattr(analysis_helpers, "_display", lambda _: None)
    summary = pd.DataFrame(
        {
            "thresh": [0.0, 0.5, 1.0, 5.0],
            "policy": ["dp"] * 4,
            "mean_carb_saving": [10.0, 20.0, 30.0, 40.0],
        }
    )
    analysis = {
        "scenario_summary": pd.DataFrame(),
        "overall_summary": summary,
        "run_id": "T40",
    }

    figure = analysis_helpers.plot_policy_saving_by_threshold(analysis)

    assert figure.layout.xaxis.tickmode == "array"
    assert list(figure.layout.xaxis.tickvals) == [
        index / 2 for index in range(11)
    ]
    assert list(figure.layout.xaxis.ticktext) == [
        f"{index / 2:.1f}" for index in range(11)
    ]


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
