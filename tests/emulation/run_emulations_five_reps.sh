#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CARBONSHIFT_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
cd "$CARBONSHIFT_ROOT"

python tests/emulation/run_emulations.py
for rep in 1 2 3 4; do
    python tests/emulation/run_emulations.py --rep "$rep"
done
