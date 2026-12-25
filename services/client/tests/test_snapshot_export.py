from __future__ import annotations

import json
import stat
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from common.snapshots import (
    SnapshotError,
    export_emulation_snapshot,
    list_snapshots,
    load_snapshot,
    write_snapshot,
)


def _snapshot_date_directory(tmp_path, record):
    captured_at = datetime.fromisoformat(record["captured_at_utc"].replace("Z", "+00:00"))
    local_captured_at = captured_at.astimezone(ZoneInfo("Europe/Rome"))
    return tmp_path / local_captured_at.strftime("%Y%m%d")


def test_shared_exporter_writes_matching_profile_views_and_client_summaries(
    monkeypatch,
    tmp_path,
):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    profile_catalog = [
        {"profile_id": "profile-a", "task_kind": "ner", "active": True},
        {"profile_id": "profile-b", "task_kind": "question_answering", "active": False},
    ]

    def fake_get(url, params=None, timeout=None):
        profile_id = (params or {}).get("qos_profile_id")
        if profile_id:
            return Response(
                {
                    "active_profiles": [{"profile_id": "profile-a"}],
                    "profile_catalog": profile_catalog,
                    "indicators": {"qos_profile_id": profile_id},
                }
            )
        return Response(
            {
                "active_profiles": [
                    {"profile_id": "profile-a"},
                ],
                "profile_catalog": profile_catalog,
                "indicators": {"qos_profile_id": None},
            }
        )

    monkeypatch.setattr("common.snapshots.requests.get", fake_get)
    record = export_emulation_snapshot(
        snapshots_dir=tmp_path,
        visualizer_url="http://visualizer:8500/",
        clients=[
            {"label": "_1", "task": "ner", "summary": {"completed": 3}},
            {"label": "_2", "task": "question_answering", "summary": {"completed": 2}},
        ],
        label="../../evening run",
    )

    snapshots = list_snapshots(tmp_path)
    assert len(snapshots) == 1
    assert snapshots[0]["snapshot_id"] == record["snapshot_id"]
    assert snapshots[0]["label"] == "../../evening run"
    assert ".." not in record["snapshot_filename"]
    assert record["summary_filename"].endswith("_summary.json")
    captured_at = datetime.fromisoformat(record["captured_at_utc"].replace("Z", "+00:00"))
    local_captured_at = captured_at.astimezone(ZoneInfo("Europe/Rome"))
    assert record["snapshot_filename"] == (
        f"evening-run_{local_captured_at.strftime('%H%M_%S')}_{record['snapshot_id']}_snapshot.json"
    )
    assert len(record["snapshot_id"]) == 6

    snapshot, summary = load_snapshot(tmp_path, record["snapshot_id"])
    assert set(snapshot["views"]["by_profile"]) == {"profile-a", "profile-b"}
    assert snapshot["views"]["all"]["profile_catalog"] == profile_catalog
    assert snapshot["views"]["by_profile"]["profile-a"]["indicators"]["qos_profile_id"] == "profile-a"
    assert [client["label"] for client in summary["clients"]] == ["_1", "_2"]
    assert summary["snapshot_id"] == snapshot["snapshot_id"]
    assert summary["captured_at_utc"] == snapshot["captured_at_utc"]
    assert summary["source"] == snapshot["source"] == "emulation"
    date_directory = _snapshot_date_directory(tmp_path, record)
    assert stat.S_IMODE((date_directory / record["snapshot_filename"]).stat().st_mode) == 0o666
    assert stat.S_IMODE((date_directory / record["summary_filename"]).stat().st_mode) == 0o666
    assert json.loads(
        (date_directory / record["snapshot_filename"])
        .read_text(encoding="utf-8")
    )["label"] == "../../evening run"


def test_incomplete_snapshot_pair_is_not_listed_or_loadable(tmp_path):
    record = write_snapshot(
        snapshots_dir=tmp_path,
        views={"all": {"active_profiles": []}, "by_profile": {}},
        clients=[],
        label="incomplete",
    )
    summary_path = (
        _snapshot_date_directory(tmp_path, record)
        / record["summary_filename"]
    )
    summary_path.unlink()

    assert list_snapshots(tmp_path) == []
    with pytest.raises(FileNotFoundError):
        load_snapshot(tmp_path, record["snapshot_id"])


def test_snapshot_view_collection_rejects_missing_profile_ids():
    from common.snapshots import collect_dashboard_views

    with pytest.raises(SnapshotError, match="profile_id"):
        collect_dashboard_views(lambda _: {"active_profiles": [{"task_kind": "ner"}]})
