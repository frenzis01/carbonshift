"""Tests for the experiment catalogue layered on top of multiple_runs.py."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "scenarios"))

import experiments as ex  # noqa: E402
import multiple_runs as mr  # noqa: E402

# Module constants that apply_experiment() rewrites; restored after each test.
_MUTATED = (
    "INPUT_PATTERNS", "CARBON_PATTERNS", "CARBON_REQUEST_ALIGNMENT",
    "CARBON_PHASE_SHIFT_FRACTION", "REQUEST_PATTERN_START", "FLAVOURS", "PHASES",
    "DEFAULT_PHASES", "BATTERY_ID_PREFIX", "REPEATED_RUNS", "CAPACITY_TIER_FACTORS",
    "ACO_N_ANTS", "ACO_N_ITERATIONS",
)
ONLINE = {
    "2f", "2f_replan", "ant_colony", "bandit", "hazard", "singleton_best",
    "random_slotflav", "random_flav",
}
OFFLINE = {
    "offline_2f", "offline_singleton_best", "offline_singleton_best_accurate",
    "offline_random_slotflav", "offline_random_flav", "hazard", "bandit", "ant_colony",
}


@pytest.fixture(autouse=True)
def restore_module_state():
    saved = {name: getattr(mr, name) for name in _MUTATED}
    yield
    for name, value in saved.items():
        setattr(mr, name, value)


@pytest.fixture
def base_cfg():
    return mr.load_config(mr.CONFIG_PATH)


def _plan(test_id, base_cfg, overrides=()):
    experiment = ex.apply_overrides(ex.get_experiment(test_id), list(overrides))
    mr.apply_experiment(experiment, test_id)
    return list(mr.plan_runs(base_cfg, list(mr.DEFAULT_PHASES), mr.BATTERY_ID_PREFIX))


@pytest.mark.parametrize("test_id", sorted(ex.EXPERIMENTS))
def test_every_catalogue_entry_resolves_to_valid_runs(test_id, base_cfg):
    runs = _plan(test_id, base_cfg)

    assert runs and mr.BATTERY_ID_PREFIX == f"T{test_id}"
    ids = [run["cfg"]["battery_id"] for run in runs]
    assert len(ids) == len(set(ids)), "battery ids must be unique"
    for run in runs:
        cfg = run["cfg"]
        assert set(cfg.get("online_strategies", [])) <= ONLINE
        assert set(cfg.get("additional_strategies", [])) <= OFFLINE
        # A phase must exercise something, otherwise run_battery skips it silently.
        assert cfg.get("batch_sizes") or cfg.get("online_strategies") or cfg.get("additional_strategies")
        if cfg.get("online_strategies"):
            assert cfg.get("online_batch_sizes")


def test_tier_caps_scale_with_each_scenarios_average_load(base_cfg):
    # (test, scenario requests/slot) -> (first cap, second cap), from the test table.
    expected = {
        ("20", 1500): (1500, 3000), ("20", 1800): (1800, 3600), ("20", 2000): (2000, 4000),
        ("21", 1500): (2250, 3000), ("21", 1800): (2700, 3600), ("21", 2000): (3000, 4000),
        ("22", 1500): (1500, 2250), ("22", 1800): (1800, 2700), ("22", 2000): (2000, 3000),
        ("23", 1500): (1500, 2625), ("23", 1800): (1800, 3150), ("23", 2000): (2000, 3500),
    }
    for (test_id, rps), caps in expected.items():
        cfg = _plan(test_id, base_cfg)[0]["cfg"]
        scenario = next(s for s in cfg["scenarios"] if int(s["requests_per_slot"]) == rps)
        tiers = scenario["capacity_tiers"]
        assert (tiers[0]["max_requests"], tiers[1]["max_requests"]) == caps, (test_id, rps)
        assert tiers[2]["max_requests"] is None
        assert [t["multiplier"] for t in tiers] == [1.0, 1.5, 5.0]


def test_experiment_sets_aco_flavours_threshold_and_pattern(base_cfg):
    cfg = _plan("14", base_cfg)[0]["cfg"]
    assert (cfg["aco_n_ants"], cfg["aco_n_iterations"]) == (50, 20)

    runs = _plan("54", base_cfg)
    assert [f["name"] for f in runs[0]["cfg"]["flavours"]] == ["Accurate"]
    scenario = runs[0]["cfg"]["scenarios"][0]
    assert (scenario["input_pattern"], scenario["carbon_pattern"]) == ("flat", "flat")

    thresholds = {run["knobs"]["max_error_threshold"] for run in _plan("40", base_cfg)}
    assert thresholds == {i / 2 for i in range(11)}


def test_full_compare_batch_sizes_and_dp_one_variant(base_cfg):
    default_runs = _plan("30", base_cfg)
    default_by_phase = {run["phase"]: run["cfg"] for run in default_runs}

    assert default_by_phase["dp"]["batch_sizes"] == [4]
    assert default_by_phase["2f"]["online_batch_sizes"] == [200]
    assert set(default_by_phase["2f"]["online_strategies"]) == {"2f", "2f_replan"}
    assert default_by_phase["per_request"]["online_batch_sizes"] == [8]
    assert "bandit" in default_by_phase["per_request"]["online_strategies"]

    dp_one_runs = _plan("30b", base_cfg)
    dp_one = next(run["cfg"] for run in dp_one_runs if run["phase"] == "dp")
    assert dp_one["batch_sizes"] == [1]

    overridden_runs = _plan(
        "30",
        base_cfg,
        [
            "phases.dp.batch_sizes=[2]",
            "phases.2f.online_batch_sizes=[100]",
            "phases.per_request.online_batch_sizes=[6]",
        ],
    )
    overridden_by_phase = {run["phase"]: run["cfg"] for run in overridden_runs}
    assert overridden_by_phase["dp"]["batch_sizes"] == [2]
    assert overridden_by_phase["2f"]["online_batch_sizes"] == [100]
    assert overridden_by_phase["per_request"]["online_batch_sizes"] == [6]


def test_extra_slots_apply_only_to_runs_containing_a_twof_policy(base_cfg, monkeypatch):
    monkeypatch.setattr(mr, "EXTRA_SLOTS_2F", 14)
    runs = _plan("30", base_cfg)

    for run in runs:
        has_twof = bool(
            set(run["cfg"].get("online_strategies", []))
            .union(run["cfg"].get("additional_strategies", []))
            .intersection(mr.TWO_F_STRATEGIES)
        )
        for scenario, original in zip(
            run["cfg"]["scenarios"], base_cfg["scenarios"], strict=True
        ):
            expected_slots = int(original["total_slots"]) + (14 if has_twof else 0)
            assert scenario["total_slots"] == expected_slots
            if has_twof:
                assert scenario["trim_after_slots"] == original["total_slots"]
            else:
                assert "trim_after_slots" not in scenario

    non_twof_offline = mr.PhaseGrid(
        "offline",
        {
            "batch_sizes": [],
            "online_strategies": [],
            "additional_strategies": ["hazard"],
        },
        [{}],
    )
    cfg, _ = mr.build_run_config(
        base_cfg, non_twof_offline, 1, "test", "sinusoidal", "sinusoidal"
    )
    assert cfg["scenarios"][0]["total_slots"] == base_cfg["scenarios"][0]["total_slots"]
    assert "trim_after_slots" not in cfg["scenarios"][0]


def test_parallelism_sweeps_online_phases_but_not_offline(base_cfg):
    parallelisms = {
        run["phase"]: set() for run in _plan("16", base_cfg)
    }
    for run in _plan("16", base_cfg):
        parallelisms[run["phase"]].add(run["knobs"].get("max_batch_solver_parallelism"))
    assert parallelisms["aco"] == parallelisms["per_request"] == {1, 10, 20}

    offline_knobs = [r["knobs"] for r in _plan("30", base_cfg) if r["phase"] == "offline"]
    assert all("max_batch_solver_parallelism" not in k for k in offline_knobs)


def test_set_overrides_fields_and_phase_content(base_cfg):
    runs = _plan(
        "30", base_cfg,
        ["thresholds=2.0", "pattern=PO", "phases.2f.online_batch_sizes=[50,100]", "repetitions=1"],
    )
    assert {run["knobs"]["max_error_threshold"] for run in runs} == {2.0}
    assert {r["cfg"]["scenarios"][0]["carbon_request_alignment"] for r in runs} == {"phase-opposition"}
    twof = next(r["cfg"] for r in runs if r["phase"] == "2f")
    assert twof["online_batch_sizes"] == [50, 100]
    assert mr.REPEATED_RUNS == 1


@pytest.mark.parametrize("bad", ["nonsense=1", "phases.bogus.x=1", "thresholds"])
def test_invalid_overrides_are_rejected(bad):
    with pytest.raises(ValueError):
        ex.apply_overrides(ex.get_experiment("21"), [bad])


def test_unknown_test_index_lists_the_available_ones():
    with pytest.raises(KeyError, match="Available"):
        ex.get_experiment("99")
    assert ex.get_experiment("4") is ex.EXPERIMENTS["04"]


def test_dry_run_prints_summary_and_never_touches_the_repo_files(tmp_path, monkeypatch, capsys):
    config_copy = tmp_path / "battery_config.json"
    shutil.copy(mr.CONFIG_PATH, config_copy)
    before = config_copy.read_bytes()
    monkeypatch.setattr(mr, "CONFIG_PATH", config_copy)
    monkeypatch.setattr(mr.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        mr, "run_battery", lambda: pytest.fail("a dry run must not start the battery")
    )

    assert mr.main(["--test", "21", "--dry-run"]) == 0

    assert config_copy.read_bytes() == before
    output = capsys.readouterr().out
    assert "DRY RUN" in output and "Test 21" in output and "tiers:" in output
    written = sorted(tmp_path.glob("carbonshift_dryrun_*/*/battery_config.json"))
    assert written, "the per-run configs must be written to the temp folder"
    resolved = json.loads(written[0].read_text())
    assert resolved["scenarios"][0]["capacity_tiers"][0]["max_requests"] == 2250


def test_without_test_option_the_module_constants_drive_the_plan(base_cfg):
    runs = list(mr.plan_runs(base_cfg, list(mr.DEFAULT_PHASES), mr.BATTERY_ID_PREFIX))
    assert {run["phase"] for run in runs} == set(mr.DEFAULT_PHASES)
    # No experiment applied: tier layout and ACO settings stay as in the config file.
    assert mr.CAPACITY_TIER_FACTORS is None and mr.ACO_N_ANTS is None
    assert runs[0]["cfg"]["scenarios"][0]["capacity_tiers"] == base_cfg["scenarios"][0]["capacity_tiers"]
