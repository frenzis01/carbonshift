from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_emulation_multi
from run_emulation_multi import (
    DEFAULT_CLIENT_URLS,
    DEFAULT_TASKS,
    _resolve_targets,
    build_capacity_tiers,
)


def test_default_targets_pair_all_tasks_with_three_clients():
    targets = _resolve_targets(None, None, None)

    assert [(target.client_url, target.task) for target in targets] == list(
        zip(DEFAULT_CLIENT_URLS, DEFAULT_TASKS)
    )
    assert [target.qos_profile_id for target in targets] == [None, None, None]


def test_provider_advance_error_includes_json_detail():
    class Response:
        status_code = 503
        text = ""

        @staticmethod
        def json():
            return {
                "detail": {
                    "slot_close_failed": True,
                    "deliveries": [{"peer": "carbonshift-close-slot", "status_code": 503}],
                }
            }

    message = run_emulation_multi._provider_advance_error(Response(), "1/11")

    assert "step 1/11" in message
    assert "slot_close_failed" in message
    assert "carbonshift-close-slot" in message


def test_additional_clients_are_configuration_not_new_runner_branches():
    targets = _resolve_targets(
        ["http://client-a:8100", "http://client-b:8100", "http://client-c:8100"],
        ["ner", "question_answering", "text_generation"],
        ["ner-profile", "qa-profile", "text-profile"],
    )

    assert [target.task for target in targets] == [
        "ner",
        "question_answering",
        "text_generation",
    ]
    assert [target.qos_profile_id for target in targets] == [
        "ner-profile",
        "qa-profile",
        "text-profile",
    ]


def test_single_client_can_be_selected_without_explicit_task_url_pairing():
    targets = _resolve_targets(["http://localhost:8100/"], None, None)

    assert [(target.client_url, target.task) for target in targets] == [
        (DEFAULT_CLIENT_URLS[0], DEFAULT_TASKS[0])
    ]


def test_capacity_tiers_default_to_one_and_one_point_seven_five_times_load():
    assert build_capacity_tiers(60) == [
        {"max_requests": 60, "multiplier": 1.0},
        {"max_requests": 105, "multiplier": 1.5},
        {"max_requests": None, "multiplier": 5.0},
    ]


def test_capacity_tiers_accept_custom_load_factors():
    assert build_capacity_tiers(20, (1.0, 2.0))[1]["max_requests"] == 40


def test_capacity_tiers_round_caps_up_to_preserve_requested_load_fraction():
    tiers = build_capacity_tiers(3)

    assert tiers[0]["max_requests"] == 3
    assert tiers[1]["max_requests"] == 6


@pytest.mark.parametrize(
    ("client_urls", "tasks", "profile_ids", "message"),
    [
        (["http://a:8100", "http://b:8100"], ["ner"], None, "one --task"),
        (["http://a:8100"], ["ner"], ["p1", "p2"], "one --qos-profile-id"),
        (["http://a:8100", "http://a:8100/"], ["ner", "question_answering"], None, "unique"),
    ],
)
def test_invalid_client_task_configuration_is_rejected(
    client_urls, tasks, profile_ids, message
):
    with pytest.raises(ValueError, match=message):
        _resolve_targets(client_urls, tasks, profile_ids)


def test_runner_submits_a_separate_task_plan_to_each_client(monkeypatch):
    submissions = []
    generated_tasks = []
    tier_updates = []
    exported_snapshots = []

    class Response:
        status_code = 200

        def __init__(self, body=None):
            self.body = body or {}

        def raise_for_status(self):
            return None

        def json(self):
            return self.body

    def fake_build_requests(task, *args, **kwargs):
        generated_tasks.append((task, args[4], kwargs["qos_profile_id"]))
        return [{"task": task}]

    def fake_post(url, json=None, timeout=None):
        submissions.append((url, json))
        return Response({"current_slot": 1, "plan_id": len(submissions)})

    def fake_get(url, timeout=None, params=None):
        if url.endswith("/v1/slot"):
            return Response(
                {
                    "current_slot": 0,
                    "slot_start_utc": "2025-01-01T00:00:00+00:00",
                }
            )
        return Response({"task": url})

    monkeypatch.setattr(sys, "argv", [
        "run_emulation_multi.py",
        "--client-url", "http://client-a:8100",
        "--client-url", "http://client-b:8100",
        "--task", "ner",
        "--task", "question_answering",
        "--slots", "1",
        "--per-slot", "1",
        "--seed", "10",
        "--timeout", "0",
        "--no-register",
        "--run-id", "E10",
    ])
    monkeypatch.setenv("CARBONSHIFT_EMULATION_START_EPOCH", "100")
    monkeypatch.setattr(run_emulation_multi, "build_requests", fake_build_requests)
    monkeypatch.setattr(
        run_emulation_multi,
        "force_set_global_capacity_tiers",
        tier_updates.append,
    )
    monkeypatch.setattr(run_emulation_multi.requests, "post", fake_post)
    monkeypatch.setattr(run_emulation_multi.requests, "get", fake_get)
    monkeypatch.setattr(
        run_emulation_multi,
        "export_emulation_snapshot",
        lambda **kwargs: exported_snapshots.append(kwargs) or {
            "summary_relative_path": "20261226/E10_summary.json",
            "snapshot_relative_path": "20261226/E10_snapshot.json",
        },
    )
    monkeypatch.setattr(run_emulation_multi.time, "sleep", lambda _: None)
    monkeypatch.setattr(run_emulation_multi.time, "time", lambda: 145.0)
    monotonic_values = iter((100.0, 145.0))
    monkeypatch.setattr(
        run_emulation_multi.time,
        "monotonic",
        lambda: next(monotonic_values),
    )

    run_emulation_multi.main()

    plan_submissions = [
        (url, body)
        for url, body in submissions
        if url.endswith("/run/send-plan")
    ]
    assert [url for url, _ in plan_submissions] == [
        "http://client-a:8100/run/send-plan",
        "http://client-b:8100/run/send-plan",
    ]
    assert [body["requests"][0]["task"] for _, body in plan_submissions] == [
        "ner",
        "question_answering",
    ]
    assert generated_tasks == [("ner", 10, None), ("question_answering", 11, None)]
    assert tier_updates == [build_capacity_tiers(2)]
    assert [client["label"] for client in exported_snapshots[0]["clients"]] == ["_1", "_2"]
    assert [client["task"] for client in exported_snapshots[0]["clients"]] == [
        "ner",
        "question_answering",
    ]
    assert exported_snapshots[0]["run_id"] == "E10"
    assert exported_snapshots[0]["seed"] == 10
    assert exported_snapshots[0]["total_elapsed_seconds"] == 45.0
    assert exported_snapshots[0]["total_run_elapsed_seconds"] == 45.0
    assert exported_snapshots[0]["threshold_position"] == 0.4
