from __future__ import annotations

import json
import re
from fastapi.testclient import TestClient

from app import data
from app import main as main_module
from common.snapshots import default_snapshot_directory, load_snapshot, write_snapshot


def _views():
    profile_catalog = [
        {"profile_id": "profile-a", "task_kind": "ner"},
        {"profile_id": "profile-b", "task_kind": "question_answering"},
    ]
    all_view = {
        "active_profiles": [
            profile_catalog[0],
            profile_catalog[1],
        ],
        "profile_catalog": profile_catalog,
        "indicators": {"qos_profile_id": None},
    }
    return {
        "all": all_view,
        "by_profile": {
            profile["profile_id"]: {
                "active_profiles": all_view["active_profiles"],
                "indicators": {"qos_profile_id": profile["profile_id"]},
            }
            for profile in all_view["profile_catalog"]
        },
    }


def test_default_snapshot_directory_is_under_emulation_tests(monkeypatch):
    monkeypatch.delenv("SNAPSHOTS_DIR", raising=False)

    assert default_snapshot_directory().parts[-3:] == (
        "tests",
        "emulation",
        "snapshots",
    )


def test_snapshot_api_preserves_profile_selection_and_summary_download(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module.settings, "snapshots_dir", tmp_path)
    record = write_snapshot(
        snapshots_dir=tmp_path,
        views=_views(),
        clients=[{"label": "_1", "task": "ner", "summary": {"completed": 4}}],
        label="E10 named run",
    )

    with TestClient(main_module.app) as client:
        listed = client.get("/api/snapshots")
        profile_data = client.get(
            "/api/data",
            params={"snapshot_id": record["snapshot_id"], "qos_profile_id": "profile-a"},
        )
        summary = client.get(f"/api/snapshots/{record['snapshot_id']}/summary")

    assert listed.status_code == 200
    assert listed.json()[0]["snapshot_id"] == record["snapshot_id"]
    assert re.fullmatch(r"[0-9a-f]{6}", record["snapshot_id"])
    assert record["snapshot_filename"].startswith("E10-named-run_")
    assert profile_data.status_code == 200
    assert profile_data.json()["indicators"]["qos_profile_id"] == "profile-a"
    assert summary.status_code == 200
    assert summary.json()["clients"][0]["label"] == "_1"


