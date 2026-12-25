"""Set the client test defaults before imported runner modules load settings."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

CARBONSHIFT_ROOT = Path(__file__).resolve().parents[2]
CLIENT_ROOT = CARBONSHIFT_ROOT / "services" / "client"
SERVICES_ROOT = CARBONSHIFT_ROOT / "services"

sys.path.insert(0, str(CLIENT_ROOT))
sys.path.insert(1, str(SERVICES_ROOT))

os.environ.setdefault(
    "CLIENT_METRICS_PATH",
    os.path.join(tempfile.mkdtemp(), "metrics.jsonl"),
)
os.environ.setdefault("CLIENT_CALLBACK_TIMEOUT_SECONDS", "120")
