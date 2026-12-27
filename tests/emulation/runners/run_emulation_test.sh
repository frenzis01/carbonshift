#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Run a complete Docker Compose emulation with the selected CarbonShift solver.

Usage:
  bash tests/emulation/runners/run_emulation_test.sh --solver-strategy NAME [--carbon-request-alignment MODE] [--carbon-pattern PATTERN] [--capacity-tier-factors FIRST SECOND] [runner options]

`--batch-size` configures CarbonShift's threshold for dispatching a full batch
(default: 4). Runner options such as --task, --slots, --per-slot, --seed, and
--source are passed through to run_emulation_multi.py. `--threshold-position`
sets the calibrated-profile error threshold between the minimum and maximum
flavour errors (0 to 1). `--learn-estimates` makes CarbonShift adjust flavour
duration and error estimates from executor results (off by default). NAME must be registered
by the CarbonShift backend; use 2f_replan for the 2F engine with replanning.
Without --task, all three task kinds are run on their matching clients.

Carbon alignment defaults to in-phase. Use --carbon-request-alignment with
in-phase, phase-opposition, or phase-shifted; --carbon-pattern flat selects a
flat carbon baseline while leaving request load sinusoidal. --pattern flat
selects flat request load. Capacity caps default to 1.0x and 1.75x the
aggregate per-slot request load.
EOF
}

