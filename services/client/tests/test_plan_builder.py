"""Profile selection belongs to each generated request, not its executor task."""
from __future__ import annotations

from datetime import datetime, timezone

from app import plan_builder


def test_build_requests_carries_optional_profile_without_replacing_task(monkeypatch):
    monkeypatch.setattr(
        plan_builder,
        "load_examples",
        lambda task, count, seed, source: [
            {"input": {"prompt": str(index)}} for index in range(count)
        ],
    )
    reference = datetime(2026, 1, 1, tzinfo=timezone.utc)

    profiled = plan_builder.build_requests(
        "text_generation",
        total_slots=1,
        per_slot_avg=2,
        slot_minutes=30,
        source="synthetic",
        seed=4,
        pattern="flat",
        reference=reference,
        qos_profile_id="text-generation-calibrated-v1",
    )
    defaulted = plan_builder.build_requests(
        "text_generation",
        total_slots=1,
        per_slot_avg=1,
        slot_minutes=30,
        source="synthetic",
        seed=4,
        pattern="flat",
        reference=reference,
    )

    assert len(profiled) == 2
    assert all(item["task"] == "text_generation" for item in profiled)
    assert all(item["qos_profile_id"] == "text-generation-calibrated-v1" for item in profiled)
    assert "qos_profile_id" not in defaulted[0]


def test_build_requests_generates_reproducible_zero_to_fourteen_slot_deadlines(monkeypatch):
    monkeypatch.setattr(
        plan_builder,
        "load_examples",
        lambda task, count, seed, source: [
            {"input": {"prompt": str(index)}} for index in range(count)
        ],
    )
    reference = datetime(2026, 1, 1, tzinfo=timezone.utc)
    kwargs = {
        "task": "text_generation",
        "total_slots": 1,
        "per_slot_avg": 100,
        "slot_minutes": 30,
        "source": "synthetic",
        "seed": 10,
        "pattern": "flat",
        "reference": reference,
    }

    first = plan_builder.build_requests(**kwargs)
    second = plan_builder.build_requests(**kwargs)

    assert first == second
    slack_slots = set()
    for request in first:
        start_at = datetime.fromisoformat(request["start_at"])
        deadline_at = datetime.fromisoformat(request["deadline_at"])
        slot_start = plan_builder.floor_to_slot(start_at, 30)
        slack = (deadline_at - slot_start).total_seconds() / (30 * 60)
        assert slack.is_integer()
        assert 0 <= slack <= plan_builder.MAX_DEADLINE_SLACK_SLOTS
        slack_slots.add(int(slack))
    assert min(slack_slots) == 0
    assert max(slack_slots) == plan_builder.MAX_DEADLINE_SLACK_SLOTS


def test_sinusoidal_request_start_can_invert_the_daytime_load_wave():
    low_at_night = plan_builder._request_rate_per_slot(
        total_slots=24,
        cycle_slots=24,
        requests_per_slot=20,
    )
    high_at_night = plan_builder._request_rate_per_slot(
        total_slots=24,
        cycle_slots=24,
        requests_per_slot=20,
        inverted=True,
    )

    assert low_at_night[12] > low_at_night[0]
    assert high_at_night[0] > high_at_night[12]


def test_build_requests_accepts_high_at_night_sinusoidal_demand(monkeypatch):
    monkeypatch.setattr(
        plan_builder,
        "load_examples",
        lambda task, count, seed, source: [{"input": {"prompt": str(i)}} for i in range(count)],
    )

    requests = plan_builder.build_requests(
        "text_generation",
        total_slots=24,
        per_slot_avg=10,
        slot_minutes=60,
        source="synthetic",
        seed=1,
        pattern="sinusoidal",
        request_pattern_start="high",
    )

    assert requests
