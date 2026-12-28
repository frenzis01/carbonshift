#!/usr/bin/env python3
"""
Run `run_battery.py` across several PHASE-AWARE parameter grids.

Each phase of the Rust battery harness (see run_battery.py's module docstring)
is sensitive to a different subset of runtime knobs:

  - Every online strategy is sensitive to `max_batch_solver_parallelism`.
  - The `2f` and `aco` phases separately sweep the joint-batch 2F and ACO
    strategies. The `2f` phase also runs `2f_replan` (2F that re-solves
    not-yet-due assignments with every batch; it always uses one worker and
    honours `REPLAN_MAX_REQUESTS`).
  - The `per_request` phase keeps Bandit, singleton-best, Hazard, and the two
    random-reference policies grouped by their request-level decision policy,
    while sweeping their batch size.
    A batch still processes requests sequentially where the algorithm does so;
    it changes how often scheduler setup and committed feedback occur.
  - offline strategies (offline_singleton_best, offline_singleton_best_accurate,
    offline_2f, hazard, bandit, ant_colony): run each scenario synchronously,
    without the online worker pool, and are insensitive to online worker
    parallelism.

Sweeping every knob against every phase (the old flat PARAM_GRID behaviour)
therefore re-runs each phase many times for knobs that cannot change its
result. This script instead defines one `PhaseGrid` per phase, each pairing
the phase's *content* (which batch_sizes/strategies to exercise — the other
phases are left empty so run_battery.py skips them) with only the runtime
knobs that phase actually depends on.

For every grid point the script:
  1. loads `battery_config.json`
  2. overwrites it with the phase's content, input pattern, and knob values
  3. saves it back to `battery_config.json`
  4. invokes `python tests/simulation/run_battery.py`

`EXTRA_SLOTS_2F` adds request slots only when the selected phase includes
`2f`, `2f_replan`, or `offline_2f`. The scenario's `trim_after_slots` keeps
the reported results within its pre-extension horizon.

Request and carbon patterns are independent. Edit `INPUT_PATTERNS` to select
request-count patterns and `CARBON_PATTERNS` to select CI patterns. The default
CI pattern is sinusoidal with its configured noise; flat CI uses a constant
midpoint baseline with deterministic uniform ±10% jitter. Edit
`CARBON_REQUEST_ALIGNMENT`, `CARBON_PHASE_SHIFT_FRACTION`, and
`REQUEST_PATTERN_START` to configure the sinusoidal carbon wave. Pattern
settings are included in scenario and battery names to keep their output files
separate.

Edit the `FLAVOURS` list beside `INPUT_PATTERNS` to choose the flavour
definitions shared by the baseline and all enabled phases. Comment out entries
to test a subset. This list overrides `battery_config.json`'s `flavours` field
for runs launched by this script.

On Ctrl+C, the newly created folder for the interrupted run is removed unless
its final result files show that the run completed. Earlier completed folders
are left untouched.

Named experiments (see experiments.py) can be applied on top of everything
above without editing any constant:
    python tests/simulation/multiple_runs.py --list
    python tests/simulation/multiple_runs.py --test 21 --dry-run   # show, write nothing
    python tests/simulation/multiple_runs.py --test 21             # run it
    python tests/simulation/multiple_runs.py --test 21 --set thresholds=[1.0,2.0]
    python tests/simulation/multiple_runs.py --test 30 --set phases.dp.batch_sizes=[1]
`--dry-run` prints the elected settings and writes the config each run would
use to a temporary folder outside the repository; `battery_config.json` is not
touched. A summary of the key settings is always printed before running.

Usage (from the repository root):
    python tests/simulation/multiple_runs.py
    python tests/simulation/multiple_runs.py --phase dp 2f aco offline   # subset
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

# ─── paths ────────────────────────────────────────────────────────────────────
REPO_ROOT = Path(__file__).resolve().parents[2]
BATTERY_DIR = REPO_ROOT / "tests" / "battery"
CONFIG_PATH = BATTERY_DIR / "battery_config.json"
RUN_BATTERY_SCRIPT = BATTERY_DIR / "run_battery.py"

sys.path.insert(0, str(BATTERY_DIR / "scenarios"))
import experiments  # noqa: E402
from scenario_io import (  # noqa: E402
    CARBON_INTENSITY_PATTERNS,
    CARBON_REQUEST_ALIGNMENTS,
    REQUEST_PATTERN_STARTS,
)


@dataclass
class PhaseGrid:
    """One independently-runnable phase of the battery.

    `content` fixes which batch_sizes/strategies are exercised (the phases
    NOT covered by this grid are left empty so run_battery.py's per-phase
    gates skip them entirely — see `run_dp`/`run_online`/`run_offline` in
    run_battery.py). `knob_grid` lists only the runtime-knob combinations
    this phase is actually sensitive to; every other knob stays at
    `battery_config.json`'s existing value.
    """

    name: str
    content: Dict[str, Any]
    knob_grid: List[Dict[str, Any]] = field(default_factory=lambda: [{}])


# ─── phase content (which strategies/batch sizes each phase exercises) ────────
DP_CONTENT: Dict[str, Any] = {
    # "batch_sizes": [6, 8, 10, 12, 16, 22],
    # "batch_sizes": [8,10,22],
    # "batch_sizes": [1,4,6,8,22],
    "batch_sizes": [1,4,6,8,16],
    "online_strategies": [],
    "additional_strategies": [],
}

BATCH_2F_CONTENT: Dict[str, Any] = {
    "batch_sizes": [],
    "online_strategies": [
        "2f",
        # 2f with replanning of not-yet-due assignments: one solver worker,
        # capped by REPLAN_MAX_REQUESTS below.
        "2f_replan",
        ],
    "online_batch_sizes": [200,],
    "additional_strategies": [],
}


BATCH_ACO_CONTENT: Dict[str, Any] = {
    "batch_sizes": [],
    "online_strategies": [
        "ant_colony",
        ],
    "online_batch_sizes": [1,8,50,100,200,1000,5000],
    "additional_strategies": [],
}


PER_REQUEST_ONLINE_CONTENT: Dict[str, Any] = {
    "batch_sizes": [],
    "online_strategies": [
        # "bandit",
        "singleton_best",
        # "hazard",
        # "random_slotflav",
        # "random_flav",
    ],
    "online_batch_sizes": [8],
    "additional_strategies": [],
}

OFFLINE_CONTENT: Dict[str, Any] = {
    "batch_sizes": [],
    "online_strategies": [],
    "additional_strategies": [
        # "offline_singleton_best",
        "offline_2f",
        # "offline_singleton_best_accurate",
        # "offline_random_slotflav",
        # "offline_random_flav",
        # "hazard",
        # "bandit",
        # "ant_colony",
    ],
}

SUPPORTED_INPUT_PATTERNS = ("sinusoidal", "flat")
OUTPUT_INPUT_PATTERN_TOKENS = {"sinusoidal": "sine", "flat": "FLAT"}
OUTPUT_ALIGNMENT_TOKENS = {
    "in-phase": "IP",
    "phase-opposition": "PO",
    "phase-shifted": "PS",
}
OUTPUT_REQUEST_START_TOKENS = {"low": "L", "high": "H"}
OUTPUT_CARBON_PATTERN_TOKENS = {"sinusoidal": "", "flat": "_CI_FLAT"}
OUTPUT_PHASE_TOKENS = {"per_request": "perrequest"}
_SCENARIO_WAVE_SUFFIX = re.compile(
    r"_(?:IP|PO)_[LH]$|_PS_shift[+-]?[0-9]+(?:p[0-9]+)?(?:e[+-]?[0-9]+)?_[LH]$"
)

# Shared by the baseline and all phases. Comment out entries to restrict the
# available solver choices for a test run.
FLAVOURS: List[Dict[str, Any]] = [
    {"name": "Accurate", "error": 0.0, "duration_sec": 60.0},
    {"name": "Balanced", "error": 2.5, "duration_sec": 30.0},
    {"name": "Fast", "error": 5.0, "duration_sec": 10.0},
]

APPEND_SUFFIX_TO_SCENARIOS = True

REPEATED_RUNS = 1
BATTERY_ID_PREFIX = "T30"
# Extra request-arrival slots used by 2F runs. Set to 0 to disable the extension.
EXTRA_SLOTS_2F = 0
TWO_F_STRATEGIES = frozenset({"offline_2f", "2f", "2f_replan"})

# Select which supported scenario pattern(s) the default sweep runs.
INPUT_PATTERNS = ("sinusoidal",)
# Independent CI pattern(s); use ("flat",) for a flat baseline with ±10% jitter.
CARBON_PATTERNS = ("sinusoidal",)
# Sinusoidal-only relationship, shift amount, and request-wave orientation.
# "in-phase"
# "phase_opposition"
# "phase-shifted"
CARBON_REQUEST_ALIGNMENT = "in-phase"
# Used only for phase-shifted; 0.25 is halfway from alignment to opposition.
CARBON_PHASE_SHIFT_FRACTION = 0.25
REQUEST_PATTERN_START = "low"

# ─── phase-specific knob grids ─────────────────────────────────────────────────
# DP + online strategies: parallelism x threshold.
# for parallelism in (1, 8, 20)
# for max_error_threshold in (3.0, 3.5, 4.0, 4.5)
_PARALLELISM_X_THRESHOLD = [
    {
        "max_batch_solver_parallelism": parallelism,
        "max_error_threshold": threshold,
    }
    for parallelism in (1,)
    for threshold in (4.0,)
]

# Cap on how many already-assigned requests the "2f_replan" policy re-solves
# with each batch, soonest-scheduled first. 0 = no cap; set a high value
# (e.g. 30000) to bound the size of each solve.
REPLAN_MAX_REQUESTS = 0
_2F_KNOBS = [
    {**knobs, "replan_max_requests": REPLAN_MAX_REQUESTS}
    for knobs in _PARALLELISM_X_THRESHOLD
]

# Optional settings that apply to EVERY run of every phase. `None` leaves
# whatever battery_config.json already says. `--test` sets them from the chosen
# experiment; set them here to configure a custom run by hand.
#
# Capacity-tier caps as multiples of each scenario's `requests_per_slot`, e.g.
# (1.0, 1.75): up to 1x the average load costs x1.0, up to 1.75x costs x1.5,
# anything beyond costs x5.0 (see CAPACITY_TIER_MULTIPLIERS).
CAPACITY_TIER_FACTORS: tuple[float, float] | None = None
CAPACITY_TIER_MULTIPLIERS = experiments.TIER_MULTIPLIERS
# Ant-colony search effort for nshift (overrides battery_config.json).
ACO_N_ANTS: int | None = None
ACO_N_ITERATIONS: int | None = None

PHASES: Dict[str, PhaseGrid] = {
    "dp": PhaseGrid("dp", DP_CONTENT, _PARALLELISM_X_THRESHOLD),
    "2f": PhaseGrid("2f", BATCH_2F_CONTENT, _2F_KNOBS),
    "aco": PhaseGrid("aco", BATCH_ACO_CONTENT, _PARALLELISM_X_THRESHOLD),
    "per_request": PhaseGrid(
        "per_request", PER_REQUEST_ONLINE_CONTENT, _PARALLELISM_X_THRESHOLD
    ),
    # Offline strategies can also be evaluated with different per-scenario error
    # thresholds; their execution is independent of the online worker pool.
    "offline": PhaseGrid(
        "offline",
        OFFLINE_CONTENT,
        [{"max_error_threshold": threshold} for threshold in (4.0,)],
    ),
}

# Which phases to run when `--phase` is not given.
DEFAULT_PHASES = ["dp", "2f", "aco", "per_request", "offline"]


def load_config(path: Path) -> Dict[str, Any]:
    """Load the battery configuration JSON."""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_config(path: Path, cfg: Dict[str, Any]) -> None:
    """Save the battery configuration JSON preserving a readable format."""
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def _strip_scenario_output_suffixes(scenario_id: str) -> str:
    """Remove pattern and wave tags previously added by this sweep script."""
    while True:
        previous = scenario_id
        scenario_id = _SCENARIO_WAVE_SUFFIX.sub("", scenario_id)
        if scenario_id.endswith(OUTPUT_CARBON_PATTERN_TOKENS["flat"]):
            scenario_id = scenario_id[: -len(OUTPUT_CARBON_PATTERN_TOKENS["flat"])]
        for token in OUTPUT_INPUT_PATTERN_TOKENS.values():
            suffix = f"_{token}"
            if scenario_id.endswith(suffix):
                scenario_id = scenario_id[: -len(suffix)]
        if scenario_id == previous:
            return scenario_id


def _with_input_pattern(cfg: Dict[str, Any], input_pattern: str) -> Dict[str, Any]:
    """Return a config copy whose scenarios identify one simulation pattern."""
    if input_pattern not in SUPPORTED_INPUT_PATTERNS:
        raise ValueError(f"Unknown input pattern: {input_pattern!r}")

    output_token = OUTPUT_INPUT_PATTERN_TOKENS[input_pattern]
    patterned_cfg = dict(cfg)
    patterned_cfg["scenarios"] = []
    for scenario in cfg.get("scenarios", []):
        scenario_id = _strip_scenario_output_suffixes(scenario["id"])
        if APPEND_SUFFIX_TO_SCENARIOS:
            scenario_id = f"{scenario_id}_{output_token}"
        patterned_cfg["scenarios"].append(
            {**scenario, "id": scenario_id, "input_pattern": input_pattern}
        )
    return patterned_cfg


def _wave_output_suffix() -> str:
    """Return compact output-only tags for the selected sinusoidal wave."""
    alignment = OUTPUT_ALIGNMENT_TOKENS[CARBON_REQUEST_ALIGNMENT]
    request_start = OUTPUT_REQUEST_START_TOKENS[REQUEST_PATTERN_START]
    if CARBON_REQUEST_ALIGNMENT == "phase-shifted":
        shift = f"{CARBON_PHASE_SHIFT_FRACTION:g}".replace(".", "p")
        alignment = f"{alignment}_shift{shift}"
    return f"_{alignment}_{request_start}"


def _with_carbon_pattern(
    cfg: Dict[str, Any], carbon_pattern: str
) -> Dict[str, Any]:
    """Set the independent CI pattern and normalize its identifying scenario tags."""
    if carbon_pattern not in CARBON_INTENSITY_PATTERNS:
        raise ValueError(f"Unknown carbon pattern: {carbon_pattern!r}")
    if carbon_pattern == "sinusoidal":
        if CARBON_REQUEST_ALIGNMENT not in CARBON_REQUEST_ALIGNMENTS:
            raise ValueError(
                f"Unknown carbon request alignment: {CARBON_REQUEST_ALIGNMENT!r}"
            )
        if REQUEST_PATTERN_START not in REQUEST_PATTERN_STARTS:
            raise ValueError(f"Unknown request pattern start: {REQUEST_PATTERN_START!r}")
        if not 0.0 <= CARBON_PHASE_SHIFT_FRACTION <= 0.5:
            raise ValueError("CARBON_PHASE_SHIFT_FRACTION must be between 0 and 0.5")

    wave_suffix = _wave_output_suffix() if carbon_pattern == "sinusoidal" else ""
    configured = dict(cfg)
    configured["scenarios"] = []
    for scenario in cfg.get("scenarios", []):
        input_pattern = scenario.get("input_pattern", "sinusoidal")
        scenario_id = _strip_scenario_output_suffixes(scenario["id"])
        if APPEND_SUFFIX_TO_SCENARIOS:
            input_token = OUTPUT_INPUT_PATTERN_TOKENS[input_pattern]
            scenario_id = f"{scenario_id}_{input_token}{wave_suffix}"
            if carbon_pattern == "flat":
                scenario_id += OUTPUT_CARBON_PATTERN_TOKENS["flat"]
        updated = {**scenario, "id": scenario_id, "carbon_pattern": carbon_pattern}
        if carbon_pattern == "sinusoidal":
            updated.update(
                carbon_request_alignment=CARBON_REQUEST_ALIGNMENT,
                carbon_phase_shift_fraction=CARBON_PHASE_SHIFT_FRACTION,
                request_pattern_start=REQUEST_PATTERN_START,
            )
        configured["scenarios"].append(updated)
    return configured


def _with_sinusoidal_wave_settings(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Compatibility helper for applying the selected sinusoidal CI settings."""
    return _with_carbon_pattern(cfg, "sinusoidal")


