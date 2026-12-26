#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Run a complete Docker Compose emulation with the selected CarbonShift solver.

Usage:
  bash tests/emulation/runners/run_emulation_test.sh --solver-strategy NAME [--batch-size N] [--threshold-position 0.4] [--learn-estimates] [runner options]

`--batch-size` configures CarbonShift's threshold for dispatching a full batch
(default: 4). Runner options such as --task, --slots, --per-slot, --seed, and
--source are passed through to run_emulation_multi.py. `--threshold-position`
sets the calibrated-profile error threshold between the minimum and maximum
flavour errors (0 to 1). `--learn-estimates` makes CarbonShift adjust flavour
duration and error estimates from executor results (off by default). NAME must be registered
by the CarbonShift backend; use 2f_replan for the 2F engine with replanning.
Without --task, all three task kinds are run on their matching clients.
EOF
}

solver_strategy=""
batch_size="${CARBONSHIFT_BATCH_SIZE:-4}"
threshold_position="${CLIENT_QOS_PROFILE_THRESHOLD_POSITION:-0.4}"
learn_estimates="${CARBONSHIFT_LEARN_ESTIMATES:-0}"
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

compose_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$compose_dir"

# All clients must receive every provider tick, including clients idle in a
# single-task run, so the same Compose profile supports every matrix experiment.
export MANUAL_CLOCK=1
export SUBMIT_WAIT_TIMEOUT_SECS="${SUBMIT_WAIT_TIMEOUT_SECS:-0.3}"
export DISPATCHER_POLL_INTERVAL_MS="${DISPATCHER_POLL_INTERVAL_MS:-20}"
# Model weights must already be present in hf-cache for offline mode. Set
# HF_HUB_OFFLINE=0 explicitly for an initial run that needs to download them.
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
export PROVIDER_CLIENT_URLS="http://client:8100,http://client-2:8100,http://client-3:8100"
export CARBONSHIFT_SOLVER_STRATEGY="$solver_strategy"
export CARBONSHIFT_BATCH_SIZE="$batch_size"
export CARBONSHIFT_LEARN_ESTIMATES="$learn_estimates"
export SNAPSHOT_OWNER_UID="${SNAPSHOT_OWNER_UID:-$(id -u)}"
export SNAPSHOT_OWNER_GID="${SNAPSHOT_OWNER_GID:-$(id -g)}"
export CLIENT_QOS_PROFILE_THRESHOLD_POSITION="$threshold_position"
runner_args+=(--threshold-position "$threshold_position")

# Include Compose teardown/build/startup in the full-run timer, in addition to
# the Python runner's setup and emulation phase.
export CARBONSHIFT_EMULATION_START_EPOCH="$(python3 -c 'import time; print(time.time())')"
compose=(docker compose --profile multi-client)
"${compose[@]}" down
"${compose[@]}" up -d --build --wait --wait-timeout 180 \
    carbonshift executor client client-2 client-3 provider visualizer
"${compose[@]}" run --rm --build emulation-multi "${runner_args[@]}"
