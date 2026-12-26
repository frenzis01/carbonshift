#!/usr/bin/env python3
"""Run the configured end-to-end Docker emulation experiments sequentially."""
from __future__ import annotations

import argparse
import json
import math
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any


CARBONSHIFT_ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path("tests/emulation/runners/run_emulation_test.sh")
SNAPSHOTS_DIR = CARBONSHIFT_ROOT / "tests" / "emulation" / "snapshots"
_EXPERIMENT_FILENAME_PATTERN = re.compile(r"^(E\d{2})(?:[_-]|$)")
_SEED_FILENAME_PATTERN = re.compile(r"(?:^|_)seed(\d+)(?:_|$)")
DEFAULT_RUNNER_OPTIONS: dict[str, Any] = {
    "pattern": "sinusoidal",
    "carbon_pattern": "sinusoidal",
    "carbon_request_alignment": "in-phase",
    "carbon_phase_shift_fraction": 0.25,
    "request_pattern_start": "low",
    "capacity_tier_factors": (1.0, 1.75),
}
PHASE_OPPOSITION_NER_OPTIONS = {
    "carbon_request_alignment": "phase-opposition",
    "seed": 73
}
IN_PHASE_NER_OPTIONS = {
    "carbon_request_alignment": "in-phase",
    "seed": 73
}
FLAT_CARBON_NER_OPTIONS = {
    "pattern": "sinusoidal",
    "carbon_pattern": "flat",
    "seed": 73
}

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
    # 5* tests measure the saving with different threshold positions for NER tasks 
    # with in-phase alignment
    "50": {
        "name": "NER / single client / 2F with replanning and threshold position 0.0",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.0,
        **IN_PHASE_NER_OPTIONS,
    },
    "51": {
        "name": "NER / single client / 2F with replanning and threshold position 0.25",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.25,
        **IN_PHASE_NER_OPTIONS,
    },
    "52": {
        "name": "NER / single client / 2F with replanning and threshold position 0.5",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.5,
        **IN_PHASE_NER_OPTIONS,
    },
    "53": {
        "name": "NER / single client / 2F with replanning and threshold position 0.75",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75,
        **IN_PHASE_NER_OPTIONS,
    },
    "54": {
        "name": "NER / single client / 2F with replanning and threshold position 1.0",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 1.0,
        **IN_PHASE_NER_OPTIONS,
    },
    # 6* tests measure the saving with different threshold positions for NER tasks
    # with phase opposition
    "60": {
        "name": "NER / single client / 2F with replanning and threshold position 0.0",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.0,
        **PHASE_OPPOSITION_NER_OPTIONS,
    },
    "61": {
        "name": "NER / single client / 2F with replanning and threshold position 0.25",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.25,
        **PHASE_OPPOSITION_NER_OPTIONS,
    },
    "62": {
        "name": "NER / single client / 2F with replanning and threshold position 0.5",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.5,
        **PHASE_OPPOSITION_NER_OPTIONS,
    },
    "63": {
        "name": "NER / single client / 2F with replanning and threshold position 0.75",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75,
        **PHASE_OPPOSITION_NER_OPTIONS,
    },
    "64": {
        "name": "NER / single client / 2F with replanning and threshold position 1.0",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 1.0,
        **PHASE_OPPOSITION_NER_OPTIONS,
    },
    # 7* sweeps error thresholds with sinusoidal demand and flat carbon.
    "70": {
        "name": "NER / single client / 2F with replanning and threshold position 0.0",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.0,
        **FLAT_CARBON_NER_OPTIONS,
    },
    "71": {
        "name": "NER / single client / 2F with replanning and threshold position 0.25",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.25,
        **FLAT_CARBON_NER_OPTIONS,
    },
    "72": {
        "name": "NER / single client / 2F with replanning and threshold position 0.5",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.5,
        **FLAT_CARBON_NER_OPTIONS,
    },
    "73": {
        "name": "NER / single client / 2F with replanning and threshold position 0.75",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 0.75,
        **FLAT_CARBON_NER_OPTIONS,
    },
    "74": {
        "name": "NER / single client / 2F with replanning and threshold position 1.0",
        "tasks": ("ner",),
        "solver_strategy": "2f_replan",
        "threshold_position": 1.0,
        **FLAT_CARBON_NER_OPTIONS,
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
    rep: int = 0,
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
    if rep < 0:
        raise ValueError("--rep must be a non-negative integer")
    return seed + rep


def _existing_seed_runs(
    snapshots_dir: Path,
    planned_seeds: dict[str, int],
) -> dict[str, list[Path]]:
    """Find prior summaries for the same experiment ID and effective seed."""
    matches: dict[str, list[Path]] = {experiment_id: [] for experiment_id in planned_seeds}
    if not snapshots_dir.is_dir():
        return {}

    for path in sorted(snapshots_dir.rglob("*_summary.json")):
        try:
            summary = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot inspect existing summary {path}: {exc}") from exc
        if not isinstance(summary, dict):
            raise ValueError(f"existing summary must contain a JSON object: {path}")

        run_id = summary.get("run_id")
        if not isinstance(run_id, str):
            filename_match = _EXPERIMENT_FILENAME_PATTERN.match(path.name)
            run_id = filename_match.group(1) if filename_match else None
        experiment_id = (
            run_id[1:]
            if isinstance(run_id, str)
            and run_id.startswith("E")
            and run_id[1:] in planned_seeds
            else run_id
        )
        if experiment_id not in planned_seeds:
            continue

        seed = summary.get("seed")
        if seed is None:
            filename_seed = _SEED_FILENAME_PATTERN.search(path.name)
            seed = (
                int(filename_seed.group(1))
                if filename_seed
                else _seed_for(experiment_id)
            )
        if (
            isinstance(seed, int)
            and not isinstance(seed, bool)
            and seed == planned_seeds[experiment_id]
        ):
            matches[experiment_id].append(path)
    return {experiment_id: paths for experiment_id, paths in matches.items() if paths}


def _runner_options_for(
    experiment_id: str,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve catalogue wave settings, then apply explicit CLI overrides."""
    options = {
        **DEFAULT_RUNNER_OPTIONS,
        **{
            key: value
            for key, value in EXPERIMENTS[experiment_id].items()
            if key in DEFAULT_RUNNER_OPTIONS
        },
    }
    if overrides:
        options.update(overrides)
    return options


def _command_for(
    experiment_id: str,
    threshold_position_override: float | None = None,
    learn_estimates: bool = True,
    runner_options: dict[str, Any] | None = None,
    rep: int = 0,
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
        str(_seed_for(experiment_id, rep)),
    ))
    options = _runner_options_for(experiment_id, runner_options)
    for option, value in options.items():
        if option == "capacity_tier_factors":
            command.extend(("--capacity-tier-factors", *(str(item) for item in value)))
        else:
            command.extend((f"--{option.replace('_', '-')}", str(value)))
    command.extend(("--run-id", f"E{experiment_id}"))
    command.extend(("--snapshot-label", f"E{experiment_id}"))
    if experiment.get("learn_estimates", learn_estimates):
        command.append("--learn-estimates")
    return command


def _describe(
    experiment_id: str,
    threshold_position_override: float | None = None,
    learn_estimates: bool = True,
    runner_options: dict[str, Any] | None = None,
    rep: int = 0,
) -> str:
    experiment = EXPERIMENTS[experiment_id]
    tasks = ", ".join(experiment["tasks"])
    learning = experiment.get("learn_estimates", learn_estimates)
    options = _runner_options_for(experiment_id, runner_options)
    return (
        f"{experiment_id}: {experiment['name']} "
        f"[tasks={tasks}; solver={experiment['solver_strategy']}; "
        f"learn_estimates={'on' if learning else 'off'}; "
        f"input_pattern={options.get('pattern', 'sinusoidal')}; "
        f"carbon_pattern={options['carbon_pattern']}; "
        f"carbon_alignment={options['carbon_request_alignment']}; "
        f"capacity_tier_factors={options['capacity_tier_factors']}; "
        f"seed={_seed_for(experiment_id, rep)}; "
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
        "--rep",
        type=int,
        default=0,
        metavar="X",
        help="Add X to every experiment's configured seed (default: 0).",
    )
    duplicate_runs = parser.add_mutually_exclusive_group()
    duplicate_runs.add_argument(
        "--skip",
        action="store_true",
        help="Skip experiments whose run ID and effective seed already have a summary.",
    )
    duplicate_runs.add_argument(
        "--force",
        action="store_true",
        help="Run even when matching run ID and seed summaries already exist.",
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
        "--pattern",
        choices=("sinusoidal", "flat", "random"),
        default=None,
        help="Request-load pattern (default: sinusoidal).",
    )
    parser.add_argument(
        "--carbon-pattern",
        choices=("sinusoidal", "flat"),
        default=None,
        help="Synthetic grid-intensity pattern (flat carbon can be combined with sinusoidal demand).",
    )
    parser.add_argument(
        "--carbon-request-alignment",
        choices=("in-phase", "phase-opposition", "phase-shifted"),
        default=None,
        help="Relative phase of the synthetic carbon and sinusoidal demand waves.",
    )
    parser.add_argument(
        "--carbon-phase-shift-fraction",
        type=float,
        default=None,
        help="Shift fraction for phase-shifted alignment (range 0..0.5).",
    )
    parser.add_argument(
        "--request-pattern-start",
        choices=("low", "high"),
        default=None,
        help="Sinusoidal request demand is low at night or high at night.",
    )
    parser.add_argument(
        "--capacity-tier-factors",
        type=float,
        nargs=2,
        metavar=("FIRST", "SECOND"),
        default=None,
        help="Capacity tier caps as request-load multiples (default: 1.0 1.75).",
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

    if args.rep < 0:
        parser.error("--rep must be a non-negative integer")
    if args.threshold_position is not None and (
        not math.isfinite(args.threshold_position)
        or not 0.0 <= args.threshold_position <= 1.0
    ):
        parser.error("--threshold-position must be between 0 and 1")

    if args.capacity_tier_factors is not None and (
        not all(math.isfinite(factor) and factor > 0 for factor in args.capacity_tier_factors)
        or args.capacity_tier_factors[1] <= args.capacity_tier_factors[0]
    ):
        parser.error("--capacity-tier-factors must be positive and strictly increasing")
    runner_options = {
        key: value
        for key, value in {
            "pattern": args.pattern,
            "carbon_pattern": args.carbon_pattern,
            "carbon_request_alignment": args.carbon_request_alignment,
            "carbon_phase_shift_fraction": args.carbon_phase_shift_fraction,
            "request_pattern_start": args.request_pattern_start,
            "capacity_tier_factors": (
                tuple(args.capacity_tier_factors)
                if args.capacity_tier_factors is not None
                else None
            ),
        }.items()
        if value is not None
    }
    for experiment_id in (args.experiments or EXPERIMENTS):
        options = _runner_options_for(experiment_id, runner_options)
        if (
            not math.isfinite(options["carbon_phase_shift_fraction"])
            or not 0.0 <= options["carbon_phase_shift_fraction"] <= 0.5
        ):
            parser.error(
                f"experiment {experiment_id} carbon phase shift must be between 0 and 0.5"
            )

    if args.list:
        for experiment_id in EXPERIMENTS:
            print(_describe(
                experiment_id,
                args.threshold_position,
                args.learn_estimates,
                runner_options,
                args.rep,
            ))
        return 0

    selected = args.experiments or list(EXPERIMENTS)
    try:
        planned_seeds = {
            experiment_id: _seed_for(experiment_id, args.rep)
            for experiment_id in selected
        }
        for experiment_id in selected:
            _threshold_position_for(experiment_id, args.threshold_position)
    except ValueError as exc:
        parser.error(str(exc))

    if not args.force:
        try:
            existing = _existing_seed_runs(SNAPSHOTS_DIR, planned_seeds)
        except ValueError as exc:
            parser.error(str(exc))
        if existing and not args.skip and not args.dry_run:
            collisions = "; ".join(
                f"E{experiment_id} seed={planned_seeds[experiment_id]} "
                f"({paths[0].relative_to(SNAPSHOTS_DIR)})"
                for experiment_id, paths in sorted(existing.items())
            )
            parser.error(
                "matching experiment/seed summaries already exist: "
                f"{collisions}. Use --skip to continue with the others or --force to rerun."
            )
        if existing and args.dry_run and not args.skip:
            print(
                "Dry run: existing matching summaries do not block preview; "
                "an actual run requires --skip or --force."
            )
        if args.skip:
            for experiment_id, paths in sorted(existing.items()):
                print(
                    f"Skipping {experiment_id} seed={planned_seeds[experiment_id]} "
                    f"(already saved: {paths[0].relative_to(SNAPSHOTS_DIR)})"
                )
            selected = [
                experiment_id
                for experiment_id in selected
                if experiment_id not in existing
            ]
    else:
        existing = {}

    if not selected:
        print("No experiments to run.")
        return 0

    failures: list[tuple[str, int]] = []
    for index, experiment_id in enumerate(selected, start=1):
        command = _command_for(
            experiment_id,
            args.threshold_position,
            args.learn_estimates,
            runner_options,
            args.rep,
        )
        print(
            f"[{index}/{len(selected)}] "
            f"{_describe(experiment_id, args.threshold_position, args.learn_estimates, runner_options, args.rep)}",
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