def test_snapshot_api_restores_actual_flavour_error_means_from_summary(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(main_module.settings, "snapshots_dir", tmp_path)
    views = _views()
    for view in (views["all"], *views["by_profile"].values()):
        view["indicators"]["by_flavour"] = {"Balanced": {"estimated_error_pct": 40.0}}

    record = write_snapshot(
        snapshots_dir=tmp_path,
        views=views,
        clients=[
            {
                "task": "ner",
                "summary": {
                    "scheduler": {"profiles": {"profile-a": {}}},
                    "by_task_flavour": {
                        "ner/Balanced": {
                            "completed": 2,
                            "actual_error_pct_avg": 10.0,
                        }
                    },
                },
            },
            {
                "task": "question_answering",
                "summary": {
                    "scheduler": {"profiles": {"profile-b": {}}},
                    "by_task_flavour": {
                        "question_answering/Balanced": {
                            "completed": 1,
                            "actual_error_count": 2,
                            "actual_error_pct_avg": 30.0,
                        }
                    },
                },
            },
        ],
    )

    with TestClient(main_module.app) as client:
        all_profiles = client.get(
            "/api/data",
            params={"snapshot_id": record["snapshot_id"]},
        )
        selected_profile = client.get(
            "/api/data",
            params={
                "snapshot_id": record["snapshot_id"],
                "qos_profile_id": "profile-a",
            },
        )

    assert all_profiles.status_code == 200
    assert all_profiles.json()["indicators"]["by_flavour"]["Balanced"][
        "actual_error_pct_avg"
    ] == 20.0
    assert selected_profile.status_code == 200
    assert selected_profile.json()["indicators"]["by_flavour"]["Balanced"][
        "actual_error_pct_avg"
    ] == 10.0


def test_snapshot_api_recovers_profile_selector_from_saved_profile_views(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(main_module.settings, "snapshots_dir", tmp_path)
    profile_view = {
        "active_profiles": [],
        "indicators": {
            "qos_profile_id": "profile-a",
            "selected_profile": {
                "profile_id": "profile-a",
                "task_kind": "ner",
            },
        },
    }
    record = write_snapshot(
        snapshots_dir=tmp_path,
        views={
            "all": {
                "active_profiles": [],
                "indicators": {"qos_profile_id": None},
            },
            "by_profile": {"profile-a": profile_view},
        },
        clients=[],
    )

    with TestClient(main_module.app) as client:
        all_profiles = client.get(
            "/api/data",
            params={"snapshot_id": record["snapshot_id"]},
        )
        selected_profile = client.get(
            "/api/data",
            params={
                "snapshot_id": record["snapshot_id"],
                "qos_profile_id": "profile-a",
            },
        )

    expected_profiles = [{"profile_id": "profile-a", "task_kind": "ner"}]
    assert all_profiles.status_code == 200
    assert all_profiles.json()["profile_catalog"] == expected_profiles
    assert selected_profile.status_code == 200
    assert selected_profile.json()["profile_catalog"] == expected_profiles


def test_visualizer_export_uses_shared_store_and_can_copy_a_saved_snapshot(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(main_module.settings, "snapshots_dir", tmp_path)

    def fake_dashboard_data(qos_profile_id=None):
        views = _views()
        return views["all"] if qos_profile_id is None else views["by_profile"][qos_profile_id]

    monkeypatch.setattr(main_module, "get_dashboard_data", fake_dashboard_data)
    with TestClient(main_module.app) as client:
        live_export = client.post("/api/snapshots", json={"label": "live checkpoint"})
        first_id = live_export.json()["snapshot_id"]
        copied_export = client.post(
            "/api/snapshots",
            json={"label": "renamed checkpoint", "source_snapshot_id": first_id},
        )

    assert live_export.status_code == 201
    assert copied_export.status_code == 201
    source_id = copied_export.json()["snapshot_id"]
    assert re.fullmatch(r"[0-9a-f]{6}", first_id)
    assert re.fullmatch(r"[0-9a-f]{6}", source_id)
    assert live_export.json()["snapshot_filename"].startswith("live-checkpoint_")
    assert copied_export.json()["snapshot_filename"].startswith("renamed-checkpoint_")
    copied, summary = load_snapshot(tmp_path, source_id)
    assert copied["label"] == "renamed checkpoint"
    assert copied["source_snapshot_id"] == first_id
    assert copied["views"]["all"]["active_profiles"] == _views()["all"]["active_profiles"]
    assert copied["views"]["all"]["profile_catalog"] == _views()["all"]["profile_catalog"]
    assert copied["views"]["by_profile"]["profile-b"]["indicators"]["qos_profile_id"] == "profile-b"
    assert summary["clients"] == []


def test_snapshot_reader_keeps_existing_full_uuid_pairs_readable(tmp_path):
    record = write_snapshot(
        snapshots_dir=tmp_path,
        views=_views(),
        clients=[],
        label="legacy source",
    )
    snapshot_path = next(tmp_path.rglob(record["snapshot_filename"]))
    summary_path = snapshot_path.with_name(
        snapshot_path.name.removesuffix("_snapshot.json") + "_summary.json"
    )
    legacy_id = "0123456789abcdef0123456789abcdef"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    snapshot["snapshot_id"] = legacy_id
    summary["snapshot_id"] = legacy_id
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    legacy_snapshot_path = snapshot_path.with_name(
        snapshot_path.name.replace(record["snapshot_id"], legacy_id)
    )
    legacy_summary_path = summary_path.with_name(
        summary_path.name.replace(record["snapshot_id"], legacy_id)
    )
    snapshot_path.rename(legacy_snapshot_path)
    summary_path.rename(legacy_summary_path)

    loaded_snapshot, loaded_summary = load_snapshot(tmp_path, legacy_id)

    assert loaded_snapshot["snapshot_id"] == legacy_id
    assert loaded_summary["snapshot_id"] == legacy_id


def test_snapshot_api_hides_profiles_with_zero_requests(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module.settings, "snapshots_dir", tmp_path)
    profile_catalog = [
        {"profile_id": "used-profile", "task_kind": "ner"},
        {"profile_id": "unused-profile", "task_kind": "question_answering"},
    ]
    record = write_snapshot(
        snapshots_dir=tmp_path,
        views={
            "all": {
                "active_profiles": [],
                "profile_catalog": profile_catalog,
                "indicators": {"qos_profile_id": None},
            },
            "by_profile": {
                "used-profile": {
                    "indicators": {
                        "qos_profile_id": "used-profile",
                        "total_requests": 1,
                    },
                },
                "unused-profile": {
                    "indicators": {
                        "qos_profile_id": "unused-profile",
                        "total_requests": 0,
                    },
                },
            },
        },
        clients=[],
    )

    with TestClient(main_module.app) as client:
        response = client.get(
            "/api/data",
            params={"snapshot_id": record["snapshot_id"]},
        )

    assert response.status_code == 200
    assert response.json()["profile_catalog"] == [profile_catalog[0]]


def test_visualizer_remains_available_without_carbonshift(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module.settings, "snapshots_dir", tmp_path)
    monkeypatch.setattr(
        data,
        "_cache",
        {
            "scheduler_requests": [],
            "capacity_tiers": [],
            "active_profiles": [],
            "profiles_unavailable_logged": False,
            "carbon_ci_list": [],
            "error_metrics_by_profile": {},
        },
    )
    monkeypatch.setattr(data, "fetch_json", lambda *_args, **_kwargs: None)

    with TestClient(main_module.app) as client:
        health = client.get("/health")
        live_data = client.get("/api/data")
        page = client.get("/")
        snapshots = client.get("/api/snapshots")

    assert health.status_code == 200
    assert live_data.status_code == 200
    assert live_data.json()["indicators"]["total_requests"] == 0
    assert page.status_code == 200
    assert snapshots.status_code == 200
    assert snapshots.json() == []
    assert "Choose snapshot" in page.text
    assert "syncRefreshTimer" in page.text


def test_snapshot_export_status_is_a_separate_header_row_and_clears_on_source_switch():
    with TestClient(main_module.app) as client:
        page = client.get("/").text

    header = page.split("<header>", 1)[1].split("</header>", 1)[0]
    assert header.index('<span id="snapshot-status"') > header.index('<div class="controls">')
    assert "flex-direction: column;" in page
    assert (
        "document.getElementById('snapshot-status').textContent = '';\n"
        "        selectedProfileId = '';"
    ) in page
    assert "if (snapshotId !== selectedSnapshotId) selectedProfileId = '';" in page
    assert "dataSourceGeneration += 1;" in page
    assert "document.getElementById('snapshot-status').textContent = '';" in page