def run_battery() -> int:
    """Invoke run_battery.py, stopping its process tree cleanly on Ctrl+C."""
    cmd = [sys.executable, str(RUN_BATTERY_SCRIPT.relative_to(REPO_ROOT))]
    print(f"Running: {' '.join(cmd)}")
    process = subprocess.Popen(
        cmd,
        cwd=REPO_ROOT,
        # Isolate the child tree so Ctrl+C can be forwarded once, then fully
        # waited for before the caller removes an incomplete output directory.
        start_new_session=(os.name == "posix"),
    )
    try:
        return process.wait()
    except KeyboardInterrupt:
        if process.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGINT)
                elif hasattr(signal, "CTRL_BREAK_EVENT"):
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
            except ProcessLookupError:
                pass

            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        raise


def _run_output_root(cfg: Dict[str, Any]) -> Path:
    output_root = Path(cfg.get("output_dir", "results"))
    if not output_root.is_absolute():
        output_root = REPO_ROOT / output_root
    return output_root.resolve()


def _matching_run_directories(
    output_root: Path, battery_id: str
) -> set[Path]:
    prefix = f"{battery_id}_"
    if not output_root.is_dir():
        return set()
    return {
        run_dir.resolve()
        for run_dir in output_root.iterdir()
        if run_dir.name.startswith(prefix)
        and run_dir.is_dir()
        and not run_dir.is_symlink()
    }


