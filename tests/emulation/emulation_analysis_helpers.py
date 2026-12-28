"""Loading, aggregation, and plotting helpers for emulation summaries.

The notebook consumes summary sidecars only. It reduces all client summaries
from one snapshot into one experiment observation, then averages observations
by ``run_id`` and the separate ``learn`` mode before presenting any metrics.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.patches import Patch

_EXPERIMENT_ID_PATTERN = re.compile(r"^(E\d{2})(?:[_-]|$)")
PLOT_PREFIX = "emulation"
PLOT_DISPLAY_WIDTH = 1200
_AVERAGE_METRICS = (
    "client_count",
    "total_requests",
    "completed",
    "failed",
    "timed_out",
    "completion_rate_pct",
    "late_rate_pct",
    "ack_latency_seconds_avg",
    "end_to_end_seconds_avg",
    "total_elapsed_seconds",
    "execution_time_sec_avg",
    "baseline_execution_time_sec_avg",
    "cumulative_executor_time_sec",
    "cumulative_baseline_executor_time_sec",
    "cumulative_accurate_shadow_time_sec",
    "actual_error_pct_avg",
    "final_global_error_avg",
    "final_error_count",
    "fallback_assigned_count",
    "final_profile_error_avg",
    "max_error_threshold",
    "confidence_avg",
    "quality_score_avg",
    "carbon_cost",
    "baseline_carbon_cost",
    "carbon_saving_pct",
    "actual_carbon_cost",
    "actual_baseline_carbon_cost",
    "actual_carbon_saving_pct",
    "solver_runs",
    "cumulative_solver_time_ms",
    "avg_solver_ms_per_batch",
    "avg_solver_ms_per_solver_input_request",
    "average_batch_size",
    "min_batch_size",
    "max_batch_size",
    "flavour_assignment_count",
    "estimated_duration_sec",
    "measured_duration_sec",
    "estimated_error_pct",
    "measured_error_pct",
    "learned_duration_sec",
    "learned_error_pct",
)
_INTEGER_AVERAGE_METRICS = frozenset({
    "client_count",
    "total_requests",
    "completed",
    "failed",
    "timed_out",
    "final_error_count",
    "fallback_assigned_count",
    "solver_runs",
    "average_batch_size",
    "min_batch_size",
    "max_batch_size",
    "flavour_assignment_count",
})


def resolve_snapshot_directory(start_path: str | Path | None = None) -> Path:
    """Find the persistent emulation snapshot directory from common CWDs."""
    start = Path(start_path or Path.cwd()).resolve()
    for directory in (start, *start.parents):
        candidates = (
            directory / "tests" / "emulation" / "snapshots",
            directory / "carbonshift" / "tests" / "emulation" / "snapshots",
            directory / "snapshots",
        )
        for candidate in candidates:
            if candidate.is_dir():
                return candidate
    return start / "tests" / "emulation" / "snapshots"


def discover_summary_files(snapshots_dir: str | Path) -> list[Path]:
    """Return paired-summary sidecars in deterministic order."""
    directory = Path(snapshots_dir)
    if not directory.is_dir():
        raise FileNotFoundError(f"Emulation snapshot directory does not exist: {directory}")
    return sorted(directory.rglob("*_summary.json"))


def summary_run_id(summary: dict[str, Any], summary_path: str | Path) -> str | None:
    """Read explicit run IDs, with an experiment-filename fallback for legacy files."""
    run_id = summary.get("run_id")
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    match = _EXPERIMENT_ID_PATTERN.match(Path(summary_path).name)
    return match.group(1) if match else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _metric_suffix(value: str) -> str:
    """Create a stable dataframe suffix for a flavour name or profile ID."""
    suffix = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return suffix or "unnamed"


def _sum_metric(overalls: list[dict[str, Any]], key: str) -> float:
    return sum(value for row in overalls if (value := _number(row.get(key))) is not None)


def _baseline_execution_time_total(clients: list[dict[str, Any]]) -> float | None:
    """Sum exact per-request baseline durations, falling back for old summaries."""
    total = 0.0
    found = False
    for client in clients:
        summary = client.get("summary")
        if not isinstance(summary, dict):
            continue
        overall = summary.get("overall")
        if not isinstance(overall, dict):
            continue

        baseline_stats = overall.get("baseline_execution_time_sec")
        exact_sum = _number(baseline_stats.get("sum")) if isinstance(baseline_stats, dict) else None
        if exact_sum is not None:
            total += exact_sum
            found = True
            continue

        # Older client summaries kept averages but not per-request sums.
        by_task_flavour = summary.get("by_task_flavour")
        if isinstance(by_task_flavour, dict):
            client_total = 0.0
            client_found = False
            for metrics in by_task_flavour.values():
                if not isinstance(metrics, dict):
                    continue
                stats = metrics.get("baseline_execution_time_sec")
                avg = _number(stats.get("avg")) if isinstance(stats, dict) else None
                completed_count = _number(metrics.get("completed"))
                if avg is not None and completed_count is not None:
                    client_total += avg * completed_count
                    client_found = True
            if client_found:
                total += client_total
                found = True
                continue

        avg = _number(baseline_stats.get("avg")) if isinstance(baseline_stats, dict) else None
        completed_count = _number(overall.get("completed"))
        if avg is not None and completed_count is not None:
            total += avg * completed_count
            found = True

    return total if found else None


def _weighted_average(
    overalls: list[dict[str, Any]],
    key: str,
    weight_key: str,
) -> float | None:
    weighted_sum = 0.0
    total_weight = 0.0
    for row in overalls:
        metric = row.get(key)
        average = metric.get("avg") if isinstance(metric, dict) else metric
        average_number = _number(average)
        weight = _number(row.get(weight_key))
        if average_number is None or weight is None or weight <= 0:
            continue
        weighted_sum += average_number * weight
        total_weight += weight
    return weighted_sum / total_weight if total_weight else None


def _saving_pct(cost: float, baseline: float) -> float | None:
    if baseline <= 0:
        return None
    return (baseline - cost) / baseline * 100.0


def _latest_scheduler(clients: list[dict[str, Any]]) -> dict[str, Any]:
    candidates = []
    for client in clients:
        client_summary = client.get("summary")
        if not isinstance(client_summary, dict):
            continue
        scheduler = client_summary.get("scheduler")
        if isinstance(scheduler, dict):
            candidates.append((str(client_summary.get("generated_at", "")), scheduler))
    return max(candidates, key=lambda item: item[0])[1] if candidates else {}


def _solver_configuration(
    clients: list[dict[str, Any]],
    summary: dict[str, Any],
) -> tuple[str | None, int | None]:
    """Read persisted run settings, falling back to client stats for older files."""
    strategy = summary.get("solver_strategy")
    batch_size = summary.get("configured_batch_size")
    if strategy is None or batch_size is None:
        settings = []
        for client in clients:
            client_summary = client.get("summary")
            scheduler = (
                client_summary.get("scheduler")
                if isinstance(client_summary, dict)
                else None
            )
            if isinstance(scheduler, dict):
                settings.append(scheduler)
        if strategy is None:
            strategies = {
                item["solver_strategy"]
                for item in settings
                if isinstance(item.get("solver_strategy"), str)
            }
            strategy = next(iter(strategies)) if len(strategies) == 1 else None
        if batch_size is None:
            batch_sizes = {
                item["configured_batch_size"]
                for item in settings
                if isinstance(item.get("configured_batch_size"), int)
                and not isinstance(item.get("configured_batch_size"), bool)
            }
            batch_size = next(iter(batch_sizes)) if len(batch_sizes) == 1 else None
    return (
        strategy.strip() if isinstance(strategy, str) and strategy.strip() else None,
        int(batch_size) if isinstance(batch_size, int) and not isinstance(batch_size, bool) else None,
    )


def aggregate_clients(
    clients: list[dict[str, Any]],
    *,
    run_id: str,
    learn: bool,
    captured_at_utc: str | None,
    solver_strategy: str | None = None,
    configured_batch_size: int | None = None,
    total_elapsed_seconds: float | None = None,
    cumulative_accurate_shadow_time_sec: float | None = None,
    threshold_position: float | None = None,
    final_global_error_avg: float | None = None,
    final_error_count: float | None = None,
    final_flavour_counts: dict[str, Any] | None = None,
    fallback_assigned_count: float | None = None,
) -> dict[str, Any]:
    """Combine all client task summaries for one emulation snapshot."""
    valid_clients = [
        client
        for client in clients
        if isinstance(client.get("summary"), dict)
        and isinstance(client["summary"].get("overall"), dict)
    ]
    if not valid_clients:
        raise ValueError(f"Summary run {run_id!r} has no client overall metrics")

    overalls = [client["summary"]["overall"] for client in valid_clients]
    total_requests = int(_sum_metric(overalls, "count"))
    completed = int(_sum_metric(overalls, "completed"))
    failed = int(_sum_metric(overalls, "failed"))
    timed_out = int(_sum_metric(overalls, "timed_out"))
    late_count = int(_sum_metric(overalls, "late_count"))
    carbon_cost = _sum_metric(overalls, "carbon_cost")
    baseline_carbon_cost = _sum_metric(overalls, "baseline_carbon_cost")
    actual_carbon_cost = _sum_metric(overalls, "actual_carbon_cost")
    actual_baseline_carbon_cost = _sum_metric(overalls, "actual_baseline_carbon_cost")
    scheduler = _latest_scheduler(valid_clients)
    solver_timing = scheduler.get("solver_timing")
    solver_timing = solver_timing if isinstance(solver_timing, dict) else {}
    cumulative_executor_time_sec = _number(
        scheduler.get("cumulative_executor_time_sec")
    )
    cumulative_baseline_executor_time_sec = _baseline_execution_time_total(valid_clients)
    # Prefer the run-level fields, then infer a unanimous config from client
    # summaries for snapshots written before run-level metadata was added.
    if solver_strategy is None or configured_batch_size is None:
        inferred_strategy, inferred_batch_size = _solver_configuration(
            valid_clients,
            {},
        )
        solver_strategy = solver_strategy or inferred_strategy
        if configured_batch_size is None:
            configured_batch_size = inferred_batch_size
    tasks = sorted({
        str(client["task"])
        for client in valid_clients
        if client.get("task") is not None
    })

    result = {
        "run_id": run_id,
        "test_id": run_id if _EXPERIMENT_ID_PATTERN.match(run_id + "_") else None,
        "learn": learn,
        "captured_at_utc": captured_at_utc,
        "tasks": ", ".join(tasks),
        "solver_strategy": solver_strategy,
        "configured_batch_size": configured_batch_size,
        "threshold_position": threshold_position,
        "total_elapsed_seconds": total_elapsed_seconds,
        "final_global_error_avg": final_global_error_avg,
        "final_error_count": final_error_count,
        "fallback_assigned_count": fallback_assigned_count,
        "client_count": len(valid_clients),
        "total_requests": total_requests,
        "completed": completed,
        "failed": failed,
        "timed_out": timed_out,
        "completion_rate_pct": completed / total_requests * 100.0 if total_requests else None,
        "late_rate_pct": late_count / total_requests * 100.0 if total_requests else None,
        "ack_latency_seconds_avg": _weighted_average(overalls, "ack_latency_seconds", "count"),
        "end_to_end_seconds_avg": _weighted_average(overalls, "end_to_end_seconds", "completed"),
        "execution_time_sec_avg": _weighted_average(overalls, "execution_time_sec", "completed"),
        "baseline_execution_time_sec_avg": _weighted_average(
            overalls, "baseline_execution_time_sec", "completed"
        ),
        "cumulative_executor_time_sec": cumulative_executor_time_sec,
        "cumulative_baseline_executor_time_sec": cumulative_baseline_executor_time_sec,
        "cumulative_accurate_shadow_time_sec": cumulative_accurate_shadow_time_sec,
        "actual_error_pct_avg": _weighted_average(overalls, "actual_error_pct_avg", "completed"),
        "confidence_avg": _weighted_average(overalls, "confidence", "completed"),
        "quality_score_avg": _weighted_average(overalls, "quality_score", "completed"),
        "carbon_cost": carbon_cost,
        "baseline_carbon_cost": baseline_carbon_cost,
        "carbon_saving_pct": _saving_pct(carbon_cost, baseline_carbon_cost),
        "actual_carbon_cost": actual_carbon_cost,
        "actual_baseline_carbon_cost": actual_baseline_carbon_cost,
        "actual_carbon_saving_pct": _saving_pct(
            actual_carbon_cost,
            actual_baseline_carbon_cost,
        ),
        "solver_runs": _number(solver_timing.get("solver_runs")),
        "cumulative_solver_time_ms": _number(solver_timing.get("cumulative_solver_time_ms")),
        "avg_solver_ms_per_batch": _number(solver_timing.get("avg_solver_ms_per_batch")),
        "avg_solver_ms_per_solver_input_request": _number(
            solver_timing.get("avg_solver_ms_per_solver_input_request")
        ),
        "average_batch_size": _number(solver_timing.get("average_batch_size")),
        "min_batch_size": _number(solver_timing.get("min_batch_size")),
        "max_batch_size": _number(solver_timing.get("max_batch_size")),
    }
    for flavour, count in (final_flavour_counts or {}).items():
        numeric_count = _number(count)
        if numeric_count is not None:
            result[f"flavour_count_{_metric_suffix(flavour)}"] = numeric_count
    return result


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read emulation summary {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("clients"), list):
        raise ValueError(f"Summary file has an unsupported shape: {path}")
    return data


def _task_observations(
    clients: list[dict[str, Any]],
    run_id: str,
    learn: bool,
    captured_at_utc: str | None,
    *,
    solver_strategy: str | None = None,
    configured_batch_size: int | None = None,
) -> list[dict[str, Any]]:
    tasks = sorted({
        str(client["task"])
        for client in clients
        if client.get("task") is not None
    })
    observations = []
    for task in tasks:
        task_clients = [client for client in clients if client.get("task") == task]
        row = aggregate_clients(
            task_clients,
            run_id=run_id,
            learn=learn,
            captured_at_utc=captured_at_utc,
            solver_strategy=solver_strategy,
            configured_batch_size=configured_batch_size,
        )
        row["task"] = task
        observations.append(row)
    return observations


def _flavour_observations(
    clients: list[dict[str, Any]],
    run_id: str,
    learn: bool,
    captured_at_utc: str | None,
) -> list[dict[str, Any]]:
    """Pair each saved flavour estimate with its measured execution results."""
    aggregates: dict[tuple[str, str | None, str], dict[str, float]] = {}
    flavour_display_names: dict[tuple[str, str | None, str], str] = {}

    for client in clients:
        task = client.get("task")
        client_summary = client.get("summary")
        if not isinstance(task, str) or not isinstance(client_summary, dict):
            continue
        scheduler = client_summary.get("scheduler")
        profile_catalog = scheduler.get("profiles") if isinstance(scheduler, dict) else None
        profile_catalog = profile_catalog if isinstance(profile_catalog, dict) else {}
        task_profiles = [
            (profile_id, profile)
            for profile_id, profile in profile_catalog.items()
            if isinstance(profile, dict) and profile.get("task_kind") == task
        ]
        profile_id, profile = task_profiles[0] if len(task_profiles) == 1 else (None, None)
        profile_flavours = profile.get("flavours") if isinstance(profile, dict) else None
        if not isinstance(profile_flavours, list):
            profile_flavours = []
        flavour_specs = {
            item["name"].casefold(): item
            for item in profile_flavours
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
        }

        groups = client_summary.get("by_task_flavour")
        if not isinstance(groups, dict):
            continue
        learned_estimates = scheduler.get("learned_estimates") if isinstance(scheduler, dict) else None
        learned_flavours = (
            (learned_estimates or {}).get(profile_id) or []
        )
        learned_specs = {
            item["name"].casefold(): item
            for item in learned_flavours
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        observed_flavours: dict[str, dict[str, Any]] = {}
        observed_flavour_names: dict[str, str] = {}
        for task_flavour, metrics in groups.items():
            if not isinstance(task_flavour, str) or not isinstance(metrics, dict):
                continue
            parts = task_flavour.split("/", 1)
            if len(parts) != 2 or parts[0].casefold() != task.casefold():
                continue
            flavour_key = parts[1].casefold()
            observed_flavours[flavour_key] = metrics
            observed_flavour_names[flavour_key] = parts[1]

        flavour_names = {
            flavour_key: item["name"]
            for flavour_key, item in flavour_specs.items()
        }
        for flavour_key, flavour_name in observed_flavour_names.items():
            flavour_names.setdefault(flavour_key, flavour_name)

        for flavour_key, flavour in flavour_names.items():
            metrics = observed_flavours.get(flavour_key, {})
            spec = flavour_specs.get(flavour_key, {})
            assignment_count = _number(metrics.get("count")) or 0.0
            completed_count = _number(metrics.get("completed")) or 0.0
            estimated_duration = _number(spec.get("duration_sec"))
            estimated_error = _number(spec.get("error"))
            estimate_weight = (
                1.0
                if estimated_duration is not None or estimated_error is not None
                else assignment_count or completed_count
            )

            if estimated_duration is None:
                estimated_duration = _number(
                    metrics.get("forecasted_execution_time_sec")
                )
            if estimated_error is None:
                estimated_error = _number(metrics.get("forecasted_error_pct"))

            measured_duration_stats = metrics.get("execution_time_sec")
            measured_duration = (
                _number(measured_duration_stats.get("avg"))
                if isinstance(measured_duration_stats, dict)
                else _number(measured_duration_stats)
            )
            measured_error = _number(metrics.get("actual_error_pct_avg"))
            measured_error_count = _number(metrics.get("actual_error_count"))
            if measured_error_count is None:
                measured_error_count = completed_count

            key = (task, profile_id, flavour_key)
            flavour_display_names[key] = flavour
            aggregate = aggregates.setdefault(key, {
                "assignment_count": 0.0,
                "estimated_duration_sum": 0.0,
                "estimated_duration_count": 0.0,
                "measured_duration_sum": 0.0,
                "measured_duration_count": 0.0,
                "estimated_error_sum": 0.0,
                "estimated_error_count": 0.0,
                "measured_error_sum": 0.0,
                "measured_error_count": 0.0,
                "learned_duration_sec": None,
                "learned_error_pct": None,
            })
            learned = learned_specs.get(flavour.casefold(), {})
            if learned:
                # Fleet-wide values, repeated by every client of the profile.
                aggregate["learned_duration_sec"] = _number(learned.get("duration_sec"))
                aggregate["learned_error_pct"] = _number(learned.get("error"))
            aggregate["assignment_count"] += assignment_count
            if estimated_duration is not None and estimate_weight > 0:
                aggregate["estimated_duration_sum"] += estimated_duration * estimate_weight
                aggregate["estimated_duration_count"] += estimate_weight
            if measured_duration is not None and completed_count > 0:
                aggregate["measured_duration_sum"] += measured_duration * completed_count
                aggregate["measured_duration_count"] += completed_count
            if estimated_error is not None and estimate_weight > 0:
                aggregate["estimated_error_sum"] += estimated_error * estimate_weight
                aggregate["estimated_error_count"] += estimate_weight
            if (
                measured_error is not None
                and measured_error_count is not None
                and measured_error_count > 0
            ):
                aggregate["measured_error_sum"] += measured_error * measured_error_count
                aggregate["measured_error_count"] += measured_error_count

    observations = []
    for key, metrics in aggregates.items():
        task, profile_id, _flavour_key = key
        row: dict[str, Any] = {
            "run_id": run_id,
            "learn": learn,
            "task": task,
            "profile_id": profile_id,
            "flavour": flavour_display_names[key],
            "captured_at_utc": captured_at_utc,
            "flavour_assignment_count": metrics["assignment_count"],
            "learned_duration_sec": metrics["learned_duration_sec"],
            "learned_error_pct": metrics["learned_error_pct"],
        }
        for field, numerator, denominator in (
            (
                "estimated_duration_sec",
                "estimated_duration_sum",
                "estimated_duration_count",
            ),
            (
                "measured_duration_sec",
                "measured_duration_sum",
                "measured_duration_count",
            ),
            ("estimated_error_pct", "estimated_error_sum", "estimated_error_count"),
            ("measured_error_pct", "measured_error_sum", "measured_error_count"),
        ):
            count = metrics[denominator]
            row[field] = metrics[numerator] / count if count > 0 else None
        observations.append(row)
    return observations


def flavour_comparison_table(observations: pd.DataFrame) -> pd.DataFrame:
    """Average flavour estimates and measurements across runs into a fixed 3x3 table."""
    task_names = {
        "text_generation": "TEXT",
        "ner": "NER",
        "question_answering": "QA",
    }
    flavour_names = {
        "accurate": "Accurate",
        "balanced": "Balanced",
        "fast": "Fast",
    }
    metrics = (
        "estimated_error_pct",
        "measured_error_pct",
        "estimated_duration_sec",
        "measured_duration_sec",
    )
    rows = pd.DataFrame(
        [
            {"Task": task_label, "Flavour": flavour_label}
            for task_label in task_names.values()
            for flavour_label in flavour_names.values()
        ]
    )
    if observations.empty:
        return rows

    data = observations.copy()
    data["Task"] = data["task"].astype(str).str.casefold().map(task_names)
    data["Flavour"] = data["flavour"].astype(str).str.casefold().map(flavour_names)
    data = data.dropna(subset=["Task", "Flavour"])
    if data.empty:
        return rows

    grouped = data.groupby(["Task", "Flavour"], sort=False)[list(metrics)].mean()
    rows = rows.set_index(["Task", "Flavour"])
    rows.loc[grouped.index, list(metrics)] = grouped
    rows = rows.reset_index()

    for duration, ratio in (
        ("estimated_duration_sec", "Estimates ratio"),
        ("measured_duration_sec", "Actual ratio"),
    ):
        accurate_duration = (
            rows.loc[rows["Flavour"] == "Accurate"]
            .set_index("Task")[duration]
        )
        denominator = rows["Task"].map(accurate_duration)
        rows[ratio] = rows[duration].div(denominator.where(denominator > 0))
        accurate_rows = rows["Flavour"] == "Accurate"
        rows.loc[accurate_rows & rows[duration].notna(), ratio] = 1.0

    return rows[[
        "Task",
        "Flavour",
        "estimated_error_pct",
        "estimated_duration_sec",
        "Estimates ratio",
        "measured_error_pct",
        "measured_duration_sec",
        "Actual ratio",
    ]]


def _profile_observations(
    final_profile_errors: Any,
    run_id: str,
    learn: bool,
    captured_at_utc: str | None,
) -> list[dict[str, Any]]:
    if not isinstance(final_profile_errors, dict):
        return []
    observations = []
    for profile_id, metrics in final_profile_errors.items():
        if not isinstance(profile_id, str) or not isinstance(metrics, dict):
            continue
        observations.append({
            "run_id": run_id,
            "learn": learn,
            "profile_id": profile_id,
            "task_kind": metrics.get("task_kind"),
            "captured_at_utc": captured_at_utc,
            "final_profile_error_avg": _number(metrics.get("error_avg")),
            "max_error_threshold": _number(metrics.get("max_error_threshold")),
        })
    return observations


def average_repeated_runs(
    observations: pd.DataFrame,
    group_columns: Iterable[str] = ("run_id",),
) -> pd.DataFrame:
    """Create one mean row per run ID and retain sample standard deviations.

    The input is private per-snapshot data; notebooks should display only this
    aggregate, never the individual observation rows.
    """
    group_columns = list(group_columns)
    if not group_columns or observations.empty:
        return pd.DataFrame()
    missing = [column for column in group_columns if column not in observations.columns]
    if missing:
        raise ValueError(f"Observations are missing grouping columns: {missing}")

    rows = []
    for key, group in observations.groupby(group_columns, sort=True, dropna=False):
        values = key if isinstance(key, tuple) else (key,)
        row = dict(zip(group_columns, values))
        row["run_count"] = int(len(group))
        for column in (
            "test_id",
            "learn",
            "tasks",
            "task",
            "flavour",
            "profile_id",
            "solver_strategy",
            "configured_batch_size",
            "threshold_position",
            "task_kind",
        ):
            if column in group:
                non_null_values = group[column].dropna().unique()
                row[column] = (
                    non_null_values[0]
                    if len(non_null_values) == 1
                    else "mixed" if len(non_null_values) > 1
                    else None
                )
        metric_columns = set(_AVERAGE_METRICS)
        metric_columns.update(
            column for column in group.columns if column.startswith("flavour_count_")
        )
        for column in metric_columns:
            if column not in group:
                continue
            numeric = pd.to_numeric(group[column], errors="coerce").dropna()
            mean = float(numeric.mean()) if not numeric.empty else None
            integer_metric = (
                column in _INTEGER_AVERAGE_METRICS
                or column.startswith("flavour_count_")
            )
            row[f"{column}_mean"] = (
                math.floor(mean + 0.5)
                if mean is not None and integer_metric
                else mean
            )
            row[f"{column}_std"] = (
                float(numeric.std(ddof=1)) if len(numeric) > 1 else None
            )
        rows.append(row)

    result = pd.DataFrame(rows)
    for column in result.columns:
        if not column.endswith("_mean"):
            continue
        metric = column.removesuffix("_mean")
        if metric in _INTEGER_AVERAGE_METRICS or metric.startswith("flavour_count_"):
            result[column] = pd.to_numeric(result[column], errors="coerce").astype("Int64")
    if "test_id" in result:
        result["_test_order"] = pd.to_numeric(
            result["test_id"].str.extract(r"(\d+)")[0],
            errors="coerce",
        )
        result = (
            result.sort_values(
                ["_test_order", "run_id", "learn"], na_position="last"
            )
            .drop(columns="_test_order")
            .reset_index(drop=True)
        )
    return result


def load_averaged_emulation_data(
    snapshots_dir: str | Path,
    *,
    minimum_repetitions: int = 1,
) -> dict[str, Any]:
    """Load summaries and return only aggregates eligible for presentation."""
    if minimum_repetitions < 1:
        raise ValueError("minimum_repetitions must be at least 1")
    summary_paths = discover_summary_files(snapshots_dir)
    if not summary_paths:
        raise FileNotFoundError(f"No emulation summary files found under {snapshots_dir}")

    run_rows: list[dict[str, Any]] = []
    task_rows: list[dict[str, Any]] = []
    flavour_rows: list[dict[str, Any]] = []
    profile_rows: list[dict[str, Any]] = []
    unassigned_count = 0
    for path in summary_paths:
        summary = _load_json(path)
        run_id = summary_run_id(summary, path)
        if run_id is None:
            unassigned_count += 1
            continue
        captured_at = summary.get("captured_at_utc")
        # Summaries created before estimate learning existed are non-learning
        # runs, so only an explicit true value is classified as learned.
        learn = summary.get("estimate_learning") is True
        final_global_error_avg = _number(summary.get("final_global_error_avg"))
        if final_global_error_avg is None:
            final_global_error_avg = _number(
                _latest_scheduler(summary["clients"]).get("global_error_avg")
            )
        final_error_count = _number(summary.get("final_error_count"))
        if final_error_count is None:
            scheduler = _latest_scheduler(summary["clients"])
            final_error_count = _number(scheduler.get("global_error_count"))
        final_flavour_counts = summary.get("final_flavour_counts")
        if not isinstance(final_flavour_counts, dict):
            final_flavour_counts = None
        solver_strategy, configured_batch_size = _solver_configuration(
            summary["clients"],
            summary,
        )
        run_rows.append(aggregate_clients(
            summary["clients"],
            run_id=run_id,
            learn=learn,
            captured_at_utc=captured_at,
            solver_strategy=solver_strategy,
            configured_batch_size=configured_batch_size,
            total_elapsed_seconds=_number(summary.get("total_elapsed_seconds")),
            cumulative_accurate_shadow_time_sec=_number(
                summary.get("cumulative_accurate_shadow_time_sec")
            ),
            threshold_position=_number(summary.get("threshold_position")),
            final_global_error_avg=final_global_error_avg,
            final_error_count=final_error_count,
            final_flavour_counts=final_flavour_counts,
            fallback_assigned_count=_number(summary.get("fallback_assigned_count")),
        ))
        task_rows.extend(_task_observations(
            summary["clients"],
            run_id,
            learn,
            captured_at,
            solver_strategy=solver_strategy,
            configured_batch_size=configured_batch_size,
        ))
        flavour_rows.extend(_flavour_observations(
            summary["clients"],
            run_id,
            learn,
            captured_at,
        ))
        profile_rows.extend(_profile_observations(
            summary.get("final_profile_errors"),
            run_id,
            learn,
            captured_at,
        ))

    run_observations = pd.DataFrame(run_rows)
    task_observations = pd.DataFrame(task_rows)
    flavour_observations = pd.DataFrame(flavour_rows)
    profile_observations = pd.DataFrame(profile_rows)
    averaged_runs = average_repeated_runs(run_observations, ("run_id", "learn"))
    averaged_tasks = average_repeated_runs(
        task_observations, ("run_id", "learn", "task")
    )
    averaged_flavours = average_repeated_runs(
        flavour_observations,
        ("run_id", "learn", "task", "profile_id", "flavour"),
    )
    averaged_profiles = average_repeated_runs(
        profile_observations,
        ("run_id", "learn", "profile_id"),
    )
    presentable_runs = averaged_runs.loc[
        averaged_runs.get("run_count", pd.Series(dtype=int)) >= minimum_repetitions
    ].reset_index(drop=True) if not averaged_runs.empty else averaged_runs
    presentable_tasks = averaged_tasks.loc[
        averaged_tasks.get("run_count", pd.Series(dtype=int)) >= minimum_repetitions
    ].reset_index(drop=True) if not averaged_tasks.empty else averaged_tasks
    presentable_flavours = averaged_flavours.loc[
        averaged_flavours.get("run_count", pd.Series(dtype=int)) >= minimum_repetitions
    ].reset_index(drop=True) if not averaged_flavours.empty else averaged_flavours
    presentable_profiles = averaged_profiles.loc[
        averaged_profiles.get("run_count", pd.Series(dtype=int)) >= minimum_repetitions
    ].reset_index(drop=True) if not averaged_profiles.empty else averaged_profiles

    return {
        "summary_file_count": len(summary_paths),
        "unassigned_summary_count": unassigned_count,
        "run_observations": run_observations,
        "task_observations": task_observations,
        "flavour_observations": flavour_observations,
        "profile_observations": profile_observations,
        "all_run_averages": averaged_runs,
        "all_task_averages": averaged_tasks,
        "averaged_runs": presentable_runs,
        "averaged_tasks": presentable_tasks,
        "all_flavour_averages": averaged_flavours,
        "averaged_flavours": presentable_flavours,
        "all_profile_averages": averaged_profiles,
        "averaged_profiles": presentable_profiles,
        "minimum_repetitions": minimum_repetitions,
    }


def metric_label(column: str) -> str:
    """Make a readable plot/table label from a summary metric column."""
    labels = {
        "carbon_saving_pct_mean": "Carbon saving (%)",
        "actual_carbon_saving_pct_mean": "Actual carbon saving (%)",
        "end_to_end_seconds_avg_mean": "Average end-to-end time (s)",
        "total_elapsed_seconds_mean": "Emulation elapsed time (s)",
        "execution_time_sec_avg_mean": "Average executor time (s)",
        "cumulative_solver_time_ms_mean": "Cumulative solver time (ms)",
        "avg_solver_ms_per_batch_mean": "Average solver time per batch (ms)",
        "avg_solver_ms_per_solver_input_request_mean": "Solver time per solver input request (ms)",
        "average_batch_size_mean": "Average solver batch size (requests)",
        "completion_rate_pct_mean": "Completion rate (%)",
        "final_global_error_avg_mean": "Final registered fleet error (%)",
        "final_error_count_mean": "Final registered request count",
        "fallback_assigned_count_mean": "Final fallback-assigned requests (mean)",
        "final_profile_error_avg_mean": "Final registered profile error (%)",
        "max_error_threshold_mean": "Profile error threshold (%)",
    }
    return labels.get(column, column.replace("_", " ").title())


_RESULT_COLUMN_LABELS = {
    "run_id": "Test",
    "solver_strategy": "Solver",
    "learn": "Learn",
    "tasks": "Tasks",
    "threshold_position": "Calibrated error quantile",
    "final_global_error_avg_mean": "Final registered overall error (%)",
    "carbon_saving_pct_mean": "Forecast carbon saving (%)",
    "actual_carbon_saving_pct_mean": "Actual carbon saving (%)",
    "carbon_saving_pct_std": "Saving SD (pp)",
    "fallback_assigned_count_mean": "Fallback-assigned requests",
    "actual_carbon_cost_mean": "Carbon cost (gCO₂)",
    "actual_baseline_carbon_cost_mean": "Baseline cost (gCO₂)",
    "cumulative_executor_time_sec_mean": "Cumulative executor time (s)",
    "cumulative_baseline_executor_time_sec_mean": "Cumulative baseline executor time (s)",
    "cumulative_solver_time_ms_mean": "Solver time (ms, cumulative)",
    "avg_solver_ms_per_batch_mean": "Solver time (ms/batch)",
    "configured_batch_size": "Configured batch size",
    "average_batch_size_mean": "Average effective solver batch size",
    "flavour_count_accurate_mean": "Accurate assignments",
    "flavour_count_balanced_mean": "Balanced assignments",
    "flavour_count_fast_mean": "Fast assignments",
    "run_count": "Repeated runs",
    "client_count_mean": "Client plans",
    "total_requests_mean": "Requests",
}
_TASK_DISPLAY_NAMES = {
    "text_generation": "TEXT",
    "ner": "NER",
    "question_answering": "QA",
}


def configure_notebook_display() -> None:
    """Apply consistent typography and table formatting without notebook boilerplate."""
    plt.rcParams.update({
        "figure.dpi": 110,
        "axes.titleweight": "bold",
        "axes.spines.top": False,
        "axes.spines.right": False,
    })
    pd.set_option("display.max_columns", None)
    pd.set_option("display.max_rows", 20)
    pd.set_option("display.float_format", "{:,.2f}".format)


def experiment_matrix_dataframe() -> pd.DataFrame:
    """Build the displayed experiment matrix from the runnable catalogue."""
    import run_emulations

    solver_names = {
        "2f": "2F",
        "2f_replan": "2F with replanning",
        "dp": "CarbonShift-DP",
        "bandit": "Bandit",
    }
    rows = []
    for experiment_id, experiment in run_emulations.EXPERIMENTS.items():
        wave_options = run_emulations._runner_options_for(experiment_id)
        if wave_options["carbon_pattern"] == "flat":
            input_pattern = "FLAT"
        elif wave_options["carbon_request_alignment"] == "phase-opposition":
            input_pattern = "PO"
        elif wave_options["carbon_request_alignment"] == "in-phase":
            input_pattern = "IP"
        else:
            input_pattern = wave_options["carbon_request_alignment"].upper()
        task_names = [
            _TASK_DISPLAY_NAMES.get(task.casefold(), task)
            for task in experiment["tasks"]
        ]
        rows.append({
            "ID": f"E{experiment_id}",
            "Tasks": ", ".join(task_names),
            # "Client plans": len(experiment["tasks"]),
            "Solver": solver_names.get(
                experiment["solver_strategy"],
                experiment["solver_strategy"],
            ),
            "Batch size": run_emulations._batch_size_for(experiment_id),
            "Threshold q": run_emulations._threshold_position_for(experiment_id, None),
            # "Seed": run_emulations._seed_for(experiment_id),
            "Input pattern": input_pattern,
            "Estimate learning": (
                "Off" if experiment.get("learn_estimates") is False else "On"
            ),
        })
    return pd.DataFrame(rows)


def experiment_matrix_view() -> pd.io.formats.style.Styler:
    """Format the current catalogue as a compact thesis-ready matrix."""
    return (
        experiment_matrix_dataframe()
        .style.format({"Threshold q": "{:.2f}"})
        .set_properties(subset=["Tasks"], **{"min-width": "100px", "white-space": "nowrap"})
        .hide(axis="index")
    )


def summary_coverage_view(
    analysis_data: dict[str, Any],
    minimum_repetitions: int,
) -> pd.io.formats.style.Styler:
    """Show how many summaries feed the averages."""
    all_run_averages = analysis_data["all_run_averages"]
    averaged_runs = analysis_data["averaged_runs"]
    coverage = pd.DataFrame([{
        "Summary files found": analysis_data["summary_file_count"],
        "Files with a run ID": len(analysis_data["run_observations"]),
        "Unassigned files (not shown)": analysis_data["unassigned_summary_count"],
        "Run IDs with enough repeats": len(averaged_runs),
        "Run IDs awaiting repeats": len(all_run_averages) - len(averaged_runs),
        "Minimum runs required": minimum_repetitions,
    }])
    return coverage.style.hide(axis="index")


def averaged_results_view(
    averaged_runs: pd.DataFrame,
    minimum_repetitions: int,
):
    """Build the selected, ordered, thesis-facing averaged-results table."""
    if averaged_runs.empty:
        from IPython.display import Markdown

        return Markdown(
            "**No repeated experiment results are ready to display.** "
            f"The notebook found no `run_id` group with at least {minimum_repetitions} "
            "summaries. Individual runs are intentionally hidden."
        )

    labels = dict(_RESULT_COLUMN_LABELS)
    flavour_columns = sorted(
        column for column in averaged_runs
        if column.startswith("flavour_count_") and column.endswith("_mean")
    )
    for column in flavour_columns:
        flavour = column.removeprefix("flavour_count_").removesuffix("_mean")
        labels.setdefault(
            column,
            f"{flavour.replace('_', ' ').title()} assignments",
        )

    display_columns = [column for column in labels if column in averaged_runs]
    results = averaged_runs[display_columns].copy()
    if "tasks" in results:
        results["tasks"] = results["tasks"].map(
            lambda tasks: ", ".join(
                _TASK_DISPLAY_NAMES.get(task.strip().casefold(), task.strip())
                for task in str(tasks).split(",")
            ) if pd.notna(tasks) else tasks
        )
    results = results.rename(columns=labels)
    cost_columns = {
        label: "{:.4f}"
        for label in (
            "Carbon cost (gCO₂)",
            "Baseline cost (gCO₂)",
        )
        if label in results
    }
    styler = results.style.format(cost_columns, precision=2, na_rep="—")
    if "Tasks" in results:
        styler = styler.set_properties(
            subset=["Tasks"],
            **{"min-width": "100px", "white-space": "nowrap"},
        )
    return styler.hide(axis="index")


def flavour_comparison_view(observations: pd.DataFrame):
    """Format the fixed task/flavour comparison table for the notebook."""
    table = flavour_comparison_table(observations).copy()
    table["estimated_duration_sec"] *= 1000
    table["measured_duration_sec"] *= 1000
    return (
        table.rename(columns={
            "estimated_error_pct": "Estimated error (%)",
            "estimated_duration_sec": "Estimated duration (ms)",
            "measured_error_pct": "Measured error (%)",
            "measured_duration_sec": "Measured duration (ms)",
        })
        .style.format(precision=2, na_rep="—")
        .hide(axis="index")
    )


def display_comparison_plots(
    averaged_runs: pd.DataFrame,
    output_dir: str | Path,
    *,
    file_prefix: str | None = None,
    display_width: int | None = None,
    group_spacing: float = 1.0,
) -> None:
    """Save each comparison plot and display saved PNGs two per notebook row."""
    from base64 import b64encode
    from html import escape
    from IPython.display import HTML, display

    if averaged_runs.empty or "run_id" not in averaged_runs:
        return
    file_prefix = file_prefix or PLOT_PREFIX
    display_width = display_width or PLOT_DISPLAY_WIDTH
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    groups = (
        ("Text-generation Solver comparison", averaged_runs["run_id"].str.startswith("E0")),
        ("Named Entity Recognition Solver comparison", averaged_runs["run_id"].str.startswith("E1")),
        ("Question Answering Solver comparison", averaged_runs["run_id"].str.startswith("E2")),
        ("Multiclient Solver comparison", averaged_runs["run_id"].str.startswith("E3")),
        ("Varying Threshold In-Phase", averaged_runs["run_id"].str.startswith("E5")),
        ("Varying Threshold Phase-Opposition", averaged_runs["run_id"].str.startswith("E6")),
        ("Varying Threshold Flat Carbon Intensity", averaged_runs["run_id"].str.startswith("E7")),
    )
    saved: list[tuple[str, Path, str]] = []
    for title, selected in groups:
        group = averaged_runs.loc[selected.fillna(False)]
        if group.empty:
            continue
        figure = plot_emulation_comparison(
            group,
            title=title,
            group_spacing=group_spacing,
        )
        safe_title = "_".join(title.casefold().split())
        file_path = output_path / f"{file_prefix}_{safe_title}.png"
        try:
            figure.savefig(file_path, format="png", dpi=figure.dpi, bbox_inches="tight")
        finally:
            plt.close(figure)
        saved.append((
            title,
            file_path,
            b64encode(file_path.read_bytes()).decode("ascii"),
        ))

    for row_start in range(0, len(saved), 2):
        figures = "".join(
            f"<img src='data:image/png;base64,{image_data}' "
            f"style='display:block;width:100%;max-width:{display_width // 2}px;height:auto'></figure>"
            for title, _file_path, image_data in saved[row_start:row_start + 2]
        )
        display(HTML(
            "<div style='display:grid;grid-template-columns:repeat(2,minmax(0,1fr));"
            f"gap:16px;align-items:start'>{figures}</div>"
        ))


_SOLVER_ALIASES = {
    "2f": "2F",
    "2f_replan": "2F_REP",
    "dp": "DP",
    "bandit": "Bandit",
}
_TASK_ALIASES = {
    "text_generation": "TEXT",
    "question_answering": "QA",
    "ner": "NER",
}


def _comparison_label_details(row: pd.Series) -> dict[str, str]:
    run_id = row.get("run_id")
    solver = row.get("solver_strategy")
    tasks = row.get("tasks")
    quantile = _number(row.get("threshold_position"))
    solver_text = str(solver) if pd.notna(solver) else "solver unknown"
    solver_text = _SOLVER_ALIASES.get(solver_text.casefold(), solver_text)
    tasks_text = (
        ", ".join(
            _TASK_ALIASES.get(task.strip().casefold(), task.strip())
            for task in str(tasks).split(",")
        )
        if pd.notna(tasks)
        else "tasks unknown"
    )
    run_text = str(run_id) if pd.notna(run_id) else "unknown"
    quantile_text = f"q={quantile:g}" if quantile is not None else "q=unknown"
    label_parts = [run_text, solver_text, tasks_text, quantile_text]
    learn = row.get("learn", False)
    if "learn" in row.index and pd.notna(learn) and not bool(learn):
        label_parts.append("learn OFF")
    return {
        "run_id": run_text,
        "solver": solver_text,
        "tasks": tasks_text,
        "threshold": quantile_text,
        "label": "\n".join(label_parts),
    }


def comparison_dataframe(averaged_runs: pd.DataFrame) -> pd.DataFrame:
    """Return the plotted metrics and exact x-axis label in readable columns."""
    rows = []
    for _, row in averaged_runs.reset_index(drop=True).iterrows():
        details = _comparison_label_details(row)
        solver_ms = _number(row.get("cumulative_solver_time_ms_mean"))
        solver_time = None
        if solver_ms is not None:
            solver_time = (
                f"{solver_ms / 1000.0:.2f} s"
                if str(row.get("solver_strategy", "")).casefold() == "dp"
                else f"{solver_ms:.1f} ms"
            )
        rows.append({
            "X-axis label": details["label"],
            "Run ID": details["run_id"],
            "Tasks": details["tasks"],
            "Solver": details["solver"],
            "Learning": "ON" if bool(row.get("learn", False)) else "OFF",
            "Threshold q": _number(row.get("threshold_position")),
            "Final error (%)": _number(row.get("final_global_error_avg_mean")),
            "Forecast saving (%)": _number(row.get("carbon_saving_pct_mean")),
            "Actual saving (%)": _number(row.get("actual_carbon_saving_pct_mean")),
            "Solver time": solver_time,
            "Executor time (s)": _number(row.get("cumulative_executor_time_sec_mean")),
            "Elapsed time (s)": _number(row.get("total_elapsed_seconds_mean")),
            "Batch size": row.get("configured_batch_size"),
        })
    return pd.DataFrame(rows, columns=[
        "X-axis label",
        "Run ID",
        "Tasks",
        "Solver",
        "Learning",
        "Threshold q",
        "Final error (%)",
        "Forecast saving (%)",
        "Actual saving (%)",
        "Solver time",
        "Executor time (s)",
        "Elapsed time (s)",
        "Batch size",
    ])


def plot_emulation_comparison(
    averaged_runs: pd.DataFrame,
    title: str = "Emulation Comparison",
    group_spacing: float = 1.25,
) -> plt.Figure:
    """Plot grouped bars; raise `group_spacing` to separate test groups further."""
    if averaged_runs.empty:
        raise ValueError("No experiment IDs have enough repeated runs to plot")
    if not math.isfinite(group_spacing) or group_spacing <= 0:
        raise ValueError("group_spacing must be finite and greater than zero")

    metrics = (
        ("actual_carbon_saving_pct", "Actual carbon saving (%)", "%", "#2E7D32"),
        ("carbon_saving_pct", "Forecast carbon saving (%)", "%", "#A5D6A7"),
        (
            "cumulative_solver_time_ms",
            "Cumulative solver time (DP in s; others in ms)",
            "solver",
            "#1976D2",
        ),
        ("cumulative_executor_time_sec", "Cumulative executor time (s)", "s", "#8B008B"),
        # ("total_elapsed_seconds", "Total elapsed time (s)", "s", "#4527A0"),
        ("final_global_error_avg", "Final error (%)", "%", "#C62828"),
    )
    data = averaged_runs.reset_index(drop=True)
    labels = [_comparison_label_details(row)["label"] for _, row in data.iterrows()]

    solver_values_ms = pd.to_numeric(
        data["cumulative_solver_time_ms_mean"], errors="coerce"
    )
    solver_strategy = data.get(
        "solver_strategy",
        pd.Series("", index=data.index),
    ).fillna("").astype(str).str.casefold()
    dp_solver = solver_strategy == "dp"
    executor_values_sec = pd.to_numeric(
        data["cumulative_executor_time_sec_mean"], errors="coerce"
    )
    elapsed_values_sec = pd.to_numeric(
        data["total_elapsed_seconds_mean"], errors="coerce"
    )
    seconds_values = pd.concat([
        executor_values_sec,
        elapsed_values_sec,
        solver_values_ms[dp_solver] / 1000.0,
    ]).dropna()
    seconds_scale = float(seconds_values.abs().max()) if not seconds_values.empty else 1.0
    if seconds_scale == 0:
        seconds_scale = 1.0
    non_dp_solver_values = solver_values_ms[~dp_solver].dropna()
    non_dp_solver_scale = (
        float(non_dp_solver_values.abs().max())
        if not non_dp_solver_values.empty
        else 1.0
    )
    if non_dp_solver_scale == 0:
        non_dp_solver_scale = 1.0

    figure_height = max(11.0, 8.0 + max(map(len, labels), default=0) * 0.05)
    fig, ax = plt.subplots(
        figsize=(max(15.0, len(data) * group_spacing * 1.25), figure_height),
        dpi=180,
    )
    group_positions = [index * group_spacing for index in range(len(data))]
    bar_width = 0.11
    group_span = 0.13
    plotted_values: list[pd.Series] = []
    legend_handles = []

    for metric_index, (metric, description, unit, color) in enumerate(metrics):
        hatched = metric == "carbon_saving_pct"
        # One hatch symbol leaves wide green lanes between the white strokes.
        hatch = "/" if hatched else None
        hatch_linewidth = 6.0
        bar_edgecolor = "#FFFFFF" if hatched else color
        bar_linewidth = 0.6 if hatched else 0.0
        legend_handle = Patch(
            facecolor=color,
            edgecolor=bar_edgecolor,
            linewidth=bar_linewidth,
            hatch=hatch,
            label=description,
        )
        if hatched:
            legend_handle.set_hatch_linewidth(hatch_linewidth)
        legend_handles.append(legend_handle)
        mean_column = f"{metric}_mean"
        std_column = f"{metric}_std"
        if mean_column not in data:
            raise ValueError(f"Metric {metric!r} is not present in averaged results")
        values = pd.to_numeric(data[mean_column], errors="coerce")
        valid = values.notna()
        non_null_values = values[valid]
        if non_null_values.empty:
            continue
        errors = (
            pd.to_numeric(data[std_column], errors="coerce").fillna(0.0)
            if std_column in data
            else pd.Series(0.0, index=data.index)
        )
        if metric == "cumulative_solver_time_ms":
            dp_values = dp_solver & valid
            other_values = ~dp_solver & valid
            scaled_values = pd.Series(float("nan"), index=data.index)
            scaled_errors = pd.Series(0.0, index=data.index)
            scaled_values.loc[dp_values] = (
                values[dp_values] / 1000.0 / seconds_scale * 100.0
            )
            scaled_errors.loc[dp_values] = (
                errors[dp_values] / 1000.0 / seconds_scale * 100.0
            )
            scaled_values.loc[other_values] = (
                values[other_values] / non_dp_solver_scale * 100.0
            )
            scaled_errors.loc[other_values] = (
                errors[other_values] / non_dp_solver_scale * 100.0
            )
        elif metric in {"cumulative_executor_time_sec", "total_elapsed_seconds"}:
            scaled_values = values / seconds_scale * 100.0
            scaled_errors = errors / seconds_scale * 100.0
        else:
            scale = float(non_null_values.abs().max())
            if scale == 0:
                scale = 1.0
            scaled_values = values / scale * 100.0
            scaled_errors = errors / scale * 100.0
        offset = (metric_index - (len(metrics) - 1) / 2) * group_span
        positions = [
            position + offset
            for position, include in zip(group_positions, valid)
            if include
        ]
        scaled = scaled_values[valid]
        scaled_errors = scaled_errors[valid]
        bars = ax.bar(
            positions,
            scaled,
            width=bar_width,
            yerr=scaled_errors,
            capsize=0,
            error_kw={"ecolor": color, "elinewidth": 0.7},
            color=color,
            edgecolor=bar_edgecolor,
            linewidth=bar_linewidth,
            hatch=hatch,
        )
        if hatched:
            for bar in bars:
                bar.set_hatch_linewidth(hatch_linewidth)
        plotted_values.extend((scaled - scaled_errors, scaled + scaled_errors))
        for index, position, value, error in zip(
            values[valid].index, positions, values[valid], scaled_errors
        ):
            if metric == "cumulative_solver_time_ms" and dp_solver.loc[index]:
                unit_text = f"{value / 1000.0:.2f} s"
            elif unit == "%":
                unit_text = f"{value:.1f}%"
            elif unit == "solver":
                unit_text = f"{value:.1f} ms"
            else:
                unit_text = f"{value:.1f} {unit}"
            top = scaled_values.loc[index] + error
            bottom = scaled_values.loc[index] - error
            ax.annotate(
                unit_text,
                (position, top if value >= 0 else bottom),
                xytext=(0, 8 if value >= 0 else -8),
                textcoords="offset points",
                ha="center",
                va="bottom" if value >= 0 else "top",
                rotation=90,
                fontsize=15,
                annotation_clip=False,
            )

    bounds = pd.concat(plotted_values) if plotted_values else pd.Series([0.0])
    lower = min(0.0, float(bounds.min())) - 8.0
    upper = max(100.0, float(bounds.max())) + 20.0
    ax.set_ylim(lower, upper)
    ax.set_xlim(group_positions[0] - 0.6, group_positions[-1] + 0.6)
    ax.set_xticks(group_positions, labels, rotation=0, ha="center", fontsize=15)
    ax.set_ylabel(
        "Relative height (seconds share a scale; non-DP solver milliseconds use a separate scale)"
    )
    # ax.set_xlabel("Test details (one field per line)")
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    ax.legend(
        handles=legend_handles,
        loc="upper center",
        bbox_to_anchor=(0.5, 1.11),
        ncol=3,
        frameon=False,
        fontsize=15,
    )
    fig.suptitle(
        title,
        weight="bold",
        fontsize=20,
        y=0.995,
    )
    fig.subplots_adjust(left=0.08, right=0.99, top=0.90, bottom=0.22)
    return fig


__all__ = [
    "average_repeated_runs",
    "display_comparison_plots",
    "averaged_results_view",
    "configure_notebook_display",
    "flavour_comparison_table",
    "flavour_comparison_view",
    "experiment_matrix_dataframe",
    "experiment_matrix_view",
    "comparison_dataframe",
    "discover_summary_files",
    "load_averaged_emulation_data",
    "metric_label",
    "plot_emulation_comparison",
    "PLOT_DISPLAY_WIDTH",
    "PLOT_PREFIX",
    "resolve_snapshot_directory",
    "summary_coverage_view",
    "summary_run_id",
]
