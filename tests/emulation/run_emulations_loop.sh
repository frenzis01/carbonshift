#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CARBONSHIFT_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
cd "$CARBONSHIFT_ROOT"

COUNT=5
ARGS=()

while (($#)); do
    case "$1" in
        --count)
            COUNT="${2:?Missing value for --count}"
            shift 2
            ;;
        --count=*)
            COUNT="${1#*=}"
            shift
            ;;
        --rep|--rep=*)
            echo "Do not pass --rep; use --count instead" >&2
            exit 2
            ;;
        *)
            ARGS+=("$1")
            shift
            ;;
    esac
done

if ! [[ "$COUNT" =~ ^[0-9]+$ ]] || [[ "$COUNT" =~ ^0+$ ]]; then
    echo "--count must be a positive integer" >&2
    exit 2
fi

COUNT=$((10#$COUNT))

for ((rep = 0; rep < COUNT; rep++)); do
    python tests/emulation/run_emulations.py --rep "$rep" "${ARGS[@]}"
done