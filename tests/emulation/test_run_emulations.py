"""Tests for the emulation experiment catalogue and command construction."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_emulations  # noqa: E402


def test_catalogue_encodes_the_emulation_matrix():
    assert tuple(run_emulations.EXPERIMENTS) == (
        "00",
        "01",
        "02",
        "03",
        "04",
        "05",
        "10",
        "11",
        "12",
        "13",
        "14",
        "15",
        "20",
        "21",
        "22",
        "23",
        "24",
        "25",
        "30",
        "31",
        "32",
        "33",
        "34",
        "35",
    )
    assert run_emulations.COMMON_PARAMETERS == {
        "slots": 72,
        "per_slot": 20,
        "batch_size": 8,
        "threshold_position": 0.4,
        "seed": 27,
        "slot_minutes": 60,
        "source": "dataset",
        "timeout": 3600,
    }


def test_command_uses_each_task_and_unique_snapshot_label():
    command = run_emulations._command_for("30")

    assert command[:4] == [
        "bash",
        "tests/emulation/runners/run_emulation_test.sh",
        "--solver-strategy",
        "2f_replan",
    ]
    assert command.count("--task") == 3
    assert command[command.index("--batch-size") + 1] == "8"
    assert command[command.index("--threshold-position") + 1] == "0.4"
    assert command[-5:] == [
        "--run-id",
        "E30",
        "--snapshot-label",
        "E30",
        "--learn-estimates",
    ]
    assert command[command.index("--task") + 1] == "text_generation"


def test_estimate_learning_is_disabled_for_learning_disabled_variants():
    assert "--learn-estimates" in run_emulations._command_for("00")
    assert "--learn-estimates" not in run_emulations._command_for("14")
    assert "--learn-estimates" not in run_emulations._command_for("04")
    assert "--learn-estimates" not in run_emulations._command_for("24")
    assert "--learn-estimates" not in run_emulations._command_for("34")
    assert "--learn-estimates" not in run_emulations._command_for(
        "00", learn_estimates=False
    )


def test_dry_run_reports_test_14_with_learning_disabled(capsys):
    assert run_emulations.main(["14", "--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "learn_estimates=off" in output
    assert "--learn-estimates" not in output


def test_dry_run_can_select_only_requested_experiments(capsys, monkeypatch):
    monkeypatch.setattr(
        run_emulations.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("dry-run must not execute commands")
        ),
    )

    assert run_emulations.main(["00", "33", "--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "[1/2] 00:" in output
    assert "[2/2] 33:" in output
    assert "--solver-strategy bandit" in output
    assert "--learn-estimates" in output
    assert "E33" in output


def test_threshold_position_can_be_overridden_for_catalogue_runs(capsys):
    assert run_emulations.main(["10", "--threshold-position", "0.75", "--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "threshold_position=0.75" in output
    assert "--threshold-position 0.75" in output


def test_experiment_specific_threshold_position_overrides_common_default(monkeypatch):
    monkeypatch.setitem(run_emulations.EXPERIMENTS["10"], "threshold_position", 0.2)

    command = run_emulations._command_for("10")

    assert command[command.index("--threshold-position") + 1] == "0.2"
    assert run_emulations._threshold_position_for("10", 0.6) == 0.6


def test_no_ids_dry_runs_the_entire_catalogue(capsys):
    assert run_emulations.main(["--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "[1/24] 00:" in output
    assert "[24/24] 35:" in output


def test_selected_experiments_run_in_order_and_failures_do_not_skip_later_rows(
    tmp_path, monkeypatch, capsys
):
    calls = []

    class Result:
        def __init__(self, returncode):
            self.returncode = returncode

    def fake_run(command, cwd, check):
        calls.append((command, cwd, check))
        return Result(1 if len(calls) == 1 else 0)

    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    monkeypatch.setattr(run_emulations.subprocess, "run", fake_run)

    assert run_emulations.main(["01", "10"]) == 1

    assert [call[0][-2] for call in calls] == ["E01", "E10"]
    assert all(call[0][-1] == "--learn-estimates" for call in calls)
    assert all(call[1] == run_emulations.CARBONSHIFT_ROOT for call in calls)
    assert all(call[2] is False for call in calls)
    assert run_emulations.SNAPSHOTS_DIR.is_dir()
    assert "Failed experiments: 01" in capsys.readouterr().err
