"""Tests for the five-repetition catalogue wrapper."""
from __future__ import annotations

import subprocess
import json
import os
from pathlib import Path

EMULATION_DIR = Path(__file__).resolve().parent
SCRIPT = EMULATION_DIR / "run_emulations_five_reps.sh"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=EMULATION_DIR.parents[1],
        check=False,
        capture_output=True,
        text=True,
    )


def test_dry_run_and_duplicate_options_are_forwarded_for_all_repetitions():
    result = _run("00", "--dry-run", "--force", "--threshold-position", "0.75")

    assert result.returncode == 0, result.stderr
    assert result.stdout.count("[1/1] 00:") == 5
    assert result.stdout.count("  cd ") == 5
    assert result.stdout.count("--threshold-position 0.75") == 5
    assert all(f"--seed {27 + repetition}" in result.stdout for repetition in range(5))
    assert "Force preview:" in result.stdout


def test_skip_option_is_forwarded_to_all_five_catalogue_invocations(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    args_log = tmp_path / "args.jsonl"
    fake_python = fake_bin / "python"
    fake_python.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['ARGS_LOG'], 'a') as stream:\n"
        "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["ARGS_LOG"] = str(args_log)

    result = subprocess.run(
        ["bash", str(SCRIPT), "00", "--skip", "--dry-run"],
        cwd=EMULATION_DIR.parents[1],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in args_log.read_text().splitlines()]
    assert len(calls) == 5
    assert all("--skip" in call and "--dry-run" in call for call in calls)
    assert [call[call.index("--rep") + 1] for call in calls] == ["0", "1", "2", "3", "4"]


def test_wrapper_rejects_rep_override_and_conflicting_duplicate_options():
    rep = _run("--rep", "2", "--dry-run")
    assert rep.returncode == 2
    assert "selects repetitions 0 through 4" in rep.stderr

    conflict = _run("--skip", "--force")
    assert conflict.returncode == 2
    assert "not allowed with argument --skip" in conflict.stderr
