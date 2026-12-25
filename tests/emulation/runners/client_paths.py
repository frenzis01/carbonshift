"""Resolve client module paths for host-run and Compose-mounted emulation CLIs."""
from __future__ import annotations

import sys
from pathlib import Path


def add_client_import_paths(
    runner_file: str | Path,
    configured_root: str | None,
) -> Path:
    """Add client modules to ``sys.path`` and return their root directory.

    Compose mounts this runner directory at ``/emulation-runners`` and sets
    ``CLIENT_SERVICE_ROOT=/app`` because the client image already contains its
    app and common modules there. Host invocations instead derive those paths
    from the runner's repository location; do not evaluate that fallback when
    the explicit container path is available.
    """
    if configured_root:
        service_root = Path(configured_root)
    else:
        runner_path = Path(runner_file).resolve()
        try:
            repository_root = runner_path.parents[3]
        except IndexError as exc:
            raise RuntimeError(
                "CLIENT_SERVICE_ROOT must be set when the runner is outside the repository"
            ) from exc
        service_root = repository_root / "services" / "client"

    if not service_root.is_dir():
        raise FileNotFoundError(f"client service modules not found at {service_root}")

    shared_root = service_root if (service_root / "common").is_dir() else service_root.parent
    sys.path.insert(0, str(service_root))
    if (shared_root / "common").is_dir():
        sys.path.insert(0, str(shared_root))
    return service_root
