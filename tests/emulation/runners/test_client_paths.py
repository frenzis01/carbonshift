"""Regression tests for the Compose-mounted runner path."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from client_paths import add_client_import_paths


def test_explicit_client_root_avoids_deriving_parents_from_container_mount(tmp_path):
    service_root = tmp_path / "app"
    (service_root / "common").mkdir(parents=True)

    resolved = add_client_import_paths(
        "/emulation-runners/run_emulation_multi.py",
        str(service_root),
    )

    assert resolved == service_root
    assert str(service_root) in sys.path
