"""Repeated-run aggregation tests for the thesis emulation notebook."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest
import matplotlib.pyplot as plt
from matplotlib.colors import to_hex

sys.path.insert(0, str(Path(__file__).resolve().parent))

from emulation_analysis_helpers import (
    average_repeated_runs,
    comparison_dataframe,
    load_averaged_emulation_data,
    plot_emulation_comparison,
    summary_run_id,
)


def _summary(
    run_id: str | None,
    *,
    count: int,
    cost: float,
    baseline: float,
    elapsed_seconds: float = 10.0,
    learn: bool = False,
):
    overall = {
        "count": count,
        "completed": count,
        "failed": 0,
        "timed_out": 0,
        "late_count": 0,
        "carbon_cost": cost,
        "baseline_carbon_cost": baseline,
        "actual_carbon_cost": cost * 1.1,
        "actual_baseline_carbon_cost": baseline * 1.1,
        "ack_latency_seconds": {"avg": 0.2},
        "end_to_end_seconds": {"avg": 4.0},
        "execution_time_sec": {"avg": 0.5},
        "baseline_execution_time_sec": {"avg": 0.8},
        "actual_error_pct_avg": 3.0,
        "confidence": {"avg": 0.9},
        "quality_score": {"avg": 0.8},
    }
    return {
        "format_version": 1,
        "run_id": run_id,
        "solver_strategy": "2f_replan",
        "configured_batch_size": 4,
        "threshold_position": 0.4,
        "total_elapsed_seconds": elapsed_seconds,
        "final_global_error_avg": 3.0,
        "final_error_count": count,
        "fallback_assigned_count": 2,
        "estimate_learning": learn,
        "final_profile_errors": {
            "ner-calibrated-v2": {
                "task_kind": "ner",
                "error_avg": 3.5,
                "max_error_threshold": 4.0,
            }
        },
        "final_flavour_counts": {
            "Accurate": count // 2,
            "Fast": count - count // 2,
        },
        "captured_at_utc": "2026-12-25T10:00:00Z",
        "clients": [
            {
                "label": "_1",
                "task": "ner",
                "summary": {
                    "generated_at": "2026-12-25T10:00:00+00:00",
                    "total_requests": count,
                    "overall": overall,
                    "scheduler": {
                        "solver_strategy": "2f_replan",
                        "configured_batch_size": 4,
                        "cumulative_executor_time_sec": count * 0.25,
                        "profiles": {
                            "ner-calibrated-v2": {
                                "task_kind": "ner",
                                "flavours": [
                                    {"name": "Balanced", "duration_sec": 0.007, "error": 41.0},
                                ],
                            }
                        },
                        "solver_timing": {
                            "solver_runs": 4,
                            "cumulative_solver_time_ms": 40.0,
                            "avg_solver_ms_per_batch": 10.0,
                            "avg_solver_ms_per_solver_input_request": 2.0,
                            "average_batch_size": 5.0,
                            "min_batch_size": 1,
                            "max_batch_size": 8,
                        },
                    },
                    "by_task_flavour": {
                        "ner/Balanced": {
                            "count": count // 2,
                            "completed": count // 2,
                            "actual_error_count": count // 2,
                            "forecasted_execution_time_sec": 0.007,
                            "forecasted_error_pct": 41.0,
                            "execution_time_sec": {"avg": 0.02 if count == 10 else 0.04},
                            "actual_error_pct_avg": 42.0,
                        }
                    },
                },
            },
        ],
    }


def test_run_id_reads_summary_field_then_legacy_experiment_filename():
    assert summary_run_id({"run_id": " E30 "}, Path("anything_summary.json")) == "E30"
    assert summary_run_id({}, Path("E11_0115_33_abcdef_summary.json")) == "E11"
    assert summary_run_id({}, Path("snapshot_0115_33_abcdef_summary.json")) is None


def test_averages_repeated_runs_and_hides_single_run_groups(tmp_path):
    (tmp_path / "first_summary.json").write_text(
        json.dumps(_summary("E10", count=10, cost=40.0, baseline=100.0, elapsed_seconds=10.0)),
        encoding="utf-8",
    )
    (tmp_path / "second_summary.json").write_text(
        json.dumps(_summary("E10", count=20, cost=20.0, baseline=50.0, elapsed_seconds=20.0)),
        encoding="utf-8",
    )
    (tmp_path / "one-off_summary.json").write_text(
        json.dumps(_summary("E99", count=5, cost=10.0, baseline=20.0)),
        encoding="utf-8",
    )
    (tmp_path / "untagged_summary.json").write_text(
        json.dumps(_summary(None, count=3, cost=6.0, baseline=10.0)),
        encoding="utf-8",
    )

    data = load_averaged_emulation_data(tmp_path, minimum_repetitions=2)

    assert data["summary_file_count"] == 4
    assert data["unassigned_summary_count"] == 1
    assert len(data["run_observations"]) == 3
    assert data["averaged_runs"]["run_id"].tolist() == ["E10"]
    row = data["averaged_runs"].iloc[0]
    assert row["run_count"] == 2
    assert not row["learn"]
    assert row["total_requests_mean"] == 15
    assert pd.api.types.is_integer_dtype(data["averaged_runs"]["total_requests_mean"])
    assert row["carbon_saving_pct_mean"] == pytest.approx(60.0)
    assert row["solver_strategy"] == "2f_replan"
    assert row["configured_batch_size"] == 4
    assert row["threshold_position"] == 0.4
    assert row["total_elapsed_seconds_mean"] == pytest.approx(15.0)
    assert row["cumulative_executor_time_sec_mean"] == pytest.approx(3.75)
    assert row["final_global_error_avg_mean"] == pytest.approx(3.0)
    assert row["fallback_assigned_count_mean"] == pytest.approx(2.0)
    assert row["flavour_count_accurate_mean"] == 8
    assert row["flavour_count_fast_mean"] == 8
    assert pd.api.types.is_integer_dtype(data["averaged_runs"]["flavour_count_accurate_mean"])
    assert row["cumulative_solver_time_ms_mean"] == pytest.approx(40.0)
    assert row["average_batch_size_mean"] == 5
    assert pd.api.types.is_integer_dtype(data["averaged_runs"]["average_batch_size_mean"])
    assert data["averaged_tasks"]["task"].tolist() == ["ner"]
    profile_row = data["averaged_profiles"].iloc[0]
    assert profile_row["profile_id"] == "ner-calibrated-v2"
    assert profile_row["final_profile_error_avg_mean"] == pytest.approx(3.5)
    assert profile_row["max_error_threshold_mean"] == pytest.approx(4.0)
    flavour_row = data["averaged_flavours"].iloc[0]
    assert flavour_row["flavour"] == "Balanced"
    assert flavour_row["profile_id"] == "ner-calibrated-v2"
    assert flavour_row["flavour_assignment_count_mean"] == 8
    assert flavour_row["estimated_duration_sec_mean"] == pytest.approx(0.007)
    assert flavour_row["measured_duration_sec_mean"] == pytest.approx(0.03)
    assert flavour_row["estimated_error_pct_mean"] == pytest.approx(41.0)
    assert flavour_row["measured_error_pct_mean"] == pytest.approx(42.0)


def test_learning_mode_is_a_separate_column_and_aggregation_group(tmp_path):
    for repetition, learn in enumerate((False, False, True, True)):
        (tmp_path / f"run-{repetition}_summary.json").write_text(
            json.dumps(_summary(
                "E10",
                count=10,
                cost=40.0 if not learn else 20.0,
                baseline=100.0,
                learn=learn,
            )),
            encoding="utf-8",
        )

    data = load_averaged_emulation_data(tmp_path, minimum_repetitions=2)

    runs = data["averaged_runs"]
    assert runs["run_id"].tolist() == ["E10", "E10"]
    assert runs["learn"].tolist() == [False, True]
    assert runs["run_count"].tolist() == [2, 2]
    assert runs["carbon_saving_pct_mean"].tolist() == pytest.approx([60.0, 80.0])
    assert data["averaged_tasks"]["learn"].tolist() == [False, True]
    assert data["averaged_flavours"]["learn"].tolist() == [False, True]
    assert data["averaged_profiles"]["learn"].tolist() == [False, True]


def test_summaries_without_run_ids_are_not_shown_as_single_run_averages(tmp_path):
    (tmp_path / "snapshot_summary.json").write_text(
        json.dumps(_summary(None, count=31, cost=0.1, baseline=0.2)),
        encoding="utf-8",
    )

    data = load_averaged_emulation_data(tmp_path)

    assert data["summary_file_count"] == 1
    assert data["unassigned_summary_count"] == 1
    assert data["run_observations"].empty
    assert data["averaged_runs"].empty
    assert data["averaged_tasks"].empty
    assert data["averaged_flavours"].empty
    assert data["all_flavour_averages"].empty


def test_configured_batch_size_is_not_averaged_when_repetitions_disagree():
    averaged = average_repeated_runs(pd.DataFrame([
        {
            "run_id": "E10",
            "solver_strategy": "2f",
            "configured_batch_size": 4,
            "carbon_saving_pct": 40.0,
        },
        {
            "run_id": "E10",
            "solver_strategy": "2f",
            "configured_batch_size": 8,
            "carbon_saving_pct": 50.0,
        },
    ]))

    assert averaged.loc[0, "configured_batch_size"] == "mixed"
    assert "configured_batch_size_mean" not in averaged


def test_dynamic_flavour_counts_are_averaged_across_repeated_runs():
    averaged = average_repeated_runs(pd.DataFrame([
        {"run_id": "E10", "flavour_count_accurate": 4.0},
        {"run_id": "E10", "flavour_count_accurate": 5.0},
    ]))

    assert averaged.loc[0, "flavour_count_accurate_mean"] == 5
    assert pd.api.types.is_integer_dtype(averaged["flavour_count_accurate_mean"])
    assert averaged.loc[0, "flavour_count_accurate_std"] == pytest.approx(2**0.5 / 2)


def test_combined_comparison_plot_shares_seconds_scale_and_formats_dp_solver_seconds():
    metrics = {
        "actual_carbon_saving_pct": 30.0,
        "carbon_saving_pct": 25.0,
        "final_global_error_avg": 12.0,
    }
    rows = []
    run_specs = (
        ("E00", True, "dp", 2000.0, 4.0, 8.0),
        ("E30", False, "2f_replan", 100.0, 10.0, 20.0),
    )
    for run_id, learn, solver, solver_ms, executor_sec, elapsed_sec in run_specs:
        row = {
            "run_id": run_id,
            "learn": learn,
            "solver_strategy": solver,
            "tasks": "text_generation, question_answering, ner",
            "threshold_position": 0.4,
            "cumulative_solver_time_ms_mean": solver_ms,
            "cumulative_executor_time_sec_mean": executor_sec,
            "total_elapsed_seconds_mean": elapsed_sec,
        }
        row.update({f"{metric}_mean": value for metric, value in metrics.items()})
        row.update({
            f"{metric}_std": 1.0
            for metric in (
                *metrics,
                "cumulative_solver_time_ms",
                "cumulative_executor_time_sec",
                "total_elapsed_seconds",
            )
        })
        rows.append(row)

    figure = plot_emulation_comparison(
        pd.DataFrame(rows),
        title="Emulation comparison",
        group_spacing=1.5,
    )
    try:
        assert len(figure.axes) == 1
        axis = figure.axes[0]
        assert len(axis.patches) == 12
        assert max(patch.get_width() for patch in axis.patches) < 0.15
        assert [
            patch.get_linewidth() for patch in axis.patches
        ] == [0.0, 0.0, 0.6, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        assert [(patch.get_hatch() or "") for patch in axis.patches] == [
            "", "", "/", "/", "", "", "", "", "", "", "", "",
        ]
        assert axis.patches[2].get_hatch_linewidth() == 2.0
        assert axis.patches[3].get_hatch_linewidth() == 2.0
        errorbars = [container for container in axis.containers if hasattr(container, "lines")]
        assert len(errorbars) == 6
        assert all(not container.lines[1] for container in errorbars)
        assert [
            to_hex(container.lines[2][0].get_colors()[0])
            for container in errorbars
        ] == [
            color
            for color in (
                "#2e7d32",
                "#a5d6a7",
                "#1976d2",
                "#8b008b",
                "#4527a0",
                "#c62828",
            )
        ]
        centers = [patch.get_x() + patch.get_width() / 2 for patch in axis.patches]
        first_test = sorted(center for center in centers if center < 0.5)
        second_test = sorted(center for center in centers if center >= 0.5)
        assert len(first_test) == len(second_test) == 6
        assert max(first_test) < min(second_test)
        assert (sum(second_test) / len(second_test)) - (sum(first_test) / len(first_test)) == pytest.approx(1.5)
        assert figure.axes[0].patches[4].get_height() == pytest.approx(10.0)
        assert figure.axes[0].patches[6].get_height() == pytest.approx(20.0)
        assert figure.axes[0].patches[8].get_height() == pytest.approx(40.0)
        assert figure.axes[0].patches[5].get_height() == pytest.approx(100.0)
        labels = [label.get_text() for label in axis.get_xticklabels()]
        assert labels[0] == "E00\nDP\nTEXT, QA, NER\nq=0.4"
        assert "|" not in labels[0]
        assert "learn OFF" not in labels[0]
        assert "learn OFF" in labels[1]
        assert all(label.get_rotation() == 0 for label in axis.get_xticklabels())
        annotations = {text.get_text() for text in axis.texts}
        assert "30.0%" in annotations
        assert "2.00 s" in annotations
        assert "100.0 ms" in annotations
        assert "4.0 s" in annotations
        assert "8.0 s" in annotations
        value_label = next(text for text in axis.texts if text.get_text() == "2.00 s")
        assert value_label.get_fontsize() == 9
        assert value_label.get_position()[1] == 8
        assert figure.dpi >= 180
        assert "Emulation comparison" in figure._suptitle.get_text()
        assert "CarbonShift" not in figure._suptitle.get_text()
        legend = axis.get_legend()
        assert [text.get_text() for text in legend.get_texts()] == [
            "Actual carbon saving (%)",
            "Forecast carbon saving (%)",
            "Cumulative solver time (DP in s; others in ms)",
            "Cumulative executor time (s)",
            "Total elapsed time (s)",
            "Final error (%)",
        ]
        assert [to_hex(patch.get_facecolor()) for patch in axis.patches] == [
            color
            for color in (
                "#2e7d32",
                "#a5d6a7",
                "#1976d2",
                "#8b008b",
                "#4527a0",
                "#c62828",
            )
            for _ in range(2)
        ]
    finally:
        plt.close(figure)


def test_comparison_dataframe_matches_plot_labels_and_units():
    data = pd.DataFrame([
        {
            "run_id": "E32",
            "learn": True,
            "solver_strategy": "dp",
            "tasks": "text_generation, question_answering, ner",
            "threshold_position": 0.4,
            "configured_batch_size": 4,
            "final_global_error_avg_mean": 12.5,
            "carbon_saving_pct_mean": 22.0,
            "actual_carbon_saving_pct_mean": 19.0,
            "cumulative_solver_time_ms_mean": 2500.0,
            "cumulative_executor_time_sec_mean": 40.0,
            "total_elapsed_seconds_mean": 80.0,
        },
        {
            "run_id": "E31",
            "learn": False,
            "solver_strategy": "2f",
            "tasks": "ner",
            "threshold_position": 0.75,
            "configured_batch_size": 8,
            "final_global_error_avg_mean": 10.0,
            "carbon_saving_pct_mean": 30.0,
            "actual_carbon_saving_pct_mean": 28.0,
            "cumulative_solver_time_ms_mean": 125.0,
            "cumulative_executor_time_sec_mean": 20.0,
            "total_elapsed_seconds_mean": 30.0,
        },
    ])

    table = comparison_dataframe(data)

    assert table.loc[0, "X-axis label"] == "E32\nDP\nTEXT, QA, NER\nq=0.4"
    assert table.loc[1, "X-axis label"] == "E31\n2F\nNER\nq=0.75\nlearn OFF"
    assert table.loc[0, "Learning"] == "ON"
    assert table.loc[1, "Learning"] == "OFF"
    assert table.loc[0, "Solver time"] == "2.50 s"
    assert table.loc[1, "Solver time"] == "125.0 ms"
    assert table.loc[0, "Batch size"] == 4
    assert table.loc[0, "Forecast saving (%)"] == 22.0
    assert table.loc[0, "Actual saving (%)"] == 19.0
    assert table.loc[0, "Elapsed time (s)"] == 80.0
