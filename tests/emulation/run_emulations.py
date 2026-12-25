#!/usr/bin/env python3
"""Run the configured end-to-end Docker emulation experiments sequentially."""
from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


CARBONSHIFT_ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path("services/client/scripts/run_emulation_test.sh")
SNAPSHOTS_DIR = CARBONSHIFT_ROOT / "tests" / "emulation" / "snapshots"

# Keep the matrix here as the single source of truth for experiment IDs,
# workload tasks, and the common run geometry. A tuple of tasks means one plan
# per client; the multi-client runner pairs tasks with client services in order.
COMMON_PARAMETERS: dict[str, Any] = {
    "slots": 72,
    "per_slot": 20,
    "seed": 27,
    "slot_minutes": 60,
    "source": "dataset",
    "timeout": 3600,
}

EXPERIMENTS: dict[str, dict[str, Any]] = {
    "00": {
        "name": "TEXT / single client / 2F",
        "tasks": ("text_generation",),
        "solver_strategy": "2f",
    },
    "01": {
        "name": "TEXT / single client / 2F with replanning",
        "tasks": ("text_generation",),
        "solver_strategy": "2f_replan",
    },
    "10": {
        "name": "NER / single client / 2F",
        "tasks": ("ner",),
        "solver_strategy": "2f",
    },
    "11": {
        "name": "NER / single client / 2F with replanning",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
    },
    "20": {
        "name": "QA / single client / 2F",
        "tasks": ("question_answering",),
        "solver_strategy": "2f",
    },
    "21": {
        "name": "QA / single client / 2F with replanning",
        "tasks": ("question_answering",),
        "solver_strategy": "2f_replan",
    },
    "30": {
        "name": "TEXT, QA, NER / three clients / 2F with replanning",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "2f_replan",
    },
    "31": {
        "name": "TEXT, QA, NER / three clients / 2F",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "2f",
    },
    "32": {
        "name": "TEXT, QA, NER / three clients / CarbonShift-DP",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "dp",
    },
    "33": {
        "name": "TEXT, QA, NER / three clients / Bandit",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "bandit",
    },
}


def _command_for(experiment_id: str) -> list[str]:
    """Build one argument-safe command for the existing Compose/client runner."""
    experiment = EXPERIMENTS[experiment_id]
    command = [
        "bash",
        str(RUNNER),
        "--solver-strategy",
        experiment["solver_strategy"],
    ]
    for task in experiment["tasks"]:
        command.extend(("--task", task))
    for option, value in COMMON_PARAMETERS.items():
        command.extend((f"--{option.replace('_', '-')}", str(value)))
    command.extend(("--snapshot-label", f"E{experiment_id}"))
    return command


def _describe(experiment_id: str) -> str:
    experiment = EXPERIMENTS[experiment_id]
    tasks = ", ".join(experiment["tasks"])
    return (
        f"{experiment_id}: {experiment['name']} "
        f"[tasks={tasks}; solver={experiment['solver_strategy']}; "
        f"slots={COMMON_PARAMETERS['slots']}; "
        f"requests/client/slot={COMMON_PARAMETERS['per_slot']}]"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the configured full-stack emulation experiments in order. "
            "With no IDs, all experiments run sequentially."
        )
    )
    parser.add_argument(
        "experiments",
        nargs="*",
        choices=tuple(EXPERIMENTS),
        metavar="EXPERIMENT",
        help="Experiment IDs to run (default: all, in catalogue order).",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List experiment IDs and parameters without running anything.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the exact commands that would run without starting Docker.",
    )
    args = parser.parse_args(argv)

    if args.list:
        for experiment_id in EXPERIMENTS:
            print(_describe(experiment_id))
        return 0

    selected = args.experiments or list(EXPERIMENTS)
    failures: list[tuple[str, int]] = []
    for index, experiment_id in enumerate(selected, start=1):
        command = _command_for(experiment_id)
        print(f"[{index}/{len(selected)}] {_describe(experiment_id)}", flush=True)
        if args.dry_run:
            print(f"  cd {shlex.quote(str(CARBONSHIFT_ROOT))} && {shlex.join(command)}")
            continue

        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(command, cwd=CARBONSHIFT_ROOT, check=False)
        if result.returncode:
            print(
                f"Experiment {experiment_id} failed with exit code {result.returncode}.",
                file=sys.stderr,
            )
            failures.append((experiment_id, result.returncode))

    if failures:
        failed_ids = ", ".join(experiment_id for experiment_id, _ in failures)
        print(f"Failed experiments: {failed_ids}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
