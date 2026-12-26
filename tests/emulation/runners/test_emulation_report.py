"""Tests for the concise emulation completion report."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from emulation_report import print_emulation_report, total_run_started_at


def test_total_run_start_uses_launcher_timestamp(monkeypatch):
    monkeypatch.setenv("CARBONSHIFT_EMULATION_START_EPOCH", "123.5")

    assert total_run_started_at() == 123.5


def test_total_run_start_falls_back_to_runner_entry(monkeypatch):
    monkeypatch.delenv("CARBONSHIFT_EMULATION_START_EPOCH", raising=False)
    monkeypatch.setattr("emulation_report.time.time", lambda: 456.0)

    assert total_run_started_at() == 456.0


def test_print_emulation_report_shows_only_run_summary_and_export_paths(capsys):
    clients = [
        {
            "summary": {
                "overall": {
                    "completed": 5,
                    "actual_carbon_cost": 3.0,
                    "actual_baseline_carbon_cost": 5.0,
                },
                "scheduler": {"solver_strategy": "2f"},
            }
        },
        {
            "summary": {
                "overall": {
                    "completed": 4,
                    "actual_carbon_cost": 3.0,
                    "actual_baseline_carbon_cost": 5.0,
                },
                "scheduler": {"solver_strategy": "2f"},
            }
        },
    ]
    exported = {
        "summary_relative_path": "20261226/E20_run_summary.json",
        "snapshot_relative_path": "20261226/E20_run_snapshot.json",
    }

    print_emulation_report("E20", 10, clients, exported)

    assert capsys.readouterr().out.splitlines() == [
        "Run ID: E20",
        "Requests completed: 9/10",
        "Solver: 2f",
        "Saving: 40.00%",
        "Exported summary: 20261226/E20_run_summary.json",
        "Exported snapshot: 20261226/E20_run_snapshot.json",
    ]
