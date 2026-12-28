"""Pure unit tests for RequestTracker (no HTTP, no carbonshift)."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from app.tracker import RequestTracker, TrackedRequest


def make_tracker(tmp_path, timeout_seconds=1.0) -> RequestTracker:
    return RequestTracker(str(tmp_path / "metrics.jsonl"), timeout_seconds)


def make_ack(**overrides):
    ack = {"status": "scheduled", "scheduled_slot": 3, "eta_seconds": 10.0,
           "flavour": "Balanced", "carbon_cost": 1.5, "baseline_carbon_cost": 3.0,
           "scheduled_at": 1700000000.0}
    ack.update(overrides)
    return ack


def test_on_callback_marks_completed_and_computes_latency(tmp_path):
    tracker = make_tracker(tmp_path)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=2)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, submitted_at, make_ack()))

    found = tracker.on_callback("1", True, {"output": {"generated_text": "hi"}}, None)
    assert found is True

    record = tracker.get("1").to_dict()
    assert record["status"] == "completed"
    assert record["end_to_end_seconds"] >= 2.0
    assert record["late"] is False


def test_to_dict_keeps_the_resolved_qos_profile_id(tmp_path):
    tracker = make_tracker(tmp_path)
    ack = make_ack(qos_profile_id="default-question-answering")
    tracker.add(TrackedRequest(
        "profiled",
        "question_answering",
        30.0,
        datetime.now(timezone.utc),
        ack,
    ))

    assert tracker.get("profiled").to_dict()["qos_profile_id"] == "default-question-answering"


def test_on_callback_marks_late_when_past_deadline(tmp_path):
    tracker = make_tracker(tmp_path)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    tracker.add(TrackedRequest("1", "text_generation", 1.0, submitted_at, make_ack()))

    tracker.on_callback("1", True, {}, None)
    record = tracker.get("1").to_dict()
    assert record["late"] is True


def test_on_callback_for_unknown_id_returns_false(tmp_path):
    tracker = make_tracker(tmp_path)
    assert tracker.on_callback("missing", True, {}, None) is False


def test_on_callback_refreshes_stale_pending_ack(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=2)
    pending_ack = make_ack(status="pending", flavour=None, carbon_cost=None, scheduled_slot=None)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, submitted_at, pending_ack))

    fresh_ack = make_ack(status="completed", flavour="Fast", carbon_cost=0.8)
    monkeypatch.setattr("app.tracker.get_status", lambda request_id: fresh_ack)

    tracker.on_callback("1", True, {}, None)
    record = tracker.get("1").to_dict()
    assert record["flavour"] == "Fast"
    assert record["carbon_cost"] == 0.8


def test_on_callback_does_not_refresh_already_scheduled_ack(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc), make_ack()))

    def boom(request_id):
        raise AssertionError("get_status should not be called when ack is not pending")

    monkeypatch.setattr("app.tracker.get_status", boom)
    assert tracker.on_callback("1", True, {}, None) is True


def test_sweep_timeouts_marks_stale_requests(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path, timeout_seconds=0.1)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    tracker.add(TrackedRequest("1", "ner", 30.0, submitted_at, make_ack()))
    monkeypatch.setattr("app.tracker.get_status", lambda request_id: {"status": "submitted"})

    tracker.sweep_timeouts()
    record = tracker.get("1").to_dict()
    assert record["status"] == "timed_out"

def test_sweep_timeouts_reconciles_completed_scheduler_status(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path, timeout_seconds=6000.0)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=31)
    pending_ack = make_ack(status="pending", flavour=None, carbon_cost=None, scheduled_slot=None)
    tracker.add(TrackedRequest("1", "ner", 30.0, submitted_at, pending_ack))
    monkeypatch.setattr(
        "app.tracker.get_status",
        lambda request_id: make_ack(status="completed", flavour="Fast", carbon_cost=0.8),
    )

    tracker.sweep_timeouts()

    record = tracker.get("1").to_dict()
    assert record["status"] == "completed"
    assert record["success"] is True
    assert record["callback_received_at"] is None
    assert record["flavour"] == "Fast"
    assert record["carbon_cost"] == 0.8
    assert tracker.progress()["requests_completed"] == 1


def test_sweep_timeouts_throttles_scheduler_status_checks(tmp_path, monkeypatch):
    tracker = make_tracker(tmp_path, timeout_seconds=6000.0)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=31)
    tracker.add(TrackedRequest("1", "ner", 30.0, submitted_at, make_ack()))
    calls = []
    monkeypatch.setattr(
        "app.tracker.get_status",
        lambda request_id: calls.append(request_id) or {"status": "dispatched"},
    )

    tracker.sweep_timeouts()
    tracker.sweep_timeouts()

    assert calls == ["1"]


def test_sweep_timeouts_ignores_already_completed(tmp_path):
    tracker = make_tracker(tmp_path, timeout_seconds=0.1)
    submitted_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    tracker.add(TrackedRequest("1", "ner", 30.0, submitted_at, make_ack()))
    tracker.on_callback("1", True, {}, None)

    tracker.sweep_timeouts()
    assert tracker.get("1").to_dict()["status"] == "completed"


def test_summary_groups_by_task_and_flavour(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast")))
    tracker.add(TrackedRequest("2", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast")))
    tracker.on_callback("1", True, {"confidence": 0.8, "quality_score": 0.5}, None)
    tracker.on_callback("2", False, None, "boom")

    summary = tracker.summary()
    group = summary["by_task_flavour"]["text_generation/Fast"]
    assert group["count"] == 2
    assert group["completed"] == 1
    assert group["failed"] == 1
    assert group["confidence"]["avg"] == 0.8


def test_summary_overall_aggregates_across_task_flavour_groups(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast", carbon_cost=1.0, baseline_carbon_cost=2.0)))
    tracker.add(TrackedRequest("2", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Accurate", carbon_cost=3.0, baseline_carbon_cost=3.0)))
    tracker.on_callback("1", True, {}, None)
    tracker.on_callback("2", True, {}, None)

    overall = tracker.summary()["overall"]
    assert overall["count"] == 2
    assert overall["completed"] == 2
    assert overall["carbon_cost"] == 4.0  # a total (1.0 + 3.0) across both flavours, not an average


def test_summary_aggregates_carbon_saving_by_total_baseline_cost(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast", carbon_cost=1.0, baseline_carbon_cost=2.0)))
    tracker.add(TrackedRequest("2", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Accurate", carbon_cost=3.0, baseline_carbon_cost=3.0)))
    tracker.on_callback("1", True, {}, None)
    tracker.on_callback("2", True, {}, None)

    overall = tracker.summary()["overall"]
    # total baseline = 5.0, total cost = 4.0, so overall saving = (5 - 4)/5 * 100 = 20.0%
    assert overall["carbon_saving_pct"] == 20.0


def test_to_dict_computes_carbon_saving_pct(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(carbon_cost=1.5, baseline_carbon_cost=3.0)))

    record = tracker.get("1").to_dict()
    assert record["baseline_carbon_cost"] == 3.0
    assert record["carbon_saving_pct"] == 50.0


def test_on_callback_with_actual_carbon_cost_computes_actual_saving_pct(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(carbon_cost=1.5, baseline_carbon_cost=3.0)))

    tracker.on_callback("1", True, {}, None, actual_carbon_cost=2.0, actual_baseline_carbon_cost=4.0)
    record = tracker.get("1").to_dict()
    assert record["actual_carbon_cost"] == 2.0
    assert record["actual_baseline_carbon_cost"] == 4.0
    assert record["actual_carbon_saving_pct"] == 50.0
    assert record["carbon_saving_pct"] == 50.0  # predicted figures unaffected


def test_callback_replaces_replanned_ack_flavour_and_forecast_cost(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest(
        "1",
        "ner",
        30.0,
        datetime.now(timezone.utc),
        make_ack(flavour="Accurate", carbon_cost=1.0, baseline_carbon_cost=2.0),
    ))

    tracker.on_callback(
        "1",
        True,
        {"flavour": "Balanced"},
        None,
        forecast_carbon_cost=1.5,
    )

    record = tracker.get("1").to_dict()
    assert record["flavour"] == "Balanced"
    assert record["carbon_cost"] == 1.5
    assert record["carbon_saving_pct"] == 25.0
    assert tracker.summary()["by_task_flavour"]["ner/Balanced"]["count"] == 1
    assert "ner/Accurate" not in tracker.summary()["by_task_flavour"]


def test_summary_and_progress_aggregate_actual_carbon_savings(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast", carbon_cost=1.0, baseline_carbon_cost=2.0)))
    tracker.add(TrackedRequest("2", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Accurate", carbon_cost=3.0, baseline_carbon_cost=3.0)))
    # For req 1: actual_carbon = 0.5, actual_baseline = 2.5
    tracker.on_callback("1", True, {}, None, actual_carbon_cost=0.5, actual_baseline_carbon_cost=2.5)
    # For req 2: actual_carbon = 2.0, actual_baseline = 2.5
    tracker.on_callback("2", True, {}, None, actual_carbon_cost=2.0, actual_baseline_carbon_cost=2.5)

    summary = tracker.summary()
    overall = summary["overall"]
    # Predicted saving: total_cost=4.0, total_baseline=5.0 -> (5-4)/5 = 20%
    assert overall["carbon_saving_pct"] == 20.0
    # Actual saving: total_actual_cost=2.5, total_actual_baseline=5.0 -> (5-2.5)/5 = 50%
    assert overall["actual_carbon_saving_pct"] == 50.0
    assert overall["actual_carbon_cost"] == 2.5
    assert overall["actual_baseline_carbon_cost"] == 5.0

    prog = tracker.progress()
    assert prog["avg_carbon_saving_pct"] == 20.0
    assert prog["avg_actual_carbon_saving_pct"] == 50.0


def test_summary_reports_actual_error_sample_count(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest(
        "1",
        "ner",
        30.0,
        datetime.now(timezone.utc),
        make_ack(flavour="Balanced"),
    ))
    tracker.add(TrackedRequest(
        "2",
        "ner",
        30.0,
        datetime.now(timezone.utc),
        make_ack(flavour="Balanced"),
    ))
    tracker.on_callback("1", True, {"actual_error_pct": 12.0}, None)
    tracker.on_callback("2", True, {}, None)

    metrics = tracker.summary()["by_task_flavour"]["ner/Balanced"]

    assert metrics["actual_error_pct_avg"] == 12.0
    assert metrics["actual_error_count"] == 1



def test_summary_reports_actual_error_sample_count_per_task_flavour(tmp_path):
    tracker = make_tracker(tmp_path)
    for request_id in ("1", "2"):
        tracker.add(TrackedRequest(
            request_id,
            "ner",
            30.0,
            datetime.now(timezone.utc),
            make_ack(flavour="Balanced"),
        ))
    tracker.on_callback("1", True, {"actual_error_pct": 12.0}, None)
    tracker.on_callback("2", True, {}, None)

    metrics = tracker.summary()["by_task_flavour"]["ner/Balanced"]

    assert metrics["actual_error_pct_avg"] == 12.0
    assert metrics["actual_error_count"] == 1


def test_to_dict_converts_scheduled_at_to_iso8601(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(scheduled_at=1700000000.0)))

    record = tracker.get("1").to_dict()
    assert record["scheduled_at"] == datetime.fromtimestamp(1700000000.0, tz=timezone.utc).isoformat()


def test_to_dict_scheduled_at_is_none_when_still_pending(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(status="pending", scheduled_slot=None, scheduled_at=None)))

    record = tracker.get("1").to_dict()
    assert record["scheduled_at"] is None


def test_on_callback_exposes_execution_time_from_result(tmp_path):
    tracker = make_tracker(tmp_path)
    submitted_at = datetime.now(timezone.utc)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, submitted_at, make_ack()))

    tracker.on_callback("1", True, {"execution_time_sec": 2.5}, None)
    record = tracker.get("1").to_dict()
    assert record["execution_time_sec"] == 2.5


def test_summary_includes_execution_time_and_carbon_saving_stats(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast", carbon_cost=1.5, baseline_carbon_cost=3.0)))
    tracker.add(TrackedRequest("2", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(flavour="Fast", carbon_cost=1.5, baseline_carbon_cost=3.0)))
    tracker.on_callback("1", True, {"execution_time_sec": 2.0, "baseline_execution_time_sec": 4.0}, None)
    tracker.on_callback("2", True, {"execution_time_sec": 3.0, "baseline_execution_time_sec": 6.0}, None)

    summary = tracker.summary()
    group = summary["by_task_flavour"]["text_generation/Fast"]
    assert group["execution_time_sec"]["avg"] == 2.5
    assert group["baseline_execution_time_sec"]["avg"] == 5.0
    assert group["baseline_execution_time_sec"]["sum"] == 10.0
    assert group["baseline_carbon_cost"] == 6.0
    assert group["carbon_saving_pct"] == 50.0


def test_progress_reports_counts_and_averages(tmp_path):
    tracker = make_tracker(tmp_path)
    tracker.add(TrackedRequest("1", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(carbon_cost=1.5, baseline_carbon_cost=3.0)))
    tracker.add(TrackedRequest("2", "text_generation", 30.0, datetime.now(timezone.utc),
                                make_ack(carbon_cost=1.5, baseline_carbon_cost=3.0)))
    tracker.on_callback("1", True, {"confidence": 0.9, "execution_time_sec": 1.0,
                                    "baseline_execution_time_sec": 2.0}, None)
    tracker.on_callback("2", False, None, "boom")

    progress = tracker.progress()
    assert progress["requests_sent"] == 2
    assert progress["requests_scheduled"] == 2
    assert progress["requests_completed"] == 1
    assert progress["requests_failed"] == 1
    assert progress["avg_confidence"] == 0.9
    assert progress["avg_execution_time_sec"] == 1.0
    assert progress["avg_carbon_saving_pct"] == 50.0