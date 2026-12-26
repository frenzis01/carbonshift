"""Print the compact completion report for a finished emulation run."""
from __future__ import annotations

import math
import os
import time
from typing import Any


def total_run_started_at() -> float:
    """Use the launcher timestamp when available, otherwise runner entry time."""
    value = os.environ.get("CARBONSHIFT_EMULATION_START_EPOCH")
    if value is None:
        return time.time()
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError("CARBONSHIFT_EMULATION_START_EPOCH must be numeric") from exc


def print_emulation_report(
    run_id: str | None,
    total_expected: int,
    clients: list[dict[str, Any]],
    exported_files: dict[str, str] | None,
) -> None:
    """Print one short report using scheduler summaries from every client."""
    completed = 0
    strategies: set[str] = set()
    actual_cost = 0.0
    actual_baseline_cost = 0.0

    for client in clients:
        summary = client.get("summary")
        if not isinstance(summary, dict):
            continue
        overall = summary.get("overall")
        if isinstance(overall, dict):
            count = overall.get("completed")
            if isinstance(count, int) and not isinstance(count, bool):
                completed += count
            actual_cost += _metric(overall, "actual_carbon_cost", "carbon_cost")
            actual_baseline_cost += _metric(
                overall,
                "actual_baseline_carbon_cost",
                "baseline_carbon_cost",
            )
        scheduler = summary.get("scheduler")
        strategy = scheduler.get("solver_strategy") if isinstance(scheduler, dict) else None
        if isinstance(strategy, str) and strategy:
            strategies.add(strategy)

    solver = next(iter(strategies)) if len(strategies) == 1 else (
        "mixed" if strategies else "unknown"
    )
    saving = (
        (actual_baseline_cost - actual_cost) / actual_baseline_cost * 100.0
        if actual_baseline_cost > 0
        else None
    )

    print(f"Run ID: {run_id or 'unassigned'}")
    print(f"Requests completed: {completed}/{total_expected}")
    print(f"Solver: {solver}")
    print(f"Saving: {saving:.2f}%" if saving is not None and math.isfinite(saving) else "Saving: N/A")
    if exported_files is not None:
        print(f"Exported summary: {exported_files['summary_relative_path']}")
        print(f"Exported snapshot: {exported_files['snapshot_relative_path']}")


def _metric(overall: dict[str, Any], preferred: str, fallback: str) -> float:
    """Prefer measured totals, falling back to forecast totals if unavailable."""
    value = overall.get(preferred)
    if value is None:
        value = overall.get(fallback)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        return 0.0
    return float(value)