solver_strategy=""
batch_size="${CARBONSHIFT_BATCH_SIZE:-4}"
threshold_position="${CLIENT_QOS_PROFILE_THRESHOLD_POSITION:-0.4}"
learn_estimates="${CARBONSHIFT_LEARN_ESTIMATES:-0}"
carbon_pattern="${PROVIDER_GENERATOR_PATTERN:-sinusoidal}"
carbon_alignment="${PROVIDER_GENERATOR_REQUEST_ALIGNMENT:-in-phase}"
carbon_phase_shift="${PROVIDER_GENERATOR_PHASE_SHIFT_FRACTION:-0.25}"
request_pattern_start="${PROVIDER_GENERATOR_REQUEST_PATTERN_START:-low}"
tier_first="${CARBONSHIFT_CAPACITY_TIER_FIRST_FACTOR:-1.0}"
tier_second="${CARBONSHIFT_CAPACITY_TIER_SECOND_FACTOR:-1.75}"
runner_args=()
while (($#)); do
    case "$1" in
        --solver-strategy)
            if (($# < 2)); then
                echo "--solver-strategy requires a value" >&2
                usage >&2
                exit 2
            fi
            solver_strategy=$2
            shift 2
            ;;
        --batch-size)
            if (($# < 2)); then
                echo "--batch-size requires a value" >&2
                usage >&2
                exit 2
            fi
            batch_size=$2
            shift 2
            ;;
        --threshold-position)
            if (($# < 2)); then
                echo "--threshold-position requires a value" >&2
                usage >&2
                exit 2
            fi
            threshold_position=$2
            shift 2
            ;;
        --learn-estimates)
            learn_estimates=1
            shift
            ;;
        --carbon-pattern)
            if (($# < 2)); then
                echo "--carbon-pattern requires a value" >&2
                exit 2
            fi
            carbon_pattern=$2
            shift 2
            ;;
        --carbon-request-alignment)
            if (($# < 2)); then
                echo "--carbon-request-alignment requires a value" >&2
                exit 2
            fi
            carbon_alignment=$2
            shift 2
            ;;
        --carbon-phase-shift-fraction)
            if (($# < 2)); then
                echo "--carbon-phase-shift-fraction requires a value" >&2
                exit 2
            fi
            carbon_phase_shift=$2
            shift 2
            ;;
        --request-pattern-start)
            if (($# < 2)); then
                echo "--request-pattern-start requires a value" >&2
                exit 2
            fi
            request_pattern_start=$2
            shift 2
            ;;
        --capacity-tier-factors)
            if (($# < 3)); then
                echo "--capacity-tier-factors requires FIRST and SECOND values" >&2
                exit 2
            fi
            tier_first=$2
            tier_second=$3
            shift 3
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            runner_args+=("$1")
            shift
            ;;
    esac
done

if [[ -z "$solver_strategy" ]]; then
    echo "--solver-strategy is required" >&2
    usage >&2
    exit 2
fi
if ! [[ "$batch_size" =~ ^[1-9][0-9]*$ ]]; then
    echo "--batch-size must be a positive integer" >&2
    exit 2
fi
if ! python3 - "$threshold_position" <<'PY'
import math
import sys

try:
    position = float(sys.argv[1])
except ValueError:
    raise SystemExit(1)
raise SystemExit(0 if math.isfinite(position) and 0.0 <= position <= 1.0 else 1)
PY
then
    echo "--threshold-position must be a finite number between 0 and 1" >&2
    exit 2
fi

if [[ "$carbon_pattern" != sinusoidal && "$carbon_pattern" != flat ]]; then
    echo "--carbon-pattern must be sinusoidal or flat" >&2
    exit 2
fi
if [[ "$carbon_alignment" != in-phase && "$carbon_alignment" != phase-opposition && "$carbon_alignment" != phase-shifted ]]; then
    echo "--carbon-request-alignment must be in-phase, phase-opposition, or phase-shifted" >&2
    exit 2
fi
if [[ "$request_pattern_start" != low && "$request_pattern_start" != high ]]; then
    echo "--request-pattern-start must be low or high" >&2
    exit 2
fi
if ! python3 - "$carbon_phase_shift" "$tier_first" "$tier_second" <<'PY'
import math
import sys

try:
    phase, first, second = map(float, sys.argv[1:])
except ValueError:
    raise SystemExit(1)
if not (math.isfinite(phase) and 0 <= phase <= 0.5):
    raise SystemExit(1)
if not (math.isfinite(first) and math.isfinite(second) and 0 < first < second):
    raise SystemExit(1)
PY
then
    echo "phase shift must be 0..0.5 and capacity factors must be positive/increasing" >&2
    exit 2
fi

compose_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$compose_dir"

# All clients must receive every provider tick, including clients idle in a
# single-task run, so the same Compose profile supports every matrix experiment.
export MANUAL_CLOCK=1
# Solver batches share memory-heavy DP state, so keep emulation bounded by
# running one solver at a time. Override explicitly if needed.
export CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM="${CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM:-1}"
# The client submits one request at a time and CarbonShift holds each reply
# until the request's batch is solved, so this timeout is paid by almost every
# request. Keep it tiny: the client reads the assignment at callback time anyway.
export SUBMIT_WAIT_TIMEOUT_SECS="${SUBMIT_WAIT_TIMEOUT_SECS:-0.01}"
export DISPATCHER_POLL_INTERVAL_MS="${DISPATCHER_POLL_INTERVAL_MS:-20}"
# Replay model runs measured by earlier emulations, cached in
# tests/emulation/snapshots; export an empty value to execute every request again.
export EXECUTOR_RUN_CACHE_PATH="${EXECUTOR_RUN_CACHE_PATH-/snapshots/run_cache.sqlite3}"
# Model weights must already be present in hf-cache for offline mode. Set
# HF_HUB_OFFLINE=0 explicitly for an initial run that needs to download them.
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
export PROVIDER_CLIENT_URLS="http://client:8100,http://client-2:8100,http://client-3:8100"
export CARBONSHIFT_SOLVER_STRATEGY="$solver_strategy"
export CARBONSHIFT_BATCH_SIZE="$batch_size"
export CARBONSHIFT_CAPACITY_TIER_FIRST_FACTOR="$tier_first"
export CARBONSHIFT_CAPACITY_TIER_SECOND_FACTOR="$tier_second"
export CARBONSHIFT_LEARN_ESTIMATES="$learn_estimates"
export SNAPSHOT_OWNER_UID="${SNAPSHOT_OWNER_UID:-$(id -u)}"
export SNAPSHOT_OWNER_GID="${SNAPSHOT_OWNER_GID:-$(id -g)}"
export CLIENT_QOS_PROFILE_THRESHOLD_POSITION="$threshold_position"
export PROVIDER_GENERATOR_PATTERN="$carbon_pattern"
export PROVIDER_GENERATOR_REQUEST_ALIGNMENT="$carbon_alignment"
export PROVIDER_GENERATOR_PHASE_SHIFT_FRACTION="$carbon_phase_shift"
export PROVIDER_GENERATOR_REQUEST_PATTERN_START="$request_pattern_start"
runner_args+=(--threshold-position "$threshold_position")
runner_args+=(--request-pattern-start "$request_pattern_start")
runner_args+=(--capacity-tier-factors "$tier_first" "$tier_second")

# Include Compose teardown/build/startup in the full-run timer, in addition to
# the Python runner's setup and emulation phase.
export CARBONSHIFT_EMULATION_START_EPOCH="$(python3 -c 'import time; print(time.time())')"
compose=(docker compose --profile multi-client)
"${compose[@]}" down
"${compose[@]}" up -d --build --wait --wait-timeout 180 \
    carbonshift executor client client-2 client-3 provider visualizer
"${compose[@]}" run --rm --build emulation-multi "${runner_args[@]}"
