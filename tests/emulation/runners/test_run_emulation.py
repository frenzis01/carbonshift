"""Emulation's global capacity tiers scale from the average request load."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_emulation import build_capacity_tiers


def test_capacity_tiers_scale_from_requests_per_slot():
    assert build_capacity_tiers(4) == [
        {"max_requests": 4, "multiplier": 1.0},
        {"max_requests": 7, "multiplier": 1.5},
        {"max_requests": None, "multiplier": 5.0},
    ]


def test_capacity_tiers_keep_finite_bounds_increasing_for_small_loads():
    tiers = build_capacity_tiers(1)
    assert tiers == [
        {"max_requests": 1, "multiplier": 1.0},
        {"max_requests": 2, "multiplier": 1.5},
        {"max_requests": None, "multiplier": 5.0},
    ]
    assert tiers[0]["max_requests"] < tiers[1]["max_requests"]


def test_capacity_tiers_round_fractional_caps_up():
    assert build_capacity_tiers(3)[1]["max_requests"] == 6


def test_capacity_tiers_allow_a_custom_average_load_factor():
    assert build_capacity_tiers(20, (1.0, 2.0)) == [
        {"max_requests": 20, "multiplier": 1.0},
        {"max_requests": 40, "multiplier": 1.5},
        {"max_requests": None, "multiplier": 5.0},
    ]