def _run_folder_is_complete(run_dir: Path, battery_id: str) -> bool:
    required_files = (
        f"battery_results_{battery_id}.csv",
        f"battery_timings_{battery_id}.csv",
        f"per_n_timings_{battery_id}.csv",
        "README.md",
    )
    return all((run_dir / filename).is_file() for filename in required_files)


def _remove_interrupted_run_folder(
    cfg: Dict[str, Any], existing_run_directories: set[Path]
) -> None:
    """Remove newly created incomplete outputs, but preserve earlier or finished runs."""
    output_root = _run_output_root(cfg)
    battery_id = str(cfg.get("battery_id", "run"))
    if not output_root.is_dir():
        return

    for run_dir in output_root.iterdir():
        if (
            not run_dir.name.startswith(f"{battery_id}_")
            or not run_dir.is_dir()
            or run_dir.is_symlink()
            or run_dir.resolve() in existing_run_directories
            or _run_folder_is_complete(run_dir, battery_id)
        ):
            continue

        print(
            f"Removing incomplete battery run folder after Ctrl+C: {run_dir}",
            file=sys.stderr,
        )
        shutil.rmtree(run_dir)


def _global_knobs() -> Dict[str, Any]:
    """Knobs that apply to every grid point (only those that are set)."""
    knobs: Dict[str, Any] = {}
    if CAPACITY_TIER_FACTORS is not None:
        knobs["capacity_tier_factors"] = tuple(CAPACITY_TIER_FACTORS)
    if ACO_N_ANTS is not None:
        knobs["aco_n_ants"] = ACO_N_ANTS
    if ACO_N_ITERATIONS is not None:
        knobs["aco_n_iterations"] = ACO_N_ITERATIONS
    return knobs


