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
        "10",
        "11",
        "20",
        "21",
        "30",
        "31",
        "32",
        "33",
    )
    assert run_emulations.COMMON_PARAMETERS == {
        "slots": 72,
        "per_slot": 20,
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
    assert command[-2:] == ["--snapshot-label", "E30"]
    assert command[command.index("--task") + 1] == "text_generation"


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
    assert "E33" in output


def test_no_ids_dry_runs_the_entire_catalogue(capsys):
    assert run_emulations.main(["--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "[1/10] 00:" in output
    assert "[10/10] 33:" in output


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

    assert [call[0][-1] for call in calls] == ["E01", "E10"]
    assert all(call[1] == run_emulations.CARBONSHIFT_ROOT for call in calls)
    assert all(call[2] is False for call in calls)
    assert run_emulations.SNAPSHOTS_DIR.is_dir()
    assert "Failed experiments: 01" in capsys.readouterr().err
