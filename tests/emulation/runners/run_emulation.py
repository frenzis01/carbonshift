#!/usr/bin/env python3
"""Builds and runs a multi-slot "fake time" emulation plan against a running
client server. Requires carbonshift (`MANUAL_CLOCK=1`) and the executor
(`EXECUTOR_MANUAL_CLOCK=1`) to also be running in manual-clock mode — see
README.md "Emulazione a tempo fittizio".

Usage:
    python tests/emulation/runners/run_emulation.py --slots 4 --per-slot 3
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from client_paths import add_client_import_paths

# Use the root logger for simplicity
logger = logging.getLogger()

# The runners live with the emulation experiment code, but reuse the client's
# plan builder, profile catalog, and HTTP helpers. In Compose the emulation
# image already contains those modules at /app; on the host locate them from
# the repository root unless an explicit service root was provided.
service_root = add_client_import_paths(__file__, os.environ.get("CLIENT_SERVICE_ROOT"))

from common.snapshots import (  # noqa: E402
    SnapshotError,
    default_snapshot_directory,
    export_emulation_snapshot,
)
from emulation_report import (  # noqa: E402
    print_emulation_report,
    total_run_started_at,
)
from app.carbonshift_client import (  # noqa: E402
    CarbonshiftError,
    force_set_global_capacity_tiers,
    register_qos_profile,
)
from app.config import settings  # noqa: E402
from app.plan_builder import build_requests  # noqa: E402
from app.qos_profiles import build_task_profiles, load_configured_profiles  # noqa: E402


def _ensure_profile_registered(
    task: str,
    profile_id: str,
    threshold_position: float,
    profile_version: str,
) -> None:
    """Re-register the same stable profile after Carbonshift's in-memory reset."""
    stats_path = Path(settings.qos_profile_stats_path)
    generated_id = _default_profile_id(task, profile_version)
    if profile_id == generated_id and not stats_path.exists():
        raise SystemExit(
            f"{stats_path} not found; cannot register {profile_id!r}. "
            "Use --no-register with a profile registered by another client, or omit the profile ID."
        )
    if profile_id == generated_id:
        profiles = build_task_profiles(
            json.loads(stats_path.read_text(encoding="utf-8")),
            threshold_position,
            profile_version,
        )
        profile = profiles.get(task)
        if profile is None:
            raise SystemExit(f"no calibrated flavours for task {task!r}; cannot register {profile_id!r}")
    else:
        # A custom ID must have a complete matching definition in the
        # client's local catalog, so this client can restore it later too.
        profile = next(
            (
                candidate
                for candidate in load_configured_profiles()
                if candidate["profile_id"] == profile_id
            ),
            None,
        )
        if profile is None:
            raise SystemExit(
                f"custom profile {profile_id!r} has no local definition; "
                "add it to CLIENT_QOS_PROFILE_DEFINITIONS_PATH or use --no-register"
            )
        if profile["task_kind"] != task:
            raise SystemExit(
                f"profile {profile_id!r} is for task kind {profile['task_kind']!r}, not {task!r}"
            )
    try:
        register_qos_profile(profile)
    except CarbonshiftError as exc:
        raise SystemExit(f"could not register QoS profile {profile_id!r}: {exc}") from exc

    print(
        f"registered qos_profile_id={profile_id} task_kind={task}: "
        f"{len(profile['flavours'])} flavours, "
        f"max_error_threshold={profile['max_error_threshold']:.2f}%"
    )
    logger.info(
        "registered qos_profile_id=%s task_kind=%s with %d flavours",
        profile_id,
        task,
        len(profile["flavours"]),
    )


def _default_profile_id(task: str, profile_version: str) -> str:
    """Use the same stable versioned ID as `push_flavours.py`."""
    return f"{task}-calibrated-{profile_version}"


def build_capacity_tiers(
    requests_per_slot: int,
    factors: tuple[float, float] = (1.0, 1.75),
) -> list[dict[str, int | float | None]]:
    """Scale the global capacity caps from requests per slot."""
    first_factor, second_factor = factors
    if (
        not all(math.isfinite(factor) and factor > 0 for factor in factors)
        or second_factor <= first_factor
    ):
        raise ValueError("capacity tier factors must be positive and strictly increasing")
    base = max(1, math.ceil(requests_per_slot * first_factor))
    middle = max(base + 1, math.ceil(requests_per_slot * second_factor))
    return [
        {"max_requests": base, "multiplier": 1.0},
        {"max_requests": middle, "multiplier": 1.5},
        {"max_requests": None, "multiplier": 5.0},
    ]


