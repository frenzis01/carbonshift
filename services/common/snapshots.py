"""Versioned, paired snapshot persistence shared by emulation and visualizer."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

SNAPSHOT_FORMAT_VERSION = 1
# New snapshots use short IDs, while readers continue accepting full UUIDs
# already present in saved snapshot directories.
_SNAPSHOT_ID_PATTERN = re.compile(r"(?:[0-9a-f]{6}|[0-9a-f]{32})\Z")
_SNAPSHOT_TIMEZONE = ZoneInfo("Europe/Rome")


class SnapshotError(Exception):
    """Raised when a snapshot cannot be captured, read, or validated."""


def default_snapshot_directory() -> Path:
    """Resolve the shared snapshot directory from the service environment."""
    configured_directory = os.environ.get("SNAPSHOTS_DIR")
    if configured_directory:
        return Path(configured_directory)
    return Path(__file__).resolve().parents[2] / "tests" / "emulation" / "snapshots"


def collect_dashboard_views(
    fetch_view: Callable[[str | None], dict[str, Any]],
) -> dict[str, Any]:
    """Capture the all-profile view and every active profile's filtered view."""
    all_profiles_view = fetch_view(None)
    if not isinstance(all_profiles_view, dict):
        raise SnapshotError("the dashboard all-profile response must be a JSON object")

    profile_catalog = all_profiles_view.get(
        "profile_catalog",
        all_profiles_view.get("active_profiles", []),
    )
    if not profile_catalog:
        profile_catalog = all_profiles_view.get("active_profiles", [])
    if not isinstance(profile_catalog, list):
        raise SnapshotError("the dashboard profile_catalog field must be a list")

    profile_views: dict[str, dict[str, Any]] = {}
    for profile in profile_catalog:
        if not isinstance(profile, dict):
            raise SnapshotError("each active QoS profile must be a JSON object")
        profile_id = profile.get("profile_id")
        if not isinstance(profile_id, str) or not profile_id:
            raise SnapshotError("each active QoS profile must have a non-empty profile_id")
        if profile_id not in profile_views:
            view = fetch_view(profile_id)
            if not isinstance(view, dict):
                raise SnapshotError(
                    f"the dashboard response for QoS profile {profile_id!r} must be a JSON object"
                )
            profile_views[profile_id] = view

    return {"all": all_profiles_view, "by_profile": profile_views}


