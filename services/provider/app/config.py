"""Runtime settings for the carbon-intensity provider service.

Environment-variable driven through a single `settings` singleton, with
defaults chosen so the module is importable and unit-testable without any
external service (mirrors `client/app/config.py` and
`executor/app/config.py`).
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _default_generator_cycle_slots() -> int:
    """Use one synthetic day, regardless of the configured slot length."""
    slot_minutes = float(os.environ.get("PROVIDER_SLOT_MINUTES", "60"))
    if slot_minutes <= 0:
        raise ValueError("PROVIDER_SLOT_MINUTES must be greater than zero")
    return max(1, int(round(1440.0 / slot_minutes)))


def _generator_cycle_slots_from_environment() -> int:
    configured = os.environ.get("PROVIDER_GENERATOR_CYCLE_SLOTS", "").strip()
    return int(configured) if configured else _default_generator_cycle_slots()


def _client_urls_from_environment() -> tuple[str, ...]:
    configured = os.environ.get("PROVIDER_CLIENT_URLS", "").strip()
    if not configured:
        configured = os.environ.get("CLIENT_URL", "http://localhost:8100")
    return tuple(url.strip() for url in configured.split(",") if url.strip())


@dataclass
class Settings:
    host: str = os.environ.get("PROVIDER_HOST", "0.0.0.0")
    port: int = int(os.environ.get("PROVIDER_PORT", "9100"))

    # ── role ──────────────────────────────────────────────────────────────
    # "local"  → generate a synthetic forecast in-process (deterministic,
    #            offline, what the scheduler already does internally today).
    # "remote" → poll a real upstream (carbonintensity.org.uk) for forecast
    #            and actual readings. ⚠️ NOT IMPLEMENTED YET — see README.
    #
    # The SAME public contract (INTERFACE.md) is served either way, so
    # carbonshift/client/executor cannot tell which role is behind it.
    role: str = os.environ.get("PROVIDER_ROLE", "local")

    # ── slot discretization ───────────────────────────────────────────────
    # Must match carbonshift's SLOT_DURATION_SECONDS. Note the upstream GB
    # carbon-intensity API is natively half-hourly, so 30 is the only value
    # that maps 1:1 onto the upstream series (see README "Limiti").
    slot_minutes: float = float(os.environ.get("PROVIDER_SLOT_MINUTES", "60"))

    # ── horizon ───────────────────────────────────────────────────────────
    # Number of future slots covered beyond the current slot. The forecast
    # includes the current slot as well, so 24 means 25 points in total.
    forecast_horizon_slots: int = int(os.environ.get("PROVIDER_FORECAST_HORIZON_SLOTS", "24"))

    # ── manual clock / emulation ──────────────────────────────────────────
    # When true, simulated time advances ONLY via POST /v1/admin/advance-slot
    # and this service becomes the single "time master" (see ARCHITECTURE.md
    # §"Chi possiede il tempo"). Never enable in production.
    manual_clock: bool = os.environ.get("PROVIDER_MANUAL_CLOCK", "0") == "1"

    # ── virtual clock origin ──────────────────────────────────────────────
    # Slot index 0 is aligned to a fixed epoch instant shared by every
    # component, so `slot = floor(unix_seconds / slot_duration)` is a pure
    # function of wall-clock time. See ARCHITECTURE.md §"Allineamento slot".
    epoch_iso: str = os.environ.get("PROVIDER_EPOCH", "2020-01-01T00:00:00+00:00")

    # ── local (synthetic) generator ───────────────────────────────────────
    # Defaults mirror the parameters the Rust service passes to
    # `generate_carbon_intensity_forecast` (see bin/service/main.rs).
    generator_seed: int = int(os.environ.get("PROVIDER_GENERATOR_SEED", "26"))
    generator_night_max: float = float(os.environ.get("PROVIDER_GENERATOR_NIGHT_MAX", "160.0"))
    generator_day_min: float = float(os.environ.get("PROVIDER_GENERATOR_DAY_MIN", "70.0"))
    generator_noise_std: float = float(os.environ.get("PROVIDER_GENERATOR_NOISE_STD", "2.0"))
    generator_cycle_slots: int = _generator_cycle_slots_from_environment()
    generator_pattern: str = os.environ.get("PROVIDER_GENERATOR_PATTERN", "sinusoidal")
    generator_request_alignment: str = os.environ.get(
        "PROVIDER_GENERATOR_REQUEST_ALIGNMENT", "in-phase"
    )
    generator_request_pattern_start: str = os.environ.get(
        "PROVIDER_GENERATOR_REQUEST_PATTERN_START", "low"
    )
    generator_phase_shift_fraction: float = float(
        os.environ.get("PROVIDER_GENERATOR_PHASE_SHIFT_FRACTION", "0.25")
    )
    generator_sunrise_fraction: float = float(
        os.environ.get("PROVIDER_GENERATOR_SUNRISE_FRACTION", "0.30")
    )
    generator_sunset_fraction: float = float(
        os.environ.get("PROVIDER_GENERATOR_SUNSET_FRACTION", "0.78")
    )
    generator_transition_slope: float = float(
        os.environ.get("PROVIDER_GENERATOR_TRANSITION_SLOPE", "20.0")
    )

    # ── synthetic "actual" (local role only) ──────────────────────────────
    # A `local` provider has no real measurement to report, so it perturbs
    # its own forecast — exactly the stand-in the client uses today, just
    # moved behind the provider's contract so the client stops doing it.
    actual_jitter_std: float = float(os.environ.get("PROVIDER_ACTUAL_JITTER_STD", "0.05"))

    # ── notification fan-out ──────────────────────────────────────────────
    # Client URLs form the producer group; CarbonShift and the optional
    # executor are consumers. The provider emits notifications in role order
    # with retries — see ARCHITECTURE.md §"Ordine".
    carbonshift_url: str = os.environ.get("CARBONSHIFT_URL", "http://localhost:8080")
    executor_url: str = os.environ.get("EXECUTOR_URL", "")
    client_urls: tuple[str, ...] = _client_urls_from_environment()
    self_base_url: str = os.environ.get("PROVIDER_SELF_BASE_URL", "http://localhost:9100")
    notify_timeout_seconds: float = float(os.environ.get("PROVIDER_NOTIFY_TIMEOUT_SECONDS", "125"))
    notify_max_attempts: int = int(os.environ.get("PROVIDER_NOTIFY_MAX_ATTEMPTS", "3"))
    notify_retry_backoff_seconds: float = float(os.environ.get("PROVIDER_NOTIFY_RETRY_BACKOFF_SECONDS", "1.0"))



settings = Settings()
