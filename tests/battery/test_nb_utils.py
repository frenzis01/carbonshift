"""Tests for battery notebook result discovery."""
from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

BATTERY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BATTERY_DIR))

from nb_utils import discover_assignment_runs  # noqa: E402


def _write_assignment(
    directory: Path,
    *,
    schema_name: str = "carbonshift.nshift",
    compressed: bool = False,
) -> None:
    directory.mkdir(parents=True)
    if compressed:
        with gzip.open(directory / "per_request.csv.gz", "wt", encoding="utf-8") as f:
            f.write("request_id\n1\n")
    else:
        (directory / "per_request.csv").write_text(
            "request_id\n1\n",
            encoding="utf-8",
        )
    (directory / "output_schema.json").write_text(
        json.dumps({"schema_name": schema_name, "schema_version": 2}),
        encoding="utf-8",
    )


def test_discover_assignment_runs_includes_online_per_request_results(tmp_path: Path):
    results_root = tmp_path / "results"
    scenario_dir = results_root / "T30_perrequest" / "scen_100_20_sine"

    _write_assignment(scenario_dir / "rust_dp" / "N1")
    _write_assignment(scenario_dir / "rust_online" / "online_bandit" / "N1")
    _write_assignment(scenario_dir / "rust_online" / "online_bandit" / "N8")
    _write_assignment(scenario_dir / "rust_offline" / "strategy_random_flav")
    _write_assignment(
        scenario_dir / "rust_baseline" / "baseline_greedy",
        schema_name="carbonshift.baseline",
    )

    runs = discover_assignment_runs(results_root)

    assert len(runs) == 3
    by_type = {run.run_type: run for run in runs}

    assert by_type["batch"].assignment_dir == scenario_dir / "rust_dp"
    assert by_type["batch"].batch_sizes == (1,)
    assert by_type["online"].assignment_dir == (
        scenario_dir / "rust_online" / "online_bandit"
    )
    assert by_type["online"].mode_label == "online_bandit"
    assert by_type["online"].batch_sizes == (1, 8)
    assert by_type["online"].scenario_dir == scenario_dir
    assert by_type["online"].run_folder_id == "T30_perrequest"
    assert by_type["offline"].assignment_dir == (
        scenario_dir / "rust_offline" / "strategy_random_flav"
    )


def test_discover_assignment_runs_labels_online_2f_without_online_prefix(tmp_path: Path):
    scenario_dir = tmp_path / "results" / "T42_online_2f" / "scenario_a"
    _write_assignment(
        scenario_dir / "rust_online" / "online_2f" / "N8"
    )

    runs = discover_assignment_runs(tmp_path / "results")

    assert len(runs) == 1
    assert runs[0].run_type == "online"
    assert runs[0].mode_label == "2f"


def test_discover_assignment_runs_supports_gzipped_per_request_results(tmp_path: Path):
    assignment_dir = (
        tmp_path
        / "results"
        / "T42_compressed"
        / "scenario_a"
        / "rust_online"
        / "online_2f"
        / "N8"
    )
    _write_assignment(assignment_dir, compressed=True)

    runs = discover_assignment_runs(tmp_path / "results")

    assert len(runs) == 1
    assert runs[0].assignment_dir == assignment_dir.parent
    assert runs[0].batch_sizes == (8,)


def test_discover_assignment_runs_skips_bad_manifest_and_warns(tmp_path: Path, caplog):
    scenario_dir = tmp_path / "results" / "T42_mixed" / "scenario_a"
    valid_dir = scenario_dir / "rust_online" / "online_2f" / "N8"
    invalid_dir = scenario_dir / "rust_online" / "online_2f" / "N5000"
    _write_assignment(valid_dir)
    _write_assignment(invalid_dir)
    (invalid_dir / "output_schema.json").write_text("", encoding="utf-8")

    runs = discover_assignment_runs(tmp_path / "results")

    assert len(runs) == 1
    assert runs[0].assignment_dir == valid_dir.parent
    assert runs[0].batch_sizes == (8,)
    assert "Skipping incomplete assignment output" in caplog.text
    assert str(invalid_dir) in caplog.text