def fetch_dashboard_views(visualizer_url: str, timeout: float = 30.0) -> dict[str, Any]:
    """Fetch dashboard views from the visualizer for an emulation export."""
    base_url = visualizer_url.rstrip("/")

    def fetch_view(profile_id: str | None) -> dict[str, Any]:
        params = {"qos_profile_id": profile_id} if profile_id else None
        try:
            response = requests.get(
                f"{base_url}/api/data",
                params=params,
                timeout=timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            profile_context = f" for profile {profile_id!r}" if profile_id else ""
            raise SnapshotError(
                f"could not capture visualizer dashboard data{profile_context}: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise SnapshotError("the visualizer dashboard response must be a JSON object")
        return payload

    return collect_dashboard_views(fetch_view)


def export_emulation_snapshot(
    snapshots_dir: Path,
    visualizer_url: str,
    clients: list[dict[str, Any]],
    label: str | None = None,
    run_id: str | None = None,
    seed: int | None = None,
    total_elapsed_seconds: float | None = None,
    total_run_elapsed_seconds: float | None = None,
    threshold_position: float | None = None,
) -> dict[str, str]:
    """Capture dashboard views and persist them with labelled client summaries."""
    views = fetch_dashboard_views(visualizer_url)
    solver_strategy, configured_batch_size = _scheduler_configuration_from_clients(clients)
    (
        final_global_error_avg,
        final_error_count,
        fallback_assigned_count,
        cumulative_executor_time_sec,
    ) = (
        _final_scheduler_metrics_from_clients(clients)
    )
    return write_snapshot(
        snapshots_dir=snapshots_dir,
        views=views,
        clients=clients,
        label=label,
        source="emulation",
        run_id=run_id,
        seed=seed,
        solver_strategy=solver_strategy,
        configured_batch_size=configured_batch_size,
        total_elapsed_seconds=total_elapsed_seconds,
        total_run_elapsed_seconds=total_run_elapsed_seconds,
        cumulative_executor_time_sec=cumulative_executor_time_sec,
        threshold_position=threshold_position,
        final_global_error_avg=final_global_error_avg,
        final_error_count=final_error_count,
        final_profile_errors=_final_profile_errors(views),
        final_flavour_counts=_final_flavour_counts(views),
        fallback_assigned_count=fallback_assigned_count,
        estimate_learning=_estimate_learning_from_clients(clients),
    )


def _estimate_learning_from_clients(clients: list[dict[str, Any]]) -> bool | None:
    """Whether the shared scheduler reports that it was learning estimates."""
    for client in clients:
        summary = client.get("summary")
        scheduler = summary.get("scheduler") if isinstance(summary, dict) else None
        if isinstance(scheduler, dict) and isinstance(scheduler.get("estimate_learning"), bool):
            return scheduler["estimate_learning"]
    return None


def _scheduler_configuration_from_clients(
    clients: list[dict[str, Any]],
) -> tuple[str | None, int | None]:
    """Extract one consistent scheduler configuration from client summaries."""
    strategies: set[str] = set()
    batch_sizes: set[int] = set()
    for client in clients:
        summary = client.get("summary")
        scheduler = summary.get("scheduler") if isinstance(summary, dict) else None
        if not isinstance(scheduler, dict):
            continue
        strategy = scheduler.get("solver_strategy")
        batch_size = scheduler.get("configured_batch_size")
        if isinstance(strategy, str) and strategy:
            strategies.add(strategy)
        if isinstance(batch_size, int) and not isinstance(batch_size, bool):
            batch_sizes.add(batch_size)
    if len(strategies) > 1 or len(batch_sizes) > 1:
        raise SnapshotError(
            "client summaries disagree on the active solver strategy or configured batch size"
        )
    return (
        next(iter(strategies)) if strategies else None,
        next(iter(batch_sizes)) if batch_sizes else None,
    )


def _final_scheduler_metrics_from_clients(
    clients: list[dict[str, Any]],
) -> tuple[float | None, int | None, int | None, float | None]:
    """Read final fleet metrics from the latest shared scheduler snapshot."""
    candidates = []
    for client in clients:
        summary = client.get("summary")
        if not isinstance(summary, dict):
            continue
        scheduler = summary.get("scheduler")
        if isinstance(scheduler, dict):
            candidates.append((str(summary.get("generated_at", "")), scheduler))
    if not candidates:
        return None, None, None, None

    scheduler = max(candidates, key=lambda item: item[0])[1]
    error_avg = scheduler.get("global_error_avg")
    error_count = scheduler.get("global_error_count")
    fallback_count = scheduler.get("fallback_assigned_count")
    executor_time = scheduler.get("cumulative_executor_time_sec")
    if executor_time is not None and (
        isinstance(executor_time, bool)
        or not isinstance(executor_time, (int, float))
        or not math.isfinite(executor_time)
        or executor_time < 0
    ):
        raise SnapshotError(
            "scheduler cumulative_executor_time_sec must be finite and non-negative"
        )
    return (
        error_avg if isinstance(error_avg, (int, float)) and not isinstance(error_avg, bool) else None,
        error_count if isinstance(error_count, int) and not isinstance(error_count, bool) else None,
        fallback_count
        if isinstance(fallback_count, int) and not isinstance(fallback_count, bool)
        else None,
        float(executor_time) if executor_time is not None else None,
    )


def _final_profile_errors(views: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Capture final registered error and threshold for every profile view."""
    profile_catalog = views["all"].get("profile_catalog", [])
    task_kinds = {
        profile["profile_id"]: profile.get("task_kind")
        for profile in profile_catalog
        if isinstance(profile, dict) and isinstance(profile.get("profile_id"), str)
    }
    errors: dict[str, dict[str, Any]] = {}
    for profile_id, view in views["by_profile"].items():
        indicators = view.get("indicators")
        if not isinstance(indicators, dict):
            raise SnapshotError(f"dashboard profile {profile_id!r} has no indicators object")
        errors[profile_id] = {
            "task_kind": task_kinds.get(profile_id),
            "error_avg": indicators.get("profile_error_avg"),
            "max_error_threshold": indicators.get("max_error_threshold"),
        }
    return errors


def _final_flavour_counts(views: dict[str, Any]) -> dict[str, int]:
    """Sum final assignment-chart counts across slots and all QoS profiles."""
    plot = views["all"].get("assignment_plot")
    if not isinstance(plot, dict):
        raise SnapshotError("dashboard all-profile view has no assignment plot")
    flavours = plot.get("flavours")
    counts_by_slot = plot.get("flavour_counts")
    if (
        not isinstance(flavours, list)
        or not all(isinstance(flavour, str) and flavour for flavour in flavours)
        or not isinstance(counts_by_slot, list)
        or len(flavours) != len(counts_by_slot)
    ):
        raise SnapshotError("dashboard assignment plot has invalid flavour counts")

    counts: dict[str, int] = {}
    for flavour, slot_counts in zip(flavours, counts_by_slot):
        if (
            not isinstance(slot_counts, list)
            or any(
                not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
                for count in slot_counts
            )
        ):
            raise SnapshotError(f"dashboard counts for flavour {flavour!r} are invalid")
        counts[flavour] = counts.get(flavour, 0) + sum(slot_counts)
    return counts


def _accurate_shadow_time_sec(clients: list[dict[str, Any]]) -> float | None:
    """Time spent in the Accurate shadow runs of non-Accurate requests.

    The scheduler's cumulative executor time only counts assigned flavours, but
    the executor also runs Accurate on every other request to measure its
    baseline, and reports that duration as `baseline_execution_time_sec`.
    Each client summarizes only its own requests, so the clients add up.
    """
    totals = [
        stats["baseline_execution_time_sec"]["avg"] * stats["completed"]
        for client in clients
        if isinstance(client.get("summary"), dict)
        for task_flavour, stats in client["summary"].get("by_task_flavour", {}).items()
        if not task_flavour.lower().endswith("/accurate")
        and (stats.get("baseline_execution_time_sec") or {}).get("avg") is not None
    ]
    if totals:
        return sum(totals)
    # A run that used only Accurate made no shadow runs, which is a known zero.
    return 0.0 if any(isinstance(client.get("summary"), dict) for client in clients) else None


def write_snapshot(
    snapshots_dir: Path,
    views: dict[str, Any],
    clients: list[dict[str, Any]],
    label: str | None = None,
    source: str = "visualizer",
    source_snapshot_id: str | None = None,
    run_id: str | None = None,
    seed: int | None = None,
    solver_strategy: str | None = None,
    configured_batch_size: int | None = None,
    total_elapsed_seconds: float | None = None,
    total_run_elapsed_seconds: float | None = None,
    cumulative_executor_time_sec: float | None = None,
    threshold_position: float | None = None,
    final_global_error_avg: float | None = None,
    final_error_count: int | None = None,
    final_profile_errors: dict[str, dict[str, Any]] | None = None,
    final_flavour_counts: dict[str, int] | None = None,
    fallback_assigned_count: int | None = None,
    estimate_learning: bool | None = None,
) -> dict[str, str]:
    """Atomically publish a labelled pair with Rome-local paths and UTC metadata.

    Labels lead the filenames so experiment identifiers such as ``E10`` are
    easy to scan in a directory listing; the short ID still makes each pair
    unique, while snapshot documents retain their full UTC capture timestamp.
    """
    _validate_views(views)
    if not isinstance(clients, list) or any(not isinstance(client, dict) for client in clients):
        raise SnapshotError("snapshot client summaries must be a list of JSON objects")
    if source_snapshot_id is not None and not _SNAPSHOT_ID_PATTERN.fullmatch(source_snapshot_id):
        raise SnapshotError("source_snapshot_id must be a 6- or 32-character lowercase hexadecimal ID")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise SnapshotError("run_id must be a non-empty string when provided")
    if seed is not None and (
        not isinstance(seed, int) or isinstance(seed, bool) or seed < 0
    ):
        raise SnapshotError("seed must be a non-negative integer when provided")
    if solver_strategy is not None and (
        not isinstance(solver_strategy, str) or not solver_strategy.strip()
    ):
        raise SnapshotError("solver_strategy must be a non-empty string when provided")
    if configured_batch_size is not None and (
        not isinstance(configured_batch_size, int)
        or isinstance(configured_batch_size, bool)
        or configured_batch_size < 1
    ):
        raise SnapshotError("configured_batch_size must be a positive integer when provided")
    if total_elapsed_seconds is not None and (
        isinstance(total_elapsed_seconds, bool)
        or not isinstance(total_elapsed_seconds, (int, float))
        or not math.isfinite(total_elapsed_seconds)
        or total_elapsed_seconds < 0
    ):
        raise SnapshotError("total_elapsed_seconds must be a finite non-negative number when provided")
    if total_run_elapsed_seconds is not None and (
        isinstance(total_run_elapsed_seconds, bool)
        or not isinstance(total_run_elapsed_seconds, (int, float))
        or not math.isfinite(total_run_elapsed_seconds)
        or total_run_elapsed_seconds < 0
    ):
        raise SnapshotError(
            "total_run_elapsed_seconds must be a finite non-negative number when provided"
        )
    if cumulative_executor_time_sec is not None and (
        isinstance(cumulative_executor_time_sec, bool)
        or not isinstance(cumulative_executor_time_sec, (int, float))
        or not math.isfinite(cumulative_executor_time_sec)
        or cumulative_executor_time_sec < 0
    ):
        raise SnapshotError(
            "cumulative_executor_time_sec must be finite and non-negative when provided"
        )
    if threshold_position is not None and (
        isinstance(threshold_position, bool)
        or not isinstance(threshold_position, (int, float))
        or not math.isfinite(threshold_position)
        or not 0.0 <= threshold_position <= 1.0
    ):
        raise SnapshotError("threshold_position must be between 0 and 1 when provided")
    if final_global_error_avg is not None and (
        isinstance(final_global_error_avg, bool)
        or not isinstance(final_global_error_avg, (int, float))
        or not math.isfinite(final_global_error_avg)
    ):
        raise SnapshotError("final_global_error_avg must be finite when provided")
    for field_name, count in (
        ("final_error_count", final_error_count),
        ("fallback_assigned_count", fallback_assigned_count),
    ):
        if count is not None and (
            not isinstance(count, int) or isinstance(count, bool) or count < 0
        ):
            raise SnapshotError(f"{field_name} must be a non-negative integer when provided")
    if final_flavour_counts is not None and any(
        not isinstance(flavour, str)
        or not flavour
        or not isinstance(count, int)
        or isinstance(count, bool)
        or count < 0
        for flavour, count in final_flavour_counts.items()
    ):
        raise SnapshotError("final_flavour_counts must map flavour names to non-negative integers")

    captured_at = datetime.now(timezone.utc)
    captured_at_text = captured_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
    local_captured_at = captured_at.astimezone(_SNAPSHOT_TIMEZONE)
    snapshot_id = uuid.uuid4().hex[:6]
    date_directory = snapshots_dir / local_captured_at.strftime("%Y%m%d")
    safe_label = _filename_label(label)
    seed_tag = f"_seed{seed}" if seed is not None else ""
    stem = f"{safe_label}{seed_tag}_{local_captured_at.strftime('%H%M_%S')}_{snapshot_id}"
    snapshot_path = date_directory / f"{stem}_snapshot.json"
    summary_path = date_directory / f"{stem}_summary.json"
    output_owner = _snapshot_output_owner()

    snapshot_document: dict[str, Any] = {
        "format_version": SNAPSHOT_FORMAT_VERSION,
        "snapshot_id": snapshot_id,
        "captured_at_utc": captured_at_text,
        "label": label.strip() if isinstance(label, str) and label.strip() else None,
        "source": source,
        "views": views,
    }
    if total_elapsed_seconds is not None:
        snapshot_document["total_elapsed_seconds"] = total_elapsed_seconds
    if total_run_elapsed_seconds is not None:
        snapshot_document["total_run_elapsed_seconds"] = total_run_elapsed_seconds
    if source_snapshot_id is not None:
        snapshot_document["source_snapshot_id"] = source_snapshot_id
    summary_document = {
        "format_version": SNAPSHOT_FORMAT_VERSION,
        "snapshot_id": snapshot_id,
        "captured_at_utc": captured_at_text,
        "source": source,
        "clients": clients,
    }
    if run_id is not None:
        summary_document["run_id"] = run_id.strip()
    if seed is not None:
        snapshot_document["seed"] = seed
        summary_document["seed"] = seed
    if solver_strategy is not None:
        summary_document["solver_strategy"] = solver_strategy.strip()
    if configured_batch_size is not None:
        summary_document["configured_batch_size"] = configured_batch_size
    if total_elapsed_seconds is not None:
        summary_document["total_elapsed_seconds"] = total_elapsed_seconds
    if total_run_elapsed_seconds is not None:
        summary_document["total_run_elapsed_seconds"] = total_run_elapsed_seconds
    if cumulative_executor_time_sec is not None:
        summary_document["cumulative_executor_time_sec"] = cumulative_executor_time_sec
    shadow_time_sec = _accurate_shadow_time_sec(clients)
    if shadow_time_sec is not None:
        summary_document["cumulative_accurate_shadow_time_sec"] = shadow_time_sec
    if threshold_position is not None:
        summary_document["threshold_position"] = threshold_position
    if final_global_error_avg is not None:
        summary_document["final_global_error_avg"] = final_global_error_avg
    if final_error_count is not None:
        summary_document["final_error_count"] = final_error_count
    if final_profile_errors is not None:
        summary_document["final_profile_errors"] = final_profile_errors
    if final_flavour_counts is not None:
        summary_document["final_flavour_counts"] = final_flavour_counts
    if fallback_assigned_count is not None:
        summary_document["fallback_assigned_count"] = fallback_assigned_count
    if estimate_learning is not None:
        summary_document["estimate_learning"] = estimate_learning

    date_directory.mkdir(parents=True, exist_ok=True)
    if output_owner is not None:
        _set_snapshot_owner(date_directory, output_owner, 0o755)
    temporary_files: list[Path] = []
    try:
        summary_temporary = _write_temporary_json(
            summary_path, summary_document, output_owner
        )
        temporary_files.append(summary_temporary)
        snapshot_temporary = _write_temporary_json(
            snapshot_path, snapshot_document, output_owner
        )
        temporary_files.append(snapshot_temporary)
        os.replace(summary_temporary, summary_path)
        temporary_files.remove(summary_temporary)
        os.replace(snapshot_temporary, snapshot_path)
        temporary_files.remove(snapshot_temporary)
    finally:
        for temporary_path in temporary_files:
            temporary_path.unlink(missing_ok=True)

    return {
        "snapshot_id": snapshot_id,
        "captured_at_utc": captured_at_text,
        "label": snapshot_document["label"] or "",
        "source": source,
        "snapshot_filename": snapshot_path.name,
        "summary_filename": summary_path.name,
        "snapshot_relative_path": f"{date_directory.name}/{snapshot_path.name}",
        "summary_relative_path": f"{date_directory.name}/{summary_path.name}",
    }


def list_snapshots(snapshots_dir: Path) -> list[dict[str, Any]]:
    """Return only valid snapshots with a matching, valid summary sidecar."""
    if not snapshots_dir.exists():
        return []
    records: list[dict[str, Any]] = []
    for snapshot_path in snapshots_dir.rglob("*_snapshot.json"):
        try:
            snapshot, summary = _read_snapshot_pair(snapshot_path)
        except (OSError, SnapshotError) as exc:
            logger.warning("ignoring incomplete or invalid snapshot %s: %s", snapshot_path, exc)
            continue
        records.append({
            "snapshot_id": snapshot["snapshot_id"],
            "captured_at_utc": snapshot["captured_at_utc"],
            "label": snapshot.get("label") or "",
            "source": snapshot.get("source", "unknown"),
            "clients_count": len(summary["clients"]),
            "snapshot_filename": snapshot_path.name,
            "summary_filename": _summary_path(snapshot_path).name,
        })
    records.sort(key=lambda record: record["captured_at_utc"], reverse=True)
    return records


def load_snapshot(snapshots_dir: Path, snapshot_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load a complete paired snapshot by its opaque ID."""
    if not _SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id):
        raise FileNotFoundError("snapshot not found")
    matches = list(snapshots_dir.rglob(f"*_{snapshot_id}_snapshot.json"))
    if not matches:
        raise FileNotFoundError("snapshot not found")
    if not _summary_path(matches[0]).is_file():
        raise FileNotFoundError("complete snapshot not found")
    snapshot, summary = _read_snapshot_pair(matches[0])
    return snapshot, summary


def _validate_views(views: Any) -> None:
    if not isinstance(views, dict) or not isinstance(views.get("all"), dict):
        raise SnapshotError("snapshot views must contain an all-profile JSON object")
    if not isinstance(views.get("by_profile"), dict):
        raise SnapshotError("snapshot views must contain a by_profile JSON object")
    if any(not isinstance(view, dict) for view in views["by_profile"].values()):
        raise SnapshotError("each profile-specific snapshot view must be a JSON object")


def _filename_label(label: str | None) -> str:
    if not isinstance(label, str) or not label.strip():
        return "snapshot"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", label.strip()).strip("-_")[:48] or "snapshot"


def _summary_path(snapshot_path: Path) -> Path:
    return snapshot_path.with_name(snapshot_path.name.removesuffix("_snapshot.json") + "_summary.json")


def _snapshot_output_owner() -> tuple[int, int] | None:
    """Return the host UID/GID requested by the emulation runner, if any."""
    raw_uid = os.environ.get("SNAPSHOT_OWNER_UID") or None
    raw_gid = os.environ.get("SNAPSHOT_OWNER_GID") or None
    if raw_uid is None and raw_gid is None:
        return None
    if raw_uid is None or raw_gid is None:
        raise SnapshotError("SNAPSHOT_OWNER_UID and SNAPSHOT_OWNER_GID must be set together")
    try:
        uid, gid = int(raw_uid), int(raw_gid)
    except ValueError as exc:
        raise SnapshotError("snapshot owner UID and GID must be non-negative integers") from exc
    if uid < 0 or gid < 0:
        raise SnapshotError("snapshot owner UID and GID must be non-negative integers")
    return uid, gid


def _set_snapshot_owner(path: Path, owner: tuple[int, int], mode: int) -> None:
    """Give the host user ownership of a snapshot output directory or file."""
    uid, gid = owner
    if os.geteuid() == 0:
        os.chown(path, uid, gid)
    else:
        metadata = path.stat()
        if (metadata.st_uid, metadata.st_gid) != owner:
            raise SnapshotError(
                f"cannot assign snapshot output ownership {uid}:{gid} to {path}"
            )
    os.chmod(path, mode)


def _write_temporary_json(
    target: Path,
    payload: dict[str, Any],
    owner: tuple[int, int] | None = None,
) -> Path:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    temporary_path = Path(temporary_name)
    completed = False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary_file:
            json.dump(payload, temporary_file, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
            if owner is not None:
                if os.geteuid() == 0:
                    os.fchown(temporary_file.fileno(), *owner)
                else:
                    metadata = os.fstat(temporary_file.fileno())
                    if (metadata.st_uid, metadata.st_gid) != owner:
                        raise SnapshotError(
                            f"cannot assign snapshot output ownership {owner[0]}:{owner[1]}"
                        )
                os.fchmod(temporary_file.fileno(), 0o664)
            else:
                os.fchmod(temporary_file.fileno(), 0o666)
            os.fsync(temporary_file.fileno())
        completed = True
    finally:
        if not completed:
            temporary_path.unlink(missing_ok=True)
    return temporary_path


def _read_snapshot_pair(snapshot_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    summary_path = _summary_path(snapshot_path)
    if not summary_path.is_file():
        raise SnapshotError("matching summary file is missing")
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SnapshotError(f"paired JSON is invalid: {exc}") from exc
    if not isinstance(snapshot, dict) or not isinstance(summary, dict):
        raise SnapshotError("paired snapshot and summary files must contain JSON objects")
    snapshot_id = snapshot.get("snapshot_id")
    if (
        snapshot.get("format_version") != SNAPSHOT_FORMAT_VERSION
        or summary.get("format_version") != SNAPSHOT_FORMAT_VERSION
        or not isinstance(snapshot_id, str)
        or not _SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id)
        or summary.get("snapshot_id") != snapshot_id
    ):
        raise SnapshotError("snapshot and summary metadata do not form a supported pair")
    _validate_views(snapshot.get("views"))
    if not isinstance(summary.get("clients"), list):
        raise SnapshotError("summary clients must be a list")
    return snapshot, summary
