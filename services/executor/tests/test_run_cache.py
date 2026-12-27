"""Model runs are replayed from the cache instead of being executed again."""
from __future__ import annotations

from app import inference
from app.config import Flavour, Task, settings


def test_cached_runs_are_replayed_for_every_flavour(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "run_cache_path", str(tmp_path / "cache" / "runs.sqlite3"))
    executed: list[str] = []

    def fake_run_single(task, flavour, task_input):
        executed.append(flavour)
        return {
            "output": {"answer": f"{flavour} answer"},
            "model": inference.resolve_model(task, flavour)[1],
            "confidence": 0.5,
            "execution_time_sec": 0.25 if flavour == Flavour.ACCURATE else 0.125,
        }

    monkeypatch.setattr(inference, "_run_single", fake_run_single)
    task_input = {"question": "q", "context": "c"}

    first = inference.run_task(Task.QUESTION_ANSWERING, Flavour.FAST, task_input)
    second = inference.run_task(Task.QUESTION_ANSWERING, Flavour.FAST, task_input)
    accurate = inference.run_task(Task.QUESTION_ANSWERING, Flavour.ACCURATE, task_input)

    assert executed == [Flavour.FAST, Flavour.ACCURATE]
    assert second == first
    assert accurate["output"] == {"answer": "accurate answer"}
    assert accurate["confidence"] == 0.5
    assert accurate["execution_time_sec"] == 0.25

    inference.run_task(Task.QUESTION_ANSWERING, Flavour.FAST, {"question": "other", "context": "c"})
    assert executed[2:] == [Flavour.FAST, Flavour.ACCURATE]
