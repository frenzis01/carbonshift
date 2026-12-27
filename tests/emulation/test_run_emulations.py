"""Tests for the emulation experiment catalogue and command construction."""
from __future__ import annotations

import json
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
    assert command[command.index("--carbon-request-alignment") + 1] == "in-phase"
    assert command[command.index("--capacity-tier-factors") + 1:
                   command.index("--capacity-tier-factors") + 3] == ["1.0", "1.75"]


def test_rep_is_added_to_each_experiment_seed_and_recorded_in_command():
    assert run_emulations._seed_for("30", rep=5) == 47
    command = run_emulations._command_for("30", rep=5)
    assert command[command.index("--seed") + 1] == "47"


def test_existing_seed_lookup_matches_experiment_and_seed_only(tmp_path):
    (tmp_path / "20261226").mkdir()
    (tmp_path / "20261226" / "E10_seed27_run_summary.json").write_text(
        json.dumps({"run_id": "E10", "seed": 27}),
        encoding="utf-8",
    )
    (tmp_path / "20261226" / "E11_seed27_run_summary.json").write_text(
        json.dumps({"run_id": "E11", "seed": 27}),
        encoding="utf-8",
    )

    matches = run_emulations._existing_seed_runs(
        tmp_path,
        {"E10": 27, "E11": 28, "E12": 27},
    )

    assert list(matches) == ["E10"]
    assert matches["E10"][0].name == "E10_seed27_run_summary.json"


def test_existing_seed_lookup_recovers_seed_from_seed_tagged_filename(tmp_path):
    (tmp_path / "E10_seed27_run_summary.json").write_text(
        json.dumps({"run_id": "E10"}),
        encoding="utf-8",
    )

    matches = run_emulations._existing_seed_runs(tmp_path, {"E10": 27})

    assert "E10" in matches


def test_existing_legacy_summary_uses_catalogue_base_seed(tmp_path):
    (tmp_path / "E10_legacy_summary.json").write_text(
        json.dumps({"run_id": "E10"}),
        encoding="utf-8",
    )

    assert "10" in run_emulations._existing_seed_runs(tmp_path, {"10": 27})
    assert "10" not in run_emulations._existing_seed_runs(tmp_path, {"10": 28})


def test_duplicate_seed_stops_before_subprocess_unless_skip_or_force(
    tmp_path,
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
    (tmp_path / "E10_seed27_summary.json").write_text(
        json.dumps({"run_id": "E10", "seed": 27}),
        encoding="utf-8",
    )
    executed = []
    monkeypatch.setattr(
        run_emulations.subprocess,
        "run",
        lambda command, **kwargs: executed.append(command)
        or type("Result", (), {"returncode": 0})(),
    )

    try:
        run_emulations.main(["10"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("duplicate seed should require --skip or --force")
    assert not executed
    assert "Use --skip" in capsys.readouterr().err

    assert run_emulations.main(["10", "11", "--skip"]) == 0
    assert len(executed) == 1
    assert executed[0][executed[0].index("--run-id") + 1] == "E11"

    executed.clear()
    assert run_emulations.main(["10", "--force"]) == 0
    assert len(executed) == 1
    assert executed[0][executed[0].index("--seed") + 1] == "27"


def test_dry_run_requires_skip_or_force_for_matching_summaries(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
    (tmp_path / "E10_seed27_summary.json").write_text(
        json.dumps({"run_id": "E10", "seed": 27}),
        encoding="utf-8",
    )

    try:
        run_emulations.main(["10", "--dry-run"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("dry-run duplicate should require --skip or --force")
    assert "E10 seed=27" in capsys.readouterr().err

    assert run_emulations.main(["10", "--dry-run", "--skip"]) == 0
    assert "Skipping 10 seed=27" in capsys.readouterr().out

    assert run_emulations.main(["10", "--dry-run", "--force"]) == 0
    forced_output = capsys.readouterr().out
    assert "Force preview: E10 seed=27" in forced_output
    assert "--seed 27" in forced_output


def test_wave_and_capacity_settings_are_overridable_from_catalogue_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
    assert run_emulations.main([
        "30",
        "--carbon-request-alignment", "phase-opposition",
        "--pattern", "flat",
        "--carbon-pattern", "sinusoidal",
        "--capacity-tier-factors", "1.0", "2.0",
        "--dry-run",
    ]) == 0

    output = capsys.readouterr().out
    assert "input_pattern=flat" in output
    assert "carbon_pattern=sinusoidal" in output
    assert "carbon_alignment=phase-opposition" in output
    assert "capacity_tier_factors=(1.0, 2.0)" in output
    assert "--carbon-request-alignment phase-opposition" in output
    assert "--capacity-tier-factors 1.0 2.0" in output


def test_tests_60_and_70_have_wave_settings_matching_their_descriptions():
    in_phase = run_emulations._command_for("60")
    flat_carbon = run_emulations._command_for("70")

    assert in_phase[in_phase.index("--carbon-pattern") + 1] == "sinusoidal"
    assert in_phase[in_phase.index("--carbon-request-alignment") + 1] == "phase-opposition"
    assert in_phase[in_phase.index("--pattern") + 1] == "sinusoidal"
    assert flat_carbon[flat_carbon.index("--pattern") + 1] == "sinusoidal"
    assert flat_carbon[flat_carbon.index("--carbon-pattern") + 1] == "flat"


def test_estimate_learning_is_disabled_for_learning_disabled_variants():
    assert "--learn-estimates" in run_emulations._command_for("00")
    assert "--learn-estimates" not in run_emulations._command_for("14")
    assert "--learn-estimates" not in run_emulations._command_for("04")
    assert "--learn-estimates" not in run_emulations._command_for("24")
    assert "--learn-estimates" not in run_emulations._command_for("34")
    assert "--learn-estimates" not in run_emulations._command_for(
        "00", learn_estimates=False
    )


def test_dry_run_reports_test_14_with_learning_disabled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
    assert run_emulations.main(["14", "--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "learn_estimates=off" in output
    assert "--learn-estimates" not in output


def test_dry_run_can_select_only_requested_experiments(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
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


def test_threshold_position_can_be_overridden_for_catalogue_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
    assert run_emulations.main(["10", "--threshold-position", "0.75", "--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "threshold_position=0.75" in output
    assert "--threshold-position 0.75" in output


def test_experiment_specific_threshold_position_overrides_common_default(monkeypatch):
    monkeypatch.setitem(run_emulations.EXPERIMENTS["10"], "threshold_position", 0.2)

    command = run_emulations._command_for("10")

    assert command[command.index("--threshold-position") + 1] == "0.2"
    assert run_emulations._threshold_position_for("10", 0.6) == 0.6


def test_no_ids_dry_runs_the_entire_catalogue(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run_emulations, "SNAPSHOTS_DIR", tmp_path)
    assert run_emulations.main(["--dry-run"]) == 0

    output = capsys.readouterr().out
    assert f"[1/{len(run_emulations.EXPERIMENTS)}] 00:" in output
    last_id = next(reversed(run_emulations.EXPERIMENTS))
    assert f"[{len(run_emulations.EXPERIMENTS)}/{len(run_emulations.EXPERIMENTS)}] {last_id}:" in output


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