def _tiers_from_factors(requests_per_slot: float, factors) -> List[Dict[str, Any]]:
    """Three-tier ladder whose caps scale with the scenario's average load."""
    first, second = factors
    low, mid, high = CAPACITY_TIER_MULTIPLIERS
    return [
        {"max_requests": round(first * requests_per_slot), "multiplier": low},
        {"max_requests": round(second * requests_per_slot), "multiplier": mid},
        {"max_requests": None, "multiplier": high},
    ]


def build_run_config(
    base_cfg: Dict[str, Any],
    phase: PhaseGrid,
    idx: int,
    battery_id_prefix: str,
    input_pattern: str,
    carbon_pattern: str,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (config, knobs) for grid point `idx` (1-based) of `phase`.

    Pure: nothing is written, so the dry run and the real run share it.
    """
    knobs = {**_global_knobs(), **phase.knob_grid[idx - 1]}
    shown_knobs = dict(knobs)

    cfg = dict(base_cfg)
    cfg.update(phase.content)
    cfg["flavours"] = FLAVOURS
    cfg = _with_input_pattern(cfg, input_pattern)
    cfg = _with_carbon_pattern(cfg, carbon_pattern)

    # `max_error_threshold` and the tier caps are per-scenario settings
    # (nested under "scenarios"[i]), not top-level runtime knobs: apply them
    # to every scenario entry instead of setting a (meaningless) root key.
    knobs = dict(knobs)
    max_error_threshold = knobs.pop("max_error_threshold", None)
    tier_factors = knobs.pop("capacity_tier_factors", None)
    cfg.update(knobs)
    if max_error_threshold is not None:
        cfg["scenarios"] = [
            {**scenario, "max_error_threshold": max_error_threshold}
            for scenario in cfg.get("scenarios", [])
        ]
    if tier_factors is not None:
        cfg["scenarios"] = [
            {
                **scenario,
                "capacity_tiers": _tiers_from_factors(
                    scenario["requests_per_slot"], tier_factors
                ),
            }
            for scenario in cfg.get("scenarios", [])
        ]

    if EXTRA_SLOTS_2F < 0:
        raise ValueError("EXTRA_SLOTS_2F must be non-negative")
    selected_strategies = set(cfg.get("online_strategies") or [])
    selected_strategies.update(cfg.get("additional_strategies") or [])
    if EXTRA_SLOTS_2F and selected_strategies.intersection(TWO_F_STRATEGIES):
        cfg["scenarios"] = [
            {
                **scenario,
                "total_slots": int(scenario["total_slots"]) + EXTRA_SLOTS_2F,
                "trim_after_slots": int(scenario["total_slots"]),
            }
            for scenario in cfg.get("scenarios", [])
        ]

    input_pattern_token = OUTPUT_INPUT_PATTERN_TOKENS[input_pattern]
    carbon_suffix = (
        _wave_output_suffix()
        if carbon_pattern == "sinusoidal"
        else OUTPUT_CARBON_PATTERN_TOKENS["flat"]
    )
    phase_token = OUTPUT_PHASE_TOKENS.get(phase.name, phase.name)
    cfg["battery_id"] = (
        f"{battery_id_prefix}_{input_pattern_token}{carbon_suffix}_{phase_token}_{idx - 1}"
    )
    return cfg, shown_knobs


def run_phase(
    base_cfg: Dict[str, Any],
    phase: PhaseGrid,
    battery_id_prefix: str,
    input_pattern: str,
    carbon_pattern: str,
) -> int:
    """Run every grid point of one phase, returning the last non-zero exit
    status seen (0 if all grid points succeeded)."""
    overall_status = 0
    total = len(phase.knob_grid)

    for idx in range(1, total + 1):
        cfg, knobs = build_run_config(
            base_cfg, phase, idx, battery_id_prefix, input_pattern, carbon_pattern
        )

        print("\n" + "=" * 70)
        carbon_settings = (
            f"carbon_alignment={CARBON_REQUEST_ALIGNMENT}, "
            f"phase_shift={CARBON_PHASE_SHIFT_FRACTION:g}, "
            f"request_start={REQUEST_PATTERN_START}"
            if carbon_pattern == "sinusoidal"
            else "flat carbon baseline with ±10% jitter"
        )
        print(
            f"Input pattern '{input_pattern}', carbon pattern '{carbon_pattern}', "
            f"phase '{phase.name}' — {carbon_settings}, "
            f"run {idx}/{total}: knobs={knobs}"
        )
        print("=" * 70)

        save_config(CONFIG_PATH, cfg)
        existing_run_directories = _matching_run_directories(
            _run_output_root(cfg), str(cfg.get("battery_id", "run"))
        )
        try:
            status = run_battery()
        except KeyboardInterrupt:
            _remove_interrupted_run_folder(cfg, existing_run_directories)
            raise
        if status != 0:
            print(
                f"WARNING: run_battery.py exited with status {status} "
                f"for phase={phase.name} run {idx}",
                file=sys.stderr,
            )
            overall_status = status

    return overall_status


# ─── named experiments, planning and summary ──────────────────────────────────
def apply_experiment(experiment: "experiments.Experiment", test_id: str) -> None:
    """Point this module's constants and phase grids at `experiment`.

    After this call the module behaves as if the constants had been edited by
    hand, so everything else (patterns, grids, run_phase) is unchanged.
    """
    global INPUT_PATTERNS, CARBON_PATTERNS, CARBON_REQUEST_ALIGNMENT
    global CARBON_PHASE_SHIFT_FRACTION, REQUEST_PATTERN_START, FLAVOURS, PHASES
    global DEFAULT_PHASES, BATTERY_ID_PREFIX, REPEATED_RUNS
    global CAPACITY_TIER_FACTORS, ACO_N_ANTS, ACO_N_ITERATIONS

    if experiment.pattern not in experiments.PATTERNS:
        raise ValueError(
            f"Unknown pattern {experiment.pattern!r}; use one of {sorted(experiments.PATTERNS)}"
        )
    if experiment.flavours not in experiments.FLAVOUR_SETS:
        raise ValueError(
            f"Unknown flavour set {experiment.flavours!r}; "
            f"use one of {sorted(experiments.FLAVOUR_SETS)}"
        )
    unknown = set(experiment.phases) - set(experiments.PHASE_NAMES)
    if unknown:
        raise ValueError(f"Unknown phase(s) {sorted(unknown)}")
    if not experiment.phases:
        raise ValueError("The experiment defines no phases")

    pattern = experiments.PATTERNS[experiment.pattern]
    INPUT_PATTERNS = (pattern["input"],)
    CARBON_PATTERNS = (pattern["carbon"],)
    CARBON_REQUEST_ALIGNMENT = pattern["alignment"]
    CARBON_PHASE_SHIFT_FRACTION = pattern["shift"]
    REQUEST_PATTERN_START = "low"
    FLAVOURS = [dict(flavour) for flavour in experiments.FLAVOUR_SETS[experiment.flavours]]
    CAPACITY_TIER_FACTORS = tuple(experiment.tier_factors)
    ACO_N_ANTS, ACO_N_ITERATIONS = experiment.aco_params
    BATTERY_ID_PREFIX = f"T{test_id}"
    if experiment.repetitions is not None:
        REPEATED_RUNS = experiment.repetitions

    empty = {"batch_sizes": [], "online_strategies": [], "additional_strategies": []}
    phases: Dict[str, PhaseGrid] = {}
    for name in experiments.PHASE_NAMES:
        if name not in experiment.phases:
            continue
        content = {**empty, **experiment.phases[name]}
        grid = []
        for threshold in experiment.thresholds:
            # Offline strategies do not use the online worker pool, so they are
            # swept over thresholds only.
            for parallelism in ((None,) if name == "offline" else experiment.parallelism):
                knobs: Dict[str, Any] = {"max_error_threshold": threshold}
                if parallelism is not None:
                    knobs["max_batch_solver_parallelism"] = parallelism
                if name == "2f":
                    knobs["replan_max_requests"] = experiment.replan_max_requests
                grid.append(knobs)
        phases[name] = PhaseGrid(name, content, grid)
    PHASES = phases
    DEFAULT_PHASES = list(phases)


def plan_runs(base_cfg: Dict[str, Any], phase_names: List[str], battery_id_prefix: str):
    """Yield every run that would execute, in order, without running anything."""
    for repetition in range(1, REPEATED_RUNS + 1):
        repetition_prefix = f"{battery_id_prefix}_rep{repetition:02d}"
        for input_pattern in INPUT_PATTERNS:
            for carbon_pattern in CARBON_PATTERNS:
                for phase_name in phase_names:
                    phase = PHASES[phase_name]
                    for idx in range(1, len(phase.knob_grid) + 1):
                        cfg, knobs = build_run_config(
                            base_cfg, phase, idx, repetition_prefix,
                            input_pattern, carbon_pattern,
                        )
                        yield {
                            "repetition": repetition, "phase": phase_name,
                            "idx": idx, "cfg": cfg, "knobs": knobs,
                        }


def _fmt_tiers(scenario: Dict[str, Any]) -> str:
    rps = scenario.get("requests_per_slot") or 1
    parts = []
    for tier in scenario.get("capacity_tiers", []):
        cap = tier.get("max_requests")
        label = "inf" if cap is None else f"{cap} ({cap / rps:.3g}x)"
        parts.append(f"<= {label}: x{tier['multiplier']:g}")
    return "; ".join(parts) or "(default)"


def describe_plan(
    runs: List[Dict[str, Any]], label: str, battery_id_prefix: str, dry_run: bool
) -> str:
    """Human-readable summary of the key settings of the planned runs."""
    first = [r for r in runs if r["repetition"] == 1]
    lines = ["=" * 78, f"{label}", "=" * 78]
    lines.append(f"mode            : {'DRY RUN (nothing is run or written to the repo)' if dry_run else 'RUN'}")
    lines.append(f"battery prefix  : {battery_id_prefix}   repetitions: {REPEATED_RUNS}")
    lines.append(f"input pattern   : {', '.join(INPUT_PATTERNS)}")
    carbon = ", ".join(CARBON_PATTERNS)
    if "sinusoidal" in CARBON_PATTERNS:
        carbon += (
            f" (alignment={CARBON_REQUEST_ALIGNMENT}, shift={CARBON_PHASE_SHIFT_FRACTION:g}, "
            f"request_start={REQUEST_PATTERN_START})"
        )
    lines.append(f"carbon pattern  : {carbon}")
    lines.append(f"flavours        : {', '.join(f['name'] for f in FLAVOURS)}")
    if first:
        cfg0 = first[0]["cfg"]
        lines.append(
            f"ACO             : n_ants={cfg0.get('aco_n_ants')} n_iterations={cfg0.get('aco_n_iterations')}"
        )
        lines.append("scenarios       :")
        for scenario in cfg0.get("scenarios", []):
            trim_after_slots = scenario.get("trim_after_slots")
            horizon = f"{scenario['total_slots']} request slots"
            if trim_after_slots is not None:
                horizon += f", results trimmed to first {trim_after_slots} slots"
            lines.append(
                f"  - {scenario['id']}: {scenario['requests_per_slot']:g} req/slot, "
                f"{horizon}, threshold {scenario.get('max_error_threshold')}"
            )
            lines.append(f"      tiers: {_fmt_tiers(scenario)}")
    lines.append(f"runs            : {len(first)} per repetition, {len(runs)} in total")
    lines.append("-" * 78)
    for run in first:
        cfg, knobs = run["cfg"], run["knobs"]
        strategies = (
            list(cfg.get("online_strategies") or [])
            + list(cfg.get("additional_strategies") or [])
        )
        sizes = cfg.get("batch_sizes") or cfg.get("online_batch_sizes") or []
        detail = ", ".join(strategies) if strategies else "dp"
        lines.append(f"{cfg['battery_id']}")
        lines.append(
            f"    {run['phase']:<12} {detail}  N={sizes if sizes else '-'}  "
            f"parallelism={knobs.get('max_batch_solver_parallelism', '-')}  "
            f"threshold={knobs.get('max_error_threshold', '-')}"
        )
    lines.append("=" * 78)
    return "\n".join(lines)


def write_dry_run(runs: List[Dict[str, Any]], summary: str) -> Path:
    """Write each run's config to a fresh temp folder and return its path."""
    root = Path(tempfile.mkdtemp(prefix=f"carbonshift_dryrun_{datetime.now():%H%M%S}_"))
    (root / "summary.txt").write_text(summary + "\n", encoding="utf-8")
    for run in runs:
        run_dir = root / run["cfg"]["battery_id"]
        run_dir.mkdir(parents=True, exist_ok=True)
        save_config(run_dir / "battery_config.json", run["cfg"])
    return root


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--phase",
        nargs="+",
        choices=list(PHASES.keys()),
        default=None,
        help="Which phase grid(s) to run (default: all of the active setup).",
    )
    parser.add_argument(
        "--battery-id-prefix",
        default=None,
        help="Prefix used to build each run's battery_id "
        "(final id includes input/carbon wave settings, phase, and grid index). "
        "Defaults to BATTERY_ID_PREFIX, or T<index> with --test.",
    )
    parser.add_argument(
        "--test", metavar="INDEX",
        help="Apply a named experiment from experiments.py (e.g. 21).",
    )
    parser.add_argument(
        "--set", action="append", default=[], metavar="KEY=VALUE",
        help="Override an experiment field, e.g. thresholds=[1.0,2.0] or "
        "phases.2f.online_batch_sizes=[100]. Requires --test. Repeatable.",
    )
    parser.add_argument(
        "--list", action="store_true", help="List the available experiments and exit."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the elected settings and write the configs to a temporary "
        "folder instead of running; the repository files are not touched.",
    )
    args = parser.parse_args(argv)

    if args.list:
        for key, exp in sorted(experiments.EXPERIMENTS.items()):
            print(f"{key:>4}  {exp.pattern:<9} {exp.title:<28} {exp.description}")
        return 0
    if args.set and not args.test:
        print("--set requires --test.", file=sys.stderr)
        return 2

    label = "Custom run (multiple_runs.py constants)"
    if args.test:
        try:
            test_id = str(args.test).zfill(2) if str(args.test).isdigit() else str(args.test)
            experiment = experiments.apply_overrides(
                experiments.get_experiment(test_id), args.set
            )
            apply_experiment(experiment, test_id)
        except (KeyError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        label = f"Test {test_id}: {experiment.title} — {experiment.description}"
        if args.set:
            label += f"   [overrides: {' '.join(args.set)}]"

    phase_names = args.phase or list(DEFAULT_PHASES)
    unknown = [name for name in phase_names if name not in PHASES]
    if unknown:
        print(
            f"Phase(s) {unknown} are not part of this setup; available: {list(PHASES)}",
            file=sys.stderr,
        )
        return 2
    battery_id_prefix = args.battery_id_prefix or BATTERY_ID_PREFIX

    if REPEATED_RUNS < 1:
        print("REPEATED_RUNS must be at least 1.", file=sys.stderr)
        return 1

    if not CONFIG_PATH.exists():
        print(f"Configuration file not found: {CONFIG_PATH}", file=sys.stderr)
        return 1

    base_cfg = load_config(CONFIG_PATH)

    runs = list(plan_runs(base_cfg, phase_names, battery_id_prefix))
    summary = describe_plan(runs, label, battery_id_prefix, args.dry_run)
    print(summary, flush=True)

    if args.dry_run:
        folder = write_dry_run(runs, summary)
        print(f"\nDry run: the config of each run was written to\n  {folder}")
        print("battery_config.json and the results folder were not touched.")
        return 0

    overall_status = 0
    try:
        for repetition in range(1, REPEATED_RUNS + 1):
            repetition_prefix = f"{battery_id_prefix}_rep{repetition:02d}"
            print(
                f"\nStarting repetition {repetition}/{REPEATED_RUNS} "
                f"(battery ID prefix: {repetition_prefix})",
                flush=True,
            )
            for input_pattern in INPUT_PATTERNS:
                for carbon_pattern in CARBON_PATTERNS:
                    for phase_name in phase_names:
                        status = run_phase(
                            base_cfg,
                            PHASES[phase_name],
                            repetition_prefix,
                            input_pattern,
                            carbon_pattern,
                        )
                        if status != 0:
                            overall_status = status
    except KeyboardInterrupt:
        print(
            "\nInterrupted by user. The active child process was stopped, "
            "incomplete output was cleaned, and the original battery config "
            "was restored.",
            file=sys.stderr,
        )
        overall_status = 130
    finally:
        # Always restore the on-disk config to its pre-run state so repeated
        # invocations (or manual edits) aren't clobbered by the last grid
        # point's overrides.
        save_config(CONFIG_PATH, base_cfg)

    print("\n" + "=" * 70)
    print(
        f"All requested input patterns ({', '.join(INPUT_PATTERNS)}), carbon "
        f"patterns ({', '.join(CARBON_PATTERNS)}), and phases "
        f"({', '.join(phase_names)}) completed for {REPEATED_RUNS} "
        f"repetition(s)."
    )
    print("=" * 70)
    return overall_status


if __name__ == "__main__":
    sys.exit(main())
