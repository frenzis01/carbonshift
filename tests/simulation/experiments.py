"""Catalogue of named battery experiments, applied on top of `multiple_runs.py`.

`multiple_runs.py` stays the engine: it still works exactly as before when run
without arguments, with its own module-level constants and knob grids. This
file only adds *data*: one `Experiment` per row of the test table, selectable
with `--test <index>`.

    python tests/simulation/multiple_runs.py --list
    python tests/simulation/multiple_runs.py --test 21 --dry-run
    python tests/simulation/multiple_runs.py --test 21
    python tests/simulation/multiple_runs.py --test 21 --set thresholds=[1.0,2.0]
    python tests/simulation/multiple_runs.py --test 30 --set phases.2f.online_batch_sizes=[100,200]

To add a test, add one entry to `EXPERIMENTS` (copy a similar one, or derive it
with `dataclasses.replace`). Nothing else needs to change.

Tuned values shared by several tests live in `BEST`; editing it there changes
every "best tuned settings" row at once.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field, fields, replace
from typing import Any, Dict, Optional, Tuple

# ─── tuned settings shared by the "full compare" and "final" tests ─────────────
# Change these when tuning changes your mind; every experiment that refers to
# BEST follows.
BEST: Dict[str, Any] = {
    "dp_batch_size": 4,
    "twof_batch_size": 200,
    "swarm_batch_size": 8,
    "aco": (10, 3),          # (n_ants, n_iterations)
    "tier_factors": (1.0, 1.75),
    "parallelism": 1,
    "threshold": 4.0,
}

# Request/carbon pattern shorthands used by the table (IP, PO, PS, FLAT, ...).
PATTERNS: Dict[str, Dict[str, Any]] = {
    "IP": dict(input="sinusoidal", carbon="sinusoidal", alignment="in-phase", shift=0.25),
    "PO": dict(input="sinusoidal", carbon="sinusoidal", alignment="phase-opposition", shift=0.25),
    "PS": dict(input="sinusoidal", carbon="sinusoidal", alignment="phase-shifted", shift=0.25),
    # Flat arrivals over a sinusoidal carbon wave, and flat arrivals over flat carbon.
    "FLAT": dict(input="flat", carbon="sinusoidal", alignment="in-phase", shift=0.25),
    "FLAT_FLAT": dict(input="flat", carbon="flat", alignment="in-phase", shift=0.25),
}

FLAVOUR_SETS: Dict[str, list] = {
    "ABF": [
        {"name": "Accurate", "error": 0.0, "duration_sec": 60.0},
        {"name": "Balanced", "error": 2.5, "duration_sec": 30.0},
        {"name": "Fast", "error": 5.0, "duration_sec": 10.0},
    ],
    "A": [{"name": "Accurate", "error": 0.0, "duration_sec": 60.0}],
}

# Multipliers of the three capacity tiers (up to the first cap, up to the
# second cap, beyond it). Only the two caps change between experiments.
TIER_MULTIPLIERS: Tuple[float, float, float] = (1.0, 1.5, 5.0)

PHASE_NAMES = ("dp", "2f", "aco", "per_request", "offline")
SWARM_STRATEGIES = ["bandit", "singleton_best", "hazard", "random_slotflav", "random_flav"]
OFFLINE_ALL = [
    "offline_singleton_best", "offline_singleton_best_accurate",
    "offline_random_slotflav", "offline_random_flav", "hazard", "bandit", "ant_colony",
]


# ─── phase content helpers (what each phase of the battery exercises) ─────────
def dp(*batch_sizes: int) -> Dict[str, Any]:
    return {"batch_sizes": list(batch_sizes)}


def twof(batch_sizes, strategies=("2f",)) -> Dict[str, Any]:
    return {"online_strategies": list(strategies), "online_batch_sizes": list(batch_sizes)}


def aco(batch_sizes) -> Dict[str, Any]:
    return {"online_strategies": ["ant_colony"], "online_batch_sizes": list(batch_sizes)}


def per_request(batch_sizes, strategies=SWARM_STRATEGIES) -> Dict[str, Any]:
    return {"online_strategies": list(strategies), "online_batch_sizes": list(batch_sizes)}


def offline(strategies) -> Dict[str, Any]:
    return {"additional_strategies": list(strategies)}


@dataclass(frozen=True)
class Experiment:
    """One row of the test table, as plain data."""

    title: str
    description: str = ""
    pattern: str = "IP"
    flavours: str = "ABF"
    # Capacity-tier caps as multiples of each scenario's requests_per_slot.
    tier_factors: Tuple[float, float] = BEST["tier_factors"]
    thresholds: Tuple[float, ...] = (BEST["threshold"],)
    parallelism: Tuple[int, ...] = (BEST["parallelism"],)
    aco_params: Tuple[int, int] = BEST["aco"]
    # Cap of the 2f_replan policy (0 = unlimited).
    replan_max_requests: int = 0
    # None keeps `multiple_runs.REPEATED_RUNS`.
    repetitions: Optional[int] = None
    # phase name -> content (see the helpers above). Order is the run order.
    phases: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def _swarm_phases(extra: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    """The 'compare everything with tuned settings' phase set."""
    phases = {
        "dp": dp(BEST["dp_batch_size"]),
        "2f": twof([BEST["twof_batch_size"]], ("2f", "2f_replan")),
        "aco": aco([BEST["swarm_batch_size"]]),
        "per_request": per_request([BEST["swarm_batch_size"]]),
        "offline": offline(["offline_2f", *OFFLINE_ALL]),
    }
    phases.update(extra or {})
    return phases


def _cap_phases(with_singleton: bool = False) -> Dict[str, Dict[str, Any]]:
    """Phase set of the 'cap tiers at best factors' tests (Accurate only)."""
    phases: Dict[str, Dict[str, Any]] = {
        "2f": twof([200, 500, 1000, 5000], ("2f", "2f_replan")),
        "offline": offline(["offline_2f", "offline_singleton_best"]),
    }
    if with_singleton:
        phases["per_request"] = per_request([BEST["swarm_batch_size"]], ["singleton_best"])
    return phases


def _cap_compare(tier_factors) -> Experiment:
    """DP vs 2F vs singleton_best, Accurate flavour only, for one tier layout."""
    return Experiment(
        title="Cap tiers", pattern="IP", flavours="A", tier_factors=tier_factors,
        phases={
            "dp": dp(BEST["dp_batch_size"]),
            "2f": twof([BEST["twof_batch_size"]]),
            "per_request": per_request([BEST["swarm_batch_size"]], ["singleton_best"]),
        },
    )


_COMPARE_DESC = "Compare all strategies at their best tuned settings."
_FINAL_DESC = "Cap tiers at the best factors, 2F against accurate-only baselines."

EXPERIMENTS: Dict[str, Experiment] = {
    # ── tuning DP ────────────────────────────────────────────────────────────
    "00": Experiment("Tuning DP", "Tune batch_size.", tier_factors=(1.0, 2.0),
                     parallelism=(20,), phases={"dp": dp(1, 4, 6, 8, 22)}),
    "01": Experiment("Tuning DP", "Tune batch_size and parallelism.",
                     parallelism=(1, 10, 20), phases={"dp": dp(1, 2, 3, 4, 5)}),
    "02": Experiment("Tuning DP", "Tune batch_size with no parallelism.",
                     phases={"dp": dp(1, 4, 8, 16)}),
    "03": Experiment("Tuning DP", "batch_size=1 while varying parallelism.",
                     parallelism=(1, 5, 10, 14, 20), phases={"dp": dp(1)}),
    "04": Experiment("Tuning DP", "Tune batch_size with a low error threshold.",
                     thresholds=(0.5, 1.0, 1.5), phases={"dp": dp(1, 4, 6, 8, 16)}),
    "04b": Experiment("Tuning 2F / singleton_best", "Low error thresholds for 2F and singleton_best.",
                      thresholds=(0.5, 1.0, 1.5),
                      phases={"2f": twof([1,4,6,8,16,200]),
                              "per_request": per_request([8], ["singleton_best"])
                              }),
    # ── tuning 2F ────────────────────────────────────────────────────────────
    "05": Experiment("Tuning 2F", "Tune the online 2F batch_size.",
                     phases={"2f": twof([1, 8, 50, 100, 200, 1000, 5000])}),
    "06": Experiment("2F misc", "2F at a low threshold.", thresholds=(1.0,),
                     phases={"2f": twof([8, 20, 50, 100, 400]),
                             "per_request": per_request([8], ["singleton_best"])}),
    "07": Experiment("2F misc", "Offline 2F and singleton_best against online 2F at N=5000.",
                     phases={"2f": twof([5000]),
                             "offline": offline(["offline_singleton_best", "offline_2f"])}),
    "08": Experiment("2F misc", "Large 2F batch sizes against singleton_best.",
                     phases={"2f": twof([200, 500, 1000, 5000]),
                             "per_request": per_request([8], ["singleton_best"])}),
    # ── tuning per-request strategies and swarms ─────────────────────────────
    "10": Experiment("Tuning PerRequest & Swarm",
                     "Tune batch sizes for ACO, bandit, hazard and singleton_best.",
                     parallelism=(1,),
                     phases={
                         "aco": aco([8]),
                             "per_request": per_request([1, 8, 20, 50, 100, 500, 2000])}),
    "11": Experiment("Tuning ACO", "n_ants=30 n_iter=10.", aco_params=(30, 10), parallelism=(20,),
                     phases={"aco": aco([1, 8, 20, 50])}),
    "12": Experiment("Tuning ACO", "n_ants=25 n_iter=5.", aco_params=(25, 5), parallelism=(20,),
                     phases={"aco": aco([1, 8, 20, 50])}),
    "13": Experiment("Tuning ACO", "n_ants=10 n_iter=3.", aco_params=(10, 3), parallelism=(20,),
                     phases={"aco": aco([1, 8, 20, 50])}),
    "14": Experiment("Tuning ACO", "n_ants=50 n_iter=20.", aco_params=(50, 20), parallelism=(20,),
                     phases={"aco": aco([1, 8, 20, 50])}),
    "15": Experiment("Tuning ACO", "n_ants=200 n_iter=50.", aco_params=(200, 50), parallelism=(20,),
                     phases={"aco": aco([1, 8, 20, 50])}),
    "16": Experiment("Parallelism on PerRequest & Swarm",
                     "How parallelism impacts the best tuned settings.",
                     parallelism=(1, 10, 20),
                     phases={"aco": aco([8]), "per_request": per_request([8])}),
    # ── capacity tiers: first cap = factor1 x average load, second = factor2 x ─
    "20": replace(_cap_compare((1.0, 2.0)), title="CAP1", description="Cap tiers at 1x and 2x the average load."),
    "21": replace(_cap_compare((1.5, 2.0)), title="CAP2", description="Cap tiers at 1.5x and 2x the average load."),
    "22": replace(_cap_compare((1.0, 1.5)), title="CAP3", description="Cap tiers at 1x and 1.5x the average load."),
    "23": replace(_cap_compare((1.0, 1.75)), title="CAP4", description="Cap tiers at 1x and 1.75x the average load."),
    # ── full comparison across patterns ──────────────────────────────────────
    "30": Experiment("Full compare", _COMPARE_DESC, pattern="IP", phases=_swarm_phases(), thresholds=(2.0,)),
    "30b": Experiment(
        "Full compare (DP N=1)",
        "Repeat test 30 with DP batch size 1.",
        pattern="IP",
        phases=_swarm_phases({"dp": dp(1)}),
        thresholds=(2.0,),
    ),
    "31": Experiment("Full compare", _COMPARE_DESC, pattern="PO", phases=_swarm_phases(), thresholds=(2.0,)),
    "32": Experiment("Full compare", _COMPARE_DESC, pattern="PS", phases=_swarm_phases(), thresholds=(2.0,)),
    "33": Experiment("Full compare", _COMPARE_DESC, pattern="FLAT", phases=_swarm_phases(), thresholds=(2.0,)),
    # ── planet vs profit: threshold sweep ────────────────────────────────────
    "40": Experiment("Planet v Profit", "Compare all strategies over error thresholds 0..5.",
                     thresholds=tuple(i / 2 for i in range(0, 11)), phases=_swarm_phases()),
    # ── cap tiers at the best factors, per pattern (Accurate only) ───────────
    "50": Experiment("InPhase", _FINAL_DESC, pattern="IP", flavours="A", phases=_cap_phases(with_singleton=True)),
    "51": Experiment("PhaseOpposition", _FINAL_DESC, pattern="PO", flavours="A", phases=_cap_phases()),
    "52": Experiment("PhaseShift", _FINAL_DESC, pattern="PS", flavours="A", phases=_cap_phases()),
    "53": Experiment("Flat + Sine", _FINAL_DESC, pattern="FLAT", flavours="A", phases=_cap_phases()),
    "54": Experiment("Flat + Flat", _FINAL_DESC, pattern="FLAT_FLAT", flavours="A", phases=_cap_phases()),
}


# ─── resolution and overrides ─────────────────────────────────────────────────
def get_experiment(index: str) -> Experiment:
    key = str(index)
    if key not in EXPERIMENTS and key.isdigit():
        key = key.zfill(2)
    if key not in EXPERIMENTS:
        known = ", ".join(sorted(EXPERIMENTS))
        raise KeyError(f"Unknown test {index!r}. Available: {known}")
    return EXPERIMENTS[key]


def _coerce(current: Any, text: str) -> Any:
    """Parse a --set value as a Python literal; keep bare words as strings."""
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        value = text
    if isinstance(current, tuple):
        value = tuple(value) if isinstance(value, (list, tuple)) else (value,)
    return value


def apply_overrides(experiment: Experiment, assignments: list[str]) -> Experiment:
    """Return a copy with `key=value` overrides applied.

    Keys are `Experiment` field names (`thresholds=[1.0,2.0]`, `pattern=PS`) or
    `phases.<phase>.<field>` for a phase's content
    (`phases.2f.online_batch_sizes=[100]`).
    """
    valid = {f.name for f in fields(Experiment)}
    for assignment in assignments:
        if "=" not in assignment:
            raise ValueError(f"--set expects key=value, got {assignment!r}")
        key, text = assignment.split("=", 1)
        key = key.strip()
        if key.startswith("phases."):
            parts = key.split(".", 2)
            if len(parts) != 3 or parts[1] not in PHASE_NAMES:
                raise ValueError(f"Use phases.<{'|'.join(PHASE_NAMES)}>.<field>, got {key!r}")
            phases = {name: dict(content) for name, content in experiment.phases.items()}
            phases.setdefault(parts[1], {})[parts[2]] = _coerce(None, text)
            experiment = replace(experiment, phases=phases)
        elif key in valid and key != "phases":
            experiment = replace(experiment, **{key: _coerce(getattr(experiment, key), text)})
        else:
            raise ValueError(f"Unknown setting {key!r}. Fields: {sorted(valid)}")
    return experiment
