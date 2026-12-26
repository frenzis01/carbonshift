#!/usr/bin/env python3
"""Run the configured end-to-end Docker emulation experiments sequentially."""
from __future__ import annotations

import argparse
import math
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


CARBONSHIFT_ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path("tests/emulation/runners/run_emulation_test.sh")
SNAPSHOTS_DIR = CARBONSHIFT_ROOT / "tests" / "emulation" / "snapshots"

# Keep the matrix here as the single source of truth for experiment IDs,
# workload tasks, and the common run geometry. A tuple of tasks means one plan
# per client; the multi-client runner pairs tasks with client services in order.
COMMON_PARAMETERS: dict[str, Any] = {
    "slots": 72,
    "per_slot": 20,
    "batch_size": 8,
    "threshold_position": 0.4,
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
    "02": {
        "name": "TEXT / single client / CarbonShift-DP",
        "tasks": ("text_generation",),
        "solver_strategy": "dp",
        "batch_size": 4,
    },
    "03": {
        "name": "TEXT / single client / Bandit",
        "tasks": ("text_generation",),
        "solver_strategy": "bandit",
    },
    "04": {
        "name": "TEXT / single client / 2F with replanning / learning disabled",
        "tasks": ("text_generation",),
        "solver_strategy": "2f_replan",
        "learn_estimates": False,
    },
    "05": {
        "name": "TEXT / single client / 2F with replanning and threshold position 0.75",
        "tasks": ("text_generation",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75,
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
    "12": {
        "name": "NER / single client / CarbonShift-DP",
        "tasks": ("ner",),
        "solver_strategy": "dp",
        "batch_size": 4,
    },
    "13": {
        "name": "NER / single client / Bandit",
        "tasks": ("ner",),
        "solver_strategy": "bandit",
    },
    "14": {
        "name": "NER / single client / 2F with replanning / learning disabled",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "learn_estimates": False,
    },
    "15": {
        "name": "NER / single client / 2F with replanning and threshold position 0.75",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75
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
    "22": {
        "name": "QA / single client / CarbonShift-DP",
        "tasks": ("question_answering",),
        "solver_strategy": "dp",
        "batch_size": 4
    },
    "23": {
        "name": "QA / single client / Bandit",
        "tasks": ("question_answering",),
        "solver_strategy": "bandit",
    },
    "24": {
        "name": "QA / single client / 2F with replanning / learning disabled",
        "tasks": ("question_answering",),
        "solver_strategy": "2f_replan",
        "learn_estimates": False,
    },
    "25": {
        "name": "QA / single client / 2F with replanning and threshold position 0.75",
        "tasks": ("question_answering",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75,
    },
    "30": {
        "name": "TEXT, QA, NER / three clients / 2F with replanning",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "2f_replan",
        "seed": 42,
    },
    "31": {
        "name": "TEXT, QA, NER / three clients / 2F",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "2f",
        "seed": 42,
    },
    "32": {
        "name": "TEXT, QA, NER / three clients / CarbonShift-DP",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "dp",
        "batch_size": 4,
        "seed": 42,
    },
    "33": {
        "name": "TEXT, QA, NER / three clients / Bandit",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "bandit",
        "seed": 42,
    },
    "34": {
        "name": "TEXT, QA, NER / three clients / 2F with replanning / learning disabled",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "2f_replan",
        "learn_estimates": False,
        "seed": 42,
    },
    "35": {
        "name": "TEXT, QA, NER / three clients / 2F with replanning and threshold position 0.75",
        "tasks": ("text_generation", "question_answering", "ner"),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75,
        "seed": 42,
    },
}


def _threshold_position_for(
    experiment_id: str,
    override: float | None = None,
) -> float:
    experiment = EXPERIMENTS[experiment_id]
    position = (
        override
        if override is not None
        else experiment.get(
            "threshold_position",
            COMMON_PARAMETERS["threshold_position"],
        )
    )
    if (
        isinstance(position, bool)
        or not isinstance(position, (int, float))
        or not math.isfinite(position)
        or not 0.0 <= position <= 1.0
    ):
        raise ValueError(
            f"experiment {experiment_id} threshold_position must be between 0 and 1"
        )
    return float(position)

def _batch_size_for(
    experiment_id: str,
) -> int:
    experiment = EXPERIMENTS[experiment_id]
    # Check that batch size is a positive integer
    batch_size = experiment.get(
        "batch_size",
        COMMON_PARAMETERS["batch_size"],
    )
    if not isinstance(batch_size, int) or batch_size <= 0:
        raise ValueError(
            f"experiment {experiment_id} batch_size must be a positive integer"
        )
    return batch_size

def _seed_for(
    experiment_id: str,
) -> int:
    experiment = EXPERIMENTS[experiment_id]
    seed = experiment.get(
        "seed",
        COMMON_PARAMETERS["seed"],
    )
    if not isinstance(seed, int) or seed < 0:
        raise ValueError(
            f"experiment {experiment_id} seed must be a positive integer"
        )
    return seed

def _command_for(
    experiment_id: str,
    threshold_position_override: float | None = None,
    learn_estimates: bool = True,
) -> list[str]:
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
        if option == "threshold_position" or option == "batch_size" or option == "seed":
            continue
        command.extend((f"--{option.replace('_', '-')}", str(value)))
    command.extend((
        "--threshold-position",
        str(_threshold_position_for(experiment_id, threshold_position_override)),
    ))
    command.extend((
        "--batch-size",
        str(_batch_size_for(experiment_id)),
    ))
    command.extend((
        "--seed",
        str(_seed_for(experiment_id)),
    ))
    command.extend(("--run-id", f"E{experiment_id}"))
    command.extend(("--snapshot-label", f"E{experiment_id}"))
    if experiment.get("learn_estimates", learn_estimates):
        command.append("--learn-estimates")
    return command


def _describe(
    experiment_id: str,
    threshold_position_override: float | None = None,
    learn_estimates: bool = True,
) -> str:
    experiment = EXPERIMENTS[experiment_id]
    tasks = ", ".join(experiment["tasks"])
    learning = experiment.get("learn_estimates", learn_estimates)
    return (
        f"{experiment_id}: {experiment['name']} "
        f"[tasks={tasks}; solver={experiment['solver_strategy']}; "
        f"learn_estimates={'on' if learning else 'off'}; "
        f"configured_batch_size={_batch_size_for(experiment_id)}; "
        f"threshold_position={_threshold_position_for(experiment_id, threshold_position_override):g}; "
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
    parser.add_argument(
        "--threshold-position",
        type=float,
        default=None,
        help=(
            "Override the calibrated-profile error-threshold quantile for every "
            "selected experiment (0=min error, 1=max error)."
        ),
    )
    parser.add_argument(
        "--learn-estimates",
        action="store_true",
        dest="learn_estimates",
        default=True,
        help=(
            "Enable estimate learning (the default). Test 14 always disables it."
        ),
    )
    parser.add_argument(
        "--no-learn-estimates",
        action="store_false",
        dest="learn_estimates",
        help=(
            "Disable estimate learning for selected experiments; experiments "
            "04, 14, 24, and 34 are already disabled."
        ),
    )
    args = parser.parse_args(argv)

    if args.threshold_position is not None and (
        not math.isfinite(args.threshold_position)
        or not 0.0 <= args.threshold_position <= 1.0
    ):
        parser.error("--threshold-position must be between 0 and 1")

    if args.list:
        for experiment_id in EXPERIMENTS:
            print(_describe(
                experiment_id,
                args.threshold_position,
                args.learn_estimates,
            ))
        return 0

    selected = args.experiments or list(EXPERIMENTS)
    try:
        for experiment_id in selected:
            _threshold_position_for(experiment_id, args.threshold_position)
    except ValueError as exc:
        parser.error(str(exc))

    failures: list[tuple[str, int]] = []
    for index, experiment_id in enumerate(selected, start=1):
        command = _command_for(
            experiment_id, args.threshold_position, args.learn_estimates
        )
        print(
            f"[{index}/{len(selected)}] "
            f"{_describe(experiment_id, args.threshold_position, args.learn_estimates)}",
            flush=True,
        )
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
