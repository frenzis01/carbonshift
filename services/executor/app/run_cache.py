"""Persistent cache of model runs, so repeated emulations don't re-execute them.

The same dataset samples recur across runs that share a seed. A hit replays the stored output, confidence and originally measured execution time, so callers report it exactly like a fresh run.

SQLite finds a row through its primary-key index, so only the requested result is ever decompressed.

The key covers only the model and the input: delete the database after changing hardware or inference code.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import zlib
from contextlib import closing
from typing import Any

from .config import settings


def _connect() -> sqlite3.Connection:
    path = settings.run_cache_path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS runs (key TEXT PRIMARY KEY, execution_time_sec REAL, result BLOB)"
    )
    # The file lives in the host's snapshots folder but the container runs as root.
    if settings.run_cache_owner_uid and settings.run_cache_owner_gid:
        os.chown(path, int(settings.run_cache_owner_uid), int(settings.run_cache_owner_gid))
    return connection


def _key(model_id: str, task_input: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([model_id, task_input], sort_keys=True).encode()).hexdigest()


def lookup(model_id: str, task_input: dict[str, Any]) -> dict[str, Any] | None:
    """Return the stored run in the shape `_run_single` produces, or `None`."""
    with closing(_connect()) as connection:
        row = connection.execute(
            "SELECT execution_time_sec, result FROM runs WHERE key = ?",
            (_key(model_id, task_input),),
        ).fetchone()
    if row is None:
        return None
    result = json.loads(zlib.decompress(row[1]))
    return {**result, "model": model_id, "execution_time_sec": row[0]}


def store(task_input: dict[str, Any], run: dict[str, Any]) -> None:
    result = {"output": run["output"], "confidence": run["confidence"]}
    with closing(_connect()) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO runs VALUES (?, ?, ?)",
            (
                _key(run["model"], task_input),
                run["execution_time_sec"],
                zlib.compress(json.dumps(result).encode()),
            ),
        )