def main() -> None:
    total_run_start_epoch = total_run_started_at()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-url", default="http://localhost:8100")
    parser.add_argument("--executor-url", default="http://localhost:9000")
    parser.add_argument("--provider-url", default=os.environ.get("PROVIDER_URL", "http://localhost:9100"))
    parser.add_argument("--task", default="text_generation",
                         choices=["text_generation", "ner", "question_answering"])
    parser.add_argument("--slots", type=int, default=3)
    parser.add_argument("--per-slot", type=int, default=20)
    parser.add_argument("--pattern", default="sinusoidal", choices=["flat", "sinusoidal", "random"],
                         help="Request-load pattern (default: sinusoidal).")
    parser.add_argument(
        "--request-pattern-start",
        choices=["low", "high"],
        default=os.environ.get("PROVIDER_GENERATOR_REQUEST_PATTERN_START", "low"),
        help="For sinusoidal load, whether demand is low at night or high at night.",
    )
    parser.add_argument(
        "--capacity-tier-factors",
        type=float,
        nargs=2,
        metavar=("FIRST", "SECOND"),
        default=(1.0, 1.75),
        help="Capacity caps as multiples of requests/slot (default: 1.0 1.75).",
    )
    parser.add_argument("--slot-minutes", type=float, default=settings.provider_slot_minutes)
    parser.add_argument("--source", default="synthetic", choices=["synthetic", "dataset"])
    parser.add_argument("--seed", type=int, default=None,
                         help="Fix for a reproducible run; omitted = a fresh random seed every run.")
    parser.add_argument("--qos-profile-id", default=None,
                         help="Stable profile ID to register and send; omit to use the task-kind default.")
    parser.add_argument("--profile-version", default=settings.qos_profile_version,
                         help="Version suffix for the auto-generated calibrated profile ID.")
    parser.add_argument("--threshold-position", type=float, default=settings.qos_profile_threshold_position,
                         help="0-1 fraction between the task's min and max calibrated error (default: 0.4).")
    parser.add_argument("--no-register", action="store_true",
                         help="Do not register a profile; omit --qos-profile-id to use the task-kind default.")
    parser.add_argument(
        "--no-global-capacity-tiers",
        action="store_true",
        help=(
            "AVOID setting Carbonshift's global capacity ladder from --per-slot before submitting. "
            "Setting them instead affects all profiles."
        ),
    )
    parser.add_argument("--poll-interval", type=float, default=1.0,
                         help="Seconds between progress checks while advancing the clock.")
    parser.add_argument("--timeout", type=float, default=600.0,
                         help="Total timeout in seconds for the emulation to finish.")
    parser.add_argument(
        "--visualizer-url",
        default=os.environ.get("VISUALIZER_URL", "http://localhost:8500"),
        help="Visualizer URL used to capture chart-ready snapshot data.",
    )
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=default_snapshot_directory(),
        help="Persistent snapshot directory (default: SNAPSHOTS_DIR or ./snapshots).",
    )
    parser.add_argument("--snapshot-label", default=None, help="Optional human-readable snapshot name.")
    parser.add_argument(
        "--run-id",
        default=None,
        help="Optional identifier stored in the summary JSON to group repeated runs.",
    )
    parser.add_argument(
        "--no-snapshot",
        action="store_true",
        help="Do not export dashboard and summary snapshots when the run ends.",
    )
    args = parser.parse_args()

    try:
        tiers = build_capacity_tiers(args.per_slot, tuple(args.capacity_tier_factors))
    except ValueError as exc:
        parser.error(str(exc))
    if not args.no_global_capacity_tiers:
        try:
            force_set_global_capacity_tiers(tiers)
        except CarbonshiftError as exc:
            raise SystemExit(
                f"could not set global capacity tiers on Carbonshift: {exc}"
            ) from exc
        print(f"set global capacity tiers from --per-slot={args.per_slot}: {tiers}")

    qos_profile_id = args.qos_profile_id
    if not args.no_register:
        stats_path = Path(settings.qos_profile_stats_path)
        if not stats_path.exists() and qos_profile_id is None:
            logger.warning(
                "%s is missing; sending without qos_profile_id so Carbonshift uses its task-kind default",
                stats_path,
            )
        else:
            if qos_profile_id is None:
                if args.profile_version != settings.qos_profile_version:
                    raise SystemExit(
                        "--profile-version must match CLIENT_QOS_PROFILE_VERSION on the client service "
                        "so the same stable profile can be restored after a scheduler restart"
                    )
                if args.threshold_position != settings.qos_profile_threshold_position:
                    raise SystemExit(
                        "--threshold-position must match CLIENT_QOS_PROFILE_THRESHOLD_POSITION "
                        "unless you also configure a new profile version on the client service"
                    )
            qos_profile_id = qos_profile_id or _default_profile_id(args.task, args.profile_version)
            _ensure_profile_registered(
                args.task,
                qos_profile_id,
                args.threshold_position,
                args.profile_version,
            )

    seed = args.seed if args.seed is not None else random.randint(0, 2**31 - 1)
    print(f"seed={seed}" + (" (random)" if args.seed is None else " (fixed)"))

    reference = None
    try:
        slot_resp = requests.get(f"{args.provider_url}/v1/slot", timeout=5)
        if slot_resp.status_code == 200:
            slot_info = slot_resp.json()
            reference = datetime.fromisoformat(slot_info["slot_start_utc"])
            print(f"Aligned plan with provider current_slot={slot_info['current_slot']} start={slot_info['slot_start_utc']}")
    except Exception as e:
        print(f"Notice: could not query provider at {args.provider_url}/v1/slot ({e}); using wall clock")

    plan = build_requests(
        args.task,
        args.slots,
        args.per_slot,
        args.slot_minutes,
        args.source,
        seed,
        pattern=args.pattern,
        reference=reference,
        qos_profile_id=qos_profile_id,
        request_pattern_start=args.request_pattern_start,
    )
    resp = requests.post(f"{args.client_url}/run/send-plan", json={
        "requests": plan, "slot_minutes": args.slot_minutes, "mode": "emulated",
        "executor_url": args.executor_url,
    })
    resp.raise_for_status()
    print("Plan registered:", json.dumps(resp.json(), indent=2))

    total_expected = len(plan)
    # Start immediately before the run-start marker. Plan/profile setup and
    # container startup happen earlier; inference and lazy model loading after
    # this point are included.
    start_emulation = time.monotonic()
    print(
        f"\nDriving emulation: {args.slots} slots, {total_expected} requests total...",
        flush=True,
    )

    # First advance on provider triggers announce(slot 0) + rollover(slot 1).
    # Subsequent advances trigger rollover(slot 2, 3, ...).
    # max(1, args.slots - 1) advances cover all plan slots [0 .. args.slots - 1].
    advances_for_plan = max(1, args.slots - 1)
    advance_timeout = max(args.timeout, 180.0)
    for step in range(advances_for_plan):
        adv_resp = requests.post(f"{args.provider_url}/v1/advance-slot", json={}, timeout=advance_timeout)
        adv_resp.raise_for_status()
        adv_data = adv_resp.json()
        print(f"  [Step {step + 1}/{advances_for_plan}] Advanced provider to slot {adv_data.get('current_slot')}")
        time.sleep(0.1)

    print("\nWaiting for all requests to complete...")
    start_wait = time.time()
    last_print = 0

    while time.time() - start_wait < args.timeout:
        try:
            prog = requests.get(f"{args.client_url}/metrics/progress", timeout=5).json()
            completed = prog.get("requests_completed", 0)
            failed = prog.get("requests_failed", 0)
            timed_out = prog.get("requests_timed_out", 0)
            resolved = completed + failed + timed_out
            sent = prog.get("requests_sent", 0)

            if time.time() - last_print >= 2.0:
                print(f"  Progress: {resolved}/{total_expected} resolved ({completed} completed, {failed} failed, {timed_out} timed out, {sent} sent)")
                last_print = time.time()

            if resolved >= total_expected and sent >= total_expected:
                print(f"\nAll {total_expected} requests resolved!")
                break

            # If requests have been submitted, but some are still pending or scheduled
            # in later slots, issue an extra advance to move the simulation forward!
            if sent > resolved:
                try:
                    requests.post(f"{args.provider_url}/v1/advance-slot", json={}, timeout=advance_timeout)
                except Exception as adv_err:
                    logger.debug("extra advance tick error: %s", adv_err)

        except Exception as e:
            logger.warning("progress check error: %s", e)

        time.sleep(args.poll_interval)
    else:
        print(f"\nWarning: timed out after {args.timeout}s waiting for emulation to finish.")
    
    total_elapsed_seconds = time.monotonic() - start_emulation

    # Fetch the metrics for the concise report and snapshot export.
    summary_record: dict[str, Any] = {
        "label": "_1",
        "task": args.task,
        "client_url": args.client_url,
        "summary": None,
    }
    try:
        summary_resp = requests.get(f"{args.client_url}/metrics/summary", timeout=10)
        if summary_resp.status_code == 200:
            summary_record["summary"] = summary_resp.json()
        else:
            summary_record["error"] = f"summary returned HTTP {summary_resp.status_code}"
            logger.warning("summary returned HTTP %s", summary_resp.status_code)
    except (requests.RequestException, ValueError) as exc:
        summary_record["error"] = f"could not fetch metrics summary: {exc}"
        logger.warning("could not fetch metrics summary: %s", exc)

    total_run_elapsed_seconds = max(0.0, time.time() - total_run_start_epoch)
    exported_files = None
    if not args.no_snapshot:
        try:
            exported_files = export_emulation_snapshot(
                snapshots_dir=args.snapshot_dir,
                visualizer_url=args.visualizer_url,
                clients=[summary_record],
                label=args.snapshot_label,
                run_id=args.run_id,
                seed=seed,
                total_elapsed_seconds=total_elapsed_seconds,
                total_run_elapsed_seconds=total_run_elapsed_seconds,
                threshold_position=args.threshold_position,
            )
        except (SnapshotError, OSError, TypeError, ValueError) as exc:
            raise SystemExit(f"emulation finished, but snapshot export failed: {exc}") from exc
    print_emulation_report(args.run_id, total_expected, [summary_record], exported_files)


if __name__ == "__main__":
    main()
