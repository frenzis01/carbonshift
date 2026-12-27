//! HTTP handlers: job submission, status polling, executor callback, health.
//!
//! Every handler is an `async fn` running on the Tokio runtime. Routes and
//! their authentication groups are wired in `service/server.rs`; request and
//! response bodies are in `service/models.rs`; the shared `AppState` is in
//! `service/state.rs`.
//!
//! # Where things are in this file
//! 1. **Small types and helpers** — provider payloads (`AdvanceSlotBody`,
//!    `CloseSlotBody`, `ForecastPoint`, `ObservedPoint`), `api_error`,
//!    `mark_request_scheduled_if_pending` (the lifecycle guard) and
//!    `validate_callback_url` (SSRF guard).
//! 2. **Liveness and administration** — `health`; QoS profile registration and
//!    lookup (`register_qos_profile`, `list_qos_profiles`, `get_qos_profile`);
//!    `force_set_capacity_tiers`.
//! 3. **Admission helpers** — `compute_baseline_carbon_cost`,
//!    `resolve_request_profile`, profile/slot query validation,
//!    `deadline_slot_from_slack`, and the horizon endpoints (`horizon`,
//!    `ready`).
//! 4. **Manual-clock protocol** — `advance_slot` (enter the provider's slot,
//!    store forecast and observed reading) and `close_slot` (flush and wait
//!    for the slot to drain), plus the provider-to-engine slot translation
//!    (`update_slot_epoch_offset`, `to_engine_slot`).
//! 5. **Read-only monitoring** — forecast, stats, carbon intensity,
//!    assignments, slot detail, cost metrics, error history; archive reads go
//!    through `read_archive_blocking` so file I/O never blocks the runtime.
//! 6. **Request lifecycle** — `submit_request` and `admit_request`,
//!    `get_request_status`, `list_request_statuses`, and `executor_callback`
//!    (measured-result correction, forwarding to the caller, archive notify).
//! 7. **Tests** — table-driven checks of the pure helpers; end-to-end route
//!    tests live in `tests/service_api.rs`.
//!
//! Locking rule for handlers: never hold the `tracked` mutex across an
//! `.await` or while calling into `SharedState`. See
//! `rust/CODEBASE_GUIDE.md` for the whole crate.

use std::collections::{HashMap, HashSet};
use std::net::IpAddr;
use std::sync::Arc;
use std::time::Duration;

use axum::Json;
use axum::extract::{Path, Query, State};
use axum::http::StatusCode;
use serde::Deserialize;

use crate::engine::qos::{QosProfile, QosProfileId, TaskKindId};
use crate::engine::types::{
    Assignment, Flavour, Request as EngineRequest, get_capacity_multiplier,
};
use crate::service::archive::{ArchivedRequest, RequestArchive};
use crate::service::models::{
    AssignmentItem, AssignmentsQuery, CallerCallbackPayload, CostMetricsQuery, CostMetricsResponse,
    ErrorHistoryResponse, ExecutorCallbackPayload, HorizonResponse, QosProfileResponse,
    QosProfilesQuery, RegisterQosProfilePayload, RequestStatus, RequestStatusResponse,
    SetCapacityTiersPayload, SlotDetailResponse, SlotErrorItem, SolverTimingResponse,
    StatsResponse, SubmitRequestPayload, TrackedRequestResponse,
};
use crate::service::state::{AppState, ProfileRegistration, ProfileRegistryError, TrackedRequest};

type ApiError = (StatusCode, Json<serde_json::Value>);

/// Payload sent by the provider to announce a starting slot or advance the
/// manual emulation clock with that slot's forecast and observation.
#[derive(Debug, Deserialize)]
pub struct AdvanceSlotBody {
    #[serde(default)]
    pub source: String,
    #[serde(default)]
    pub kind: String,
    pub current_slot: Option<i64>,
    #[serde(default)]
    pub slot_start_utc: Option<String>,
    /// Provider slot length; must match the scheduler's wall-clock slot duration.
    #[serde(default)]
    pub slot_minutes: Option<f64>,
    // observed is a dict with "slot", "observed_at_slot", and "actual" keys
    // the latter being the actual observed carbon intensity.
    #[serde(default)]
    pub observed: Option<ObservedPoint>,
    // forecast is a list of dictionaries of slot + forecast value
    #[serde(default)]
    // pub forecast: Option<std::collections::HashMap<usize, f64>>,
    pub forecast: Option<Vec<ForecastPoint>>,
}

/// Payload sent by the provider after every client has finished submitting
/// work for the current slot.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CloseSlotBody {
    pub current_slot: i64,
    pub slot_minutes: f64,
}

/// One provider forecast value expressed in the provider's global slot space.
#[derive(Debug, Deserialize, Clone)]
pub struct ForecastPoint {
    pub slot: i64,
    pub forecast: f64,
}

/// The measured grid intensity associated with an entered provider slot.
#[derive(Debug, Deserialize, Clone)]
pub struct ObservedPoint {
    pub slot: i64,
    pub observed_at_slot: i64,
    pub actual: f64,
}

/// Inclusive upper slot bound accepted by the carbon-intensity monitoring API.
#[derive(Debug, Deserialize)]
pub struct CarbonIntensityQuery {
    /// Upper bound slot to return. If omitted, use the current virtual slot.
    #[serde(default)]
    pub slot: Option<i32>,
    /// Backwards-compatible alias for the same concept.
    #[serde(default)]
    pub until_slot: Option<i32>,
}

/// Build the common JSON error response used by handlers when input validation,
/// lookup, or runtime operations fail.
fn api_error(status: StatusCode, msg: impl Into<String>) -> ApiError {
    (status, Json(serde_json::json!({ "error": msg.into() })))
}

/// Mark request as scheduled if pending
/// ensures monotonic status progression
fn mark_request_scheduled_if_pending(request: &mut TrackedRequest) {
    // The dispatcher may advance this request while the submit handler is
    // polling for its assignment; never regress a later lifecycle state.
    if request.status == RequestStatus::Pending {
        request.status = RequestStatus::Scheduled;
    }
}

/// Rejects obviously unsafe callback URLs (SSRF guard).
///
/// This is a best-effort check, not a full SSRF defence: it rejects non-
/// http(s) schemes and literal loopback/private/link-local IPs. Hostnames
/// are allowed through as-is (blocking them would make the feature useless
/// for realistic deployments); a production deployment should additionally
/// restrict callback URLs to an operator-configured allowlist of trusted
/// domains, since a hostname can still resolve to an internal address.
fn validate_callback_url(raw: &str, allow_private: bool) -> Result<(), String> {
    let url = reqwest::Url::parse(raw).map_err(|e| format!("invalid callback_url: {e}"))?;
    if url.scheme() != "http" && url.scheme() != "https" {
        return Err("callback_url must use http or https".to_string());
    }
    if allow_private {
        return Ok(());
    }
    // `Url::host()` (unlike `host_str()`) gives IPv6 addresses back parsed
    // and unbracketed, so `[::1]` is correctly recognised as loopback.
    if let Some(host) = url.host() {
        let ip: Option<IpAddr> = match host {
            url::Host::Ipv4(v4) => Some(IpAddr::V4(v4)),
            url::Host::Ipv6(v6) => Some(IpAddr::V6(v6)),
            url::Host::Domain(_) => None,
        };
        if let Some(ip) = ip {
            let is_private = match ip {
                IpAddr::V4(v4) => {
                    v4.is_loopback() || v4.is_private() || v4.is_link_local() || v4.is_unspecified()
                }
                IpAddr::V6(v6) => {
                    // An IPv4-mapped address (::ffff:10.0.0.1) reaches the
                    // IPv4 stack, so judge it by its embedded IPv4 address.
                    if let Some(v4) = v6.to_ipv4_mapped() {
                        v4.is_loopback()
                            || v4.is_private()
                            || v4.is_link_local()
                            || v4.is_unspecified()
                    } else {
                        let first = v6.segments()[0];
                        v6.is_loopback()
                            || v6.is_unspecified()
                            // fc00::/7 unique-local and fe80::/10 link-local.
                            || (first & 0xfe00) == 0xfc00
                            || (first & 0xffc0) == 0xfe80
                    }
                }
            };
            if is_private {
                return Err("callback_url points to a loopback/private address; set \
                     CARBONSHIFT_ALLOW_PRIVATE_CALLBACKS=1 to allow this for local testing"
                    .to_string());
            }
        }
    }
    Ok(())
}

/// `GET /health` liveness probe; it does not report planning-horizon readiness.
pub async fn health() -> &'static str {
    // Liveness is intentionally independent of horizon readiness: this says
    // the process can answer HTTP, not that it should receive new work.
    "ok"
}

/// Register a stable, reusable scheduling and error-budget profile.
///
/// Identical repeated registrations are safe; changing an existing profile
/// requires a new ID so already-created requests are never reinterpreted.
/// This is the `POST /v1/profiles` handler wired in `service::server`.
pub async fn register_qos_profile(
    State(state): State<AppState>,
    Json(body): Json<RegisterQosProfilePayload>,
) -> Result<StatusCode, ApiError> {
    // Parse identifiers at the API boundary so malformed values never enter
    // the registry as strings with inconsistent normalization.
    let profile_id = QosProfileId::parse(body.profile_id)
        .map_err(|error| api_error(StatusCode::BAD_REQUEST, error))?;
    let task_kind = TaskKindId::parse(body.task_kind)
        .map_err(|error| api_error(StatusCode::BAD_REQUEST, error))?;
    let profile = QosProfile {
        profile_id,
        task_kind,
        flavours: body.flavours,
        error_semantics: body.error_semantics,
        max_error_threshold: body.max_error_threshold,
        error_window: body.error_window,
        cumulative_error: body.cumulative_error,
    };

    // The registry treats profiles as immutable snapshots. An identical
    // retry is idempotent, while a caller must choose a new ID to change policy.
    match state.qos_profiles.register(profile.clone()) {
        Ok(ProfileRegistration::Created) => {
            set_prior_samples(&state, &profile, body.estimate_sample_counts);
            state.shared_state.register_profile_error_window(
                profile.profile_id.clone(),
                profile.error_window.clone(),
            );
            if let Some(logger) = &state.profile_metrics_logger {
                logger.log_qos_profile(&profile);
            }
            Ok(StatusCode::NO_CONTENT)
        }
        Ok(ProfileRegistration::AlreadyRegistered) => {
            set_prior_samples(&state, &profile, body.estimate_sample_counts);
            Ok(StatusCode::NO_CONTENT)
        }
        Err(ProfileRegistryError::Invalid(error)) => Err(api_error(StatusCode::BAD_REQUEST, error)),
        Err(ProfileRegistryError::Conflict(profile_id)) => Err(api_error(
            StatusCode::CONFLICT,
            format!("profile_id {profile_id} is already registered with different settings"),
        )),
    }
}

/// Forward the calibration sample counts of a registration to the learner.
fn set_prior_samples(state: &AppState, profile: &QosProfile, samples: HashMap<String, u64>) {
    if let Some(learner) = &state.estimate_learner
        && !samples.is_empty()
    {
        learner.set_prior_samples(profile.profile_id.clone(), samples);
    }
}

/// Feed one successful execution into the learner and plan later batches of
/// its profile with the updated estimates. A no-op unless learning is enabled.
fn learn_from_execution(
    state: &AppState,
    request_id: u64,
    duration_sec: Option<f64>,
    error: Option<f64>,
    baseline_duration_sec: Option<f64>,
) {
    let Some(learner) = &state.estimate_learner else {
        return;
    };
    let Some(assignment) = state.shared_state.get_assignment(request_id) else {
        return;
    };
    let Some(profile) = state.qos_profiles.get(&assignment.qos_profile_id) else {
        return;
    };
    let flavours = learner.observe(
        &profile,
        &assignment.flavour_name,
        duration_sec,
        error,
        baseline_duration_sec,
    );
    state
        .shared_state
        .set_flavour_override(profile.profile_id, flavours);
}

/// List profiles that have assignments. Add `?include_inactive=true` to also
/// retrieve registered policies that no accepted assignment uses yet.
/// Serves `GET /v1/profiles`, as registered by `service::server`.
///
/// Activity is derived from the scheduler's committed assignments rather
/// than stored on the immutable profile definition, so failed execution still
/// counts as active: the scheduler did assign that profile to real work.
pub async fn list_qos_profiles(
    State(state): State<AppState>,
    Query(query): Query<QosProfilesQuery>,
) -> Json<Vec<QosProfileResponse>> {
    // Activity is derived from assignments rather than profile registration:
    // registering a policy alone does not mean it has served any work.
    let assigned_profiles: HashSet<_> = state.shared_state.get_profiles();

    let profiles = state
        .qos_profiles
        .list()
        .into_iter()
        .filter_map(|profile| {
            let active = assigned_profiles.contains(&profile.profile_id);
            (active || query.include_inactive).then_some(QosProfileResponse { profile, active })
        })
        .collect();
    Json(profiles)
}

/// Retrieve one profile by its stable ID and include its current activity state.
/// Serves `GET /v1/profiles/:profile_id`.
pub async fn get_qos_profile(
    State(state): State<AppState>,
    Path(profile_id): Path<String>,
) -> Result<Json<QosProfileResponse>, ApiError> {
    let profile = state
        .qos_profiles
        .get_by_str(&profile_id)
        .map_err(|error| api_error(StatusCode::BAD_REQUEST, error))?
        .ok_or_else(|| api_error(StatusCode::NOT_FOUND, "unknown QoS profile"))?;
    // A profile stays active when its assigned request later fails execution;
    // activity records scheduling use, not successful completion.
    let active = state
        .shared_state
        .get_profiles()
        .contains(&profile.profile_id);
    Ok(Json(QosProfileResponse { profile, active }))
}

/// Replace the shared capacity-tier ladder for all profiles.
///
/// The change affects pricing calculations that start after the replacement.
/// Carbon costs already stored on assignments and submit-time baselines remain
/// unchanged, as do their historical meanings.
/// Handles `PUT /v1/admin/capacity-tiers`.
pub async fn force_set_capacity_tiers(
    State(_state): State<AppState>,
    Json(_body): Json<SetCapacityTiersPayload>,
) -> Result<StatusCode, ApiError> {
    // Capacity tiers should be of the shape
    // [
    //     { "max_requests": 100, "multiplier": 1.0 },
    //     { "max_requests": 200, "multiplier": 1.5 },
    //     { "max_requests": null, "multiplier": 5.0 }
    // ]

    // Each finite max_requests is an inclusive 1-indexed request position.
    // For example, bounds 100 and 200 price positions 1..=100 with tier 1,
    // 101..=200 with tier 2, and 201+ with the final overflow tier. Tier
    // multipliers are applied per request position, not to every request in
    // a slot using the slot's final count.
    if _body.capacity_tiers.is_empty() {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "capacity_tiers must not be empty",
        ));
    }

    let last_index = _body.capacity_tiers.len() - 1;
    let mut previous_max_requests = None;
    let mut previous_multiplier = None;

    for (index, tier) in _body.capacity_tiers.iter().enumerate() {
        if !tier.multiplier.is_finite() || tier.multiplier <= 0.0 {
            return Err(api_error(
                StatusCode::BAD_REQUEST,
                "tier multipliers must be finite and greater than zero",
            ));
        }
        if index == 0 && tier.multiplier != 1.0 {
            return Err(api_error(
                StatusCode::BAD_REQUEST,
                "the first capacity tier must use the baseline multiplier 1.0",
            ));
        }
        if previous_multiplier.is_some_and(|previous| tier.multiplier < previous) {
            return Err(api_error(
                StatusCode::BAD_REQUEST,
                "tier multipliers must not decrease as request positions increase",
            ));
        }
        previous_multiplier = Some(tier.multiplier);

        match tier.max_requests {
            Some(max_requests) => {
                if max_requests <= 0 {
                    return Err(api_error(
                        StatusCode::BAD_REQUEST,
                        "finite max_requests bounds must be greater than zero",
                    ));
                }
                if index == last_index {
                    return Err(api_error(
                        StatusCode::BAD_REQUEST,
                        "the final capacity tier must be the null overflow tier",
                    ));
                }
                if previous_max_requests.is_some_and(|previous| max_requests <= previous) {
                    return Err(api_error(
                        StatusCode::BAD_REQUEST,
                        "finite max_requests bounds must be strictly increasing",
                    ));
                }
                previous_max_requests = Some(max_requests);
            }
            None if index != last_index => {
                return Err(api_error(
                    StatusCode::BAD_REQUEST,
                    "only the final capacity tier may have max_requests: null",
                ));
            }
            None => {}
        }
    }

    // CapacityTier state is shared with the engine through SharedState. The
    // write lock waits for every active worker holding a read snapshot through
    // solve and commit. That makes the update effective between batches while
    // preserving already-committed assignments and their old stored costs.
    // spawn_blocking keeps the wait off the async runtime thread.
    let shared_state = _state.shared_state.clone();
    let tiers = _body.capacity_tiers;
    tokio::task::spawn_blocking(move || shared_state.replace_capacity_tiers(tiers))
        .await
        .map_err(|error| {
            api_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                format!("capacity tier update worker failed: {error}"),
            )
        })?;

    Ok(StatusCode::NO_CONTENT)
}

/// What `arrival_slot` would have cost under the "no carbonshift" baseline:
/// the most-accurate (lowest-error) flavour, executed immediately at
/// arrival with no batching/carbon optimisation. `position` (1-indexed,
/// tracked per arrival slot) mirrors the same capacity-tier repricing an
/// immediate execution would face, so this is comparable to the DP
/// solver's own per-request cost model.
///
/// `flavours` is the request's own resolved flavour set (its task's, or the
/// default task's) — the same set the DP solver chooses among for it, so
/// the baseline and the real assignment are always comparable apples-to-apples.
fn compute_baseline_carbon_cost(
    state: &AppState,
    arrival_slot: i32,
    flavours: &[Flavour],
) -> (f64, f64) {
    // Reserve the next 1-indexed position in the arrival slot. The baseline is
    // calculated at submission time and its position is kept stable even if
    // CarbonShift later moves or re-prices the real assignment.
    let position = {
        let mut counts = state.baseline_slot_counts.lock().unwrap();
        let c = counts.entry(arrival_slot).or_insert(0);
        *c += 1;
        *c
    };
    let carbon = state
        .carbon_forecast
        .read()
        .unwrap()
        .get(arrival_slot as usize)
        .copied()
        .unwrap_or(0.0);
    let capacity_tiers = state.shared_state.capacity_tiers_snapshot();
    let mult = get_capacity_multiplier(&capacity_tiers, position);
    let accurate = flavours
        .iter()
        .min_by(|a, b| a.error.partial_cmp(&b.error).unwrap())
        .expect("task must have at least one flavour");
    let cost = carbon * mult * accurate.duration * state.scheduler.carbon_cost_duration_scale;
    (cost, accurate.duration)
}

/// Resolve the immutable QoS policy snapshot for an incoming submission.
///
/// An explicit profile ID takes precedence; otherwise task kind selects that
/// task's registered default. The task may be supplied in the top-level field
/// or inside the executor payload, but conflicting values are rejected before
/// the request is queued.
fn resolve_request_profile(
    state: &AppState,
    body: &SubmitRequestPayload,
) -> Result<Arc<QosProfile>, ApiError> {
    // Resolve an explicitly named profile first so its task kind can serve as
    // the fallback when the caller omits task information.
    let explicit_profile_id = body
        .qos_profile_id
        .as_deref()
        .map(QosProfileId::parse)
        .transpose()
        .map_err(|error| api_error(StatusCode::BAD_REQUEST, error))?;
    let selected_profile = explicit_profile_id
        .as_ref()
        .map(|profile_id| {
            state
                .qos_profiles
                .get(profile_id)
                .ok_or_else(|| api_error(StatusCode::NOT_FOUND, "unknown QoS profile"))
        })
        .transpose()?;

    // Keep scheduler identity consistent with what the executor will run:
    // payload.task is the executor-facing task selection.
    let payload_task_kind = body
        .payload
        .get("task")
        .map(|value| {
            value.as_str().ok_or_else(|| {
                api_error(
                    StatusCode::BAD_REQUEST,
                    "payload.task must be a string task kind",
                )
            })
        })
        .transpose()?;
    if let (Some(explicit), Some(payload)) = (body.task_kind.as_deref(), payload_task_kind)
        && explicit != payload
    {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "task_kind conflicts with payload.task",
        ));
    }
    let requested_task_kind = body
        .task_kind
        .as_deref()
        .or(payload_task_kind)
        .map(TaskKindId::parse)
        .transpose()
        .map_err(|error| api_error(StatusCode::BAD_REQUEST, error))?;
    let task_kind = if let Some(task_kind) = requested_task_kind {
        task_kind
    } else if let Some(profile) = &selected_profile {
        profile.task_kind.clone()
    } else {
        TaskKindId::parse("text_generation").unwrap()
    };

    // Without an explicit ID, choose the deterministic default profile for
    // the resolved task kind.
    let profile = match selected_profile {
      Some(profile) => profile,
      None => state
         .qos_profiles
         .default_for_task_kind(&task_kind)
         .ok_or_else(|| {
            api_error(
               StatusCode::BAD_REQUEST,
               format!(
                  "task kind {task_kind} has no default profile; register and select a QoS profile"
               ),
            )
         })?,
   };
    if profile.task_kind != task_kind {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            format!(
                "QoS profile {} is for task kind {}, not {}",
                profile.profile_id, profile.task_kind, task_kind
            ),
        ));
    }
    Ok(Arc::new(profile))
}

/// Resolve the optional profile filter used by assignment and metric endpoints.
/// `None` means the caller requested fleet-wide data; an unknown ID is an API
/// error rather than silently returning an empty result.
fn resolve_profile_query(
    state: &AppState,
    query: &AssignmentsQuery,
) -> Result<Option<QosProfile>, ApiError> {
    resolve_profile_id_query(state, query.qos_profile_id.as_deref())
}

fn resolve_profile_id_query(
    state: &AppState,
    raw_profile_id: Option<&str>,
) -> Result<Option<QosProfile>, ApiError> {
    let Some(profile_id) = raw_profile_id
        .map(QosProfileId::parse)
        .transpose()
        .map_err(|error| api_error(StatusCode::BAD_REQUEST, error))?
    else {
        return Ok(None);
    };
    state
        .qos_profiles
        .get(&profile_id)
        .map(Some)
        .ok_or_else(|| api_error(StatusCode::NOT_FOUND, "unknown QoS profile"))
}

/// Validate a caller-provided, zero-based inclusive slot interval against the
/// finite planning horizon before any archive or assignment reads occur.
fn validate_slot_range(from: i32, to: i32, total_slots: i32) -> Result<(), ApiError> {
    if total_slots <= 0 {
        return Err(api_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "Planning horizon must contain at least one slot",
        ));
    }
    if from < 0 || to < 0 {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "`from_slot` and `to_slot` must be >= 0",
        ));
    }
    if from > to {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "`from_slot` cannot be greater than `to_slot`",
        ));
    }
    if from >= total_slots || to >= total_slots {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "`from_slot` or `to_slot` exceeds the planning horizon",
        ));
    }
    Ok(())
}

/// Snapshot the finite planning horizon and derive the readiness fraction
/// shared by `/v1/horizon` and `/ready`.
fn compute_horizon(state: &AppState) -> HorizonResponse {
    let current_slot = state.shared_state.get_current_slot();
    let total_slots = state.scheduler.total_slots.max(1);
    let used_fraction = (current_slot as f64 / total_slots as f64).clamp(0.0, 1.0);
    HorizonResponse {
        current_slot,
        total_slots,
        used_fraction,
        near_exhaustion: used_fraction >= state.service_cfg.horizon_ready_threshold,
    }
}

/// Convert a relative deadline duration into the latest local slot allowed
/// for a request.
///
/// The slack starts at the request's resolved arrival slot, not at the
/// scheduler's possibly older current slot. This matters during manual-clock
/// emulation, where CarbonShift receives requests for K+1 before its clock
/// advances from K. The result is clamped to the finite planning horizon.
fn deadline_slot_from_slack(
    arrival_slot: i32,
    deadline_seconds: f64,
    slot_duration_secs: f64,
    total_slots: i32,
) -> i32 {
    let slots_ahead = ((deadline_seconds / slot_duration_secs).ceil() as i32).max(0);
    arrival_slot
        .saturating_add(slots_ahead)
        .min(total_slots - 1)
}

/// `GET /v1/horizon` — how much of the finite planning horizon has elapsed.
pub async fn horizon(State(state): State<AppState>) -> Json<HorizonResponse> {
    Json(compute_horizon(&state))
}

/// `GET /ready` — readiness probe: `503` once the horizon is nearly
/// exhausted, so an orchestrator stops routing new traffic here and can
/// roll a replacement instance (see notes/PROJECT_DOCUMENTATION.md).
pub async fn ready(State(state): State<AppState>) -> (StatusCode, Json<HorizonResponse>) {
    let h = compute_horizon(&state);
    // Readiness turns false before exhaustion so an orchestrator can stop
    // sending new traffic; liveness remains available during that transition.
    let status = if h.near_exhaustion {
        StatusCode::SERVICE_UNAVAILABLE
    } else {
        StatusCode::OK
    };
    (status, Json(h))
}

/// `POST /v1/admin/advance-slot` — enter the provider's announced slot in
/// manual-clock mode, update its forecast/observation, and hand already-due
/// assignments to the executor. The provider closes the previous slot through
/// `close_slot` before issuing this transition.
///
/// The JSON body carries the provider's current global slot, optional observed
/// reading, and forecast window. Observations correct committed costs after
/// execution; they are kept separate from the forecast used for scheduling.
pub async fn advance_slot(
    State(state): State<AppState>,
    // We must have a real body struct carrying slot, observed, forecast and current_slot, all #[serde(default)]
    Json(body): Json<AdvanceSlotBody>,
) -> Result<Json<serde_json::Value>, ApiError> {
    // Only the provider should move the emulated clock. Rejecting this call
    // outside manual-clock mode prevents a test protocol from altering a live
    // scheduler whose time is driven by wall clock.
    if !state.scheduler.manual_clock {
        return Err(api_error(
            StatusCode::CONFLICT,
            "MANUAL_CLOCK is not enabled on this instance",
        ));
    }
    // Fail loudly if we cannot set the offset.
    let Some(provider_slot) = body.current_slot else {
        tracing::error!("Current slot is not provided in the request body");
        return Err(api_error(
            StatusCode::CONFLICT,
            "Current slot is not provided in the request body",
        ));
    };
    if let Some(provider_slot_minutes) = body.slot_minutes {
        let provider_slot_duration_secs = provider_slot_minutes * 60.0;
        if !provider_slot_duration_secs.is_finite()
            || (provider_slot_duration_secs - state.scheduler.effective_slot_duration_secs).abs()
                > 1e-6
        {
            return Err(api_error(
                StatusCode::CONFLICT,
                format!(
                    "provider slot length ({provider_slot_minutes} minutes) does not match \
                     CarbonShift slot duration ({} seconds)",
                    state.scheduler.effective_slot_duration_secs
                ),
            ));
        }
    }

    // The provider uses global slot numbers while the engine uses a local
    // horizon beginning at zero. Learn their fixed offset on the first call,
    // then translate every later provider slot through it.
    let slot_epoch_offset = update_slot_epoch_offset(&state, provider_slot)
        .map_err(|error| api_error(StatusCode::CONFLICT, error))?;
    let target_slot = to_engine_slot(provider_slot, slot_epoch_offset).ok_or_else(|| {
        api_error(
            StatusCode::CONFLICT,
            "provider slot is outside the engine range",
        )
    })?;
    if let Some(slot_start_utc) = &body.slot_start_utc {
        let boundary = chrono::DateTime::parse_from_rfc3339(slot_start_utc)
            .map_err(|error| {
                api_error(
                    StatusCode::BAD_REQUEST,
                    format!("slot_start_utc must be an RFC 3339 timestamp: {error}"),
                )
            })?
            .with_timezone(&chrono::Utc);
        state
            .set_slot_time_anchor(target_slot, boundary.into())
            .map_err(|error| api_error(StatusCode::BAD_REQUEST, &error))?;
    }

    // The first provider message is an announce, not a rollover: it aligns
    // provider/engine numbering and supplies current readings without moving
    // the engine clock a second time.
    if body.kind == "announce" {
        // Sync: the engine is already at the target (0). Do NOT advance. We only update the forecast
        if state.shared_state.get_current_slot() != target_slot {
            tracing::warn!(
                current_slot = state.shared_state.get_current_slot(),
                target_slot,
                "engine slot does not match the target slot on announce"
            );
            // fail loudly
            return Err(api_error(
                StatusCode::CONFLICT,
                "engine slot does not match the target slot on announce",
            ));
        }
    } else {
        tracing::debug!(
            from = state.shared_state.get_current_slot(),
            to = target_slot,
            provider_slot,
            "advancing the engine slot"
        );
        let new_slot = crate::engine::scheduler::advance_to_next_slot(
            &state.shared_state,
            state.scheduler.total_slots,
            state.scheduler.effective_slot_duration_secs,
        );
        if new_slot != target_slot {
            tracing::warn!(
                new_slot,
                target_slot,
                "engine slot disagrees with the announced slot"
            );
        }
    }

    let current_slot = state.shared_state.get_current_slot();

    // Keep measured current-slot intensity separate from forecast values.
    // Callback correction can then reprice completed work without destroying
    // the forecast that the optimizer used when it made the assignment.
    if let Some(observed) = &body.observed {
        // Set actual carbon intensity for the current slot, so that we can adjust
        // in executor callbacks the carbon intensity and the carbon cost.

        // The reading must belong to the slot being entered. Both numbers
        // are compared in the engine's local slot space.
        if to_engine_slot(observed.slot, slot_epoch_offset) != Some(target_slot) {
            tracing::warn!(
                observed_slot = observed.slot,
                target_slot,
                "observed reading does not belong to the slot being entered"
            );
        }
        state
            .actual_carbon_intensity
            .lock()
            .unwrap()
            .insert(target_slot, observed.actual);
        // The scheduler may plan the current slot with the measured value,
        // but the shared forecast is left untouched: the executor-callback
        // correction is the ratio actual/forecast and needs the original.
        state
            .shared_state
            .set_observed_intensity(target_slot, observed.actual);
    }

    // Convert provider slot indices to local engine indices and update only
    // points inside the finite planning horizon.
    if let Some(forecast) = &body.forecast {
        // Update the forecast for the next K(=24) slots in the state.carbon_forecast hashmap.
        let mut carbon_forecast = state.carbon_forecast.write().unwrap();
        for point in forecast {
            let idx = point.slot.saturating_sub(i64::from(slot_epoch_offset));
            // range check for subtraction
            if idx < 0 {
                tracing::warn!(
                    slot = point.slot,
                    offset = slot_epoch_offset,
                    "forecast point precedes the engine horizon; skipping"
                );
                continue;
            } // before our horizon
            let idx = idx as usize;
            if idx < carbon_forecast.len() {
                carbon_forecast[idx] = point.forecast;
            }
        }
    }

    // Do not acknowledge the transition before assignment solving and due
    // dispatch have had a chance to finish. Execution callbacks are drained
    // separately by `close_slot`, not by this clock-advance endpoint.
    let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    // Wait until all pending requests are solved and any request due at or before current_slot
    // has been dispatched to the executor.
    loop {
        let dispatchable_request_ids: HashSet<u64> = {
            let guard = state.tracked.lock().unwrap();
            guard
                .iter()
                .filter_map(|(request_id, tracked)| {
                    matches!(
                        tracked.status,
                        RequestStatus::Pending | RequestStatus::Scheduled
                    )
                    .then_some(*request_id)
                })
                .collect()
        };
        let due_assignments = state
            .shared_state
            .assignments_for_ids_due_by(&dispatchable_request_ids, current_slot);
        let still_dispatching =
            state.shared_state.get_pending_count() > 0 || !due_assignments.is_empty();
        if !still_dispatching || tokio::time::Instant::now() >= deadline {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    Ok(Json(serde_json::json!({ "current_slot": current_slot })))
}

/// `POST /v1/admin/close-slot` — synchronously close the provider's active slot.
///
/// The provider calls this only after all clients have returned their tick
/// responses for the slot. This handler does not make a callback to the
/// provider or advance CarbonShift's clock: it keeps the HTTP request open
/// while it closes admission, asks the scheduler loop to flush its existing
/// partial-batch path, and polls until the slot is drained. Executor callbacks
/// arrive independently at `executor_callback` while this request is waiting.
///
/// A successful response means requests arriving in this slot have been
/// assigned and all assignments due in this slot have been dispatched and
/// have terminal executor callbacks (when an executor is configured). A
/// dispatch failure or timeout returns `503`, so the provider must not advance.
pub async fn close_slot(
    State(state): State<AppState>,
    Json(body): Json<CloseSlotBody>,
) -> Result<Json<serde_json::Value>, ApiError> {
    if !state.scheduler.manual_clock {
        return Err(api_error(
            StatusCode::CONFLICT,
            "MANUAL_CLOCK is not enabled on this instance",
        ));
    }
    let provider_slot_duration_secs = body.slot_minutes * 60.0;
    if !provider_slot_duration_secs.is_finite()
        || (provider_slot_duration_secs - state.scheduler.effective_slot_duration_secs).abs() > 1e-6
    {
        return Err(api_error(
            StatusCode::CONFLICT,
            format!(
                "provider slot length ({} minutes) does not match CarbonShift slot duration ({} seconds)",
                body.slot_minutes, state.scheduler.effective_slot_duration_secs
            ),
        ));
    }

    let slot_epoch_offset = *state.slot_epoch_offset.lock().unwrap();
    let slot_epoch_offset = slot_epoch_offset.ok_or_else(|| {
        api_error(
            StatusCode::CONFLICT,
            "provider slot offset is not initialized",
        )
    })?;
    let engine_slot = to_engine_slot(body.current_slot, slot_epoch_offset).ok_or_else(|| {
        api_error(
            StatusCode::CONFLICT,
            "provider slot is outside the engine range",
        )
    })?;
    if engine_slot < 0 || engine_slot >= state.scheduler.total_slots {
        return Err(api_error(
            StatusCode::CONFLICT,
            "provider slot is outside the engine horizon",
        ));
    }
    if state.shared_state.get_current_slot() != engine_slot {
        return Err(api_error(
            StatusCode::CONFLICT,
            format!(
                "cannot close engine slot {engine_slot}; CarbonShift is at {}",
                state.shared_state.get_current_slot()
            ),
        ));
    }

    // Publish the admission fence before requesting a flush. `submit_request`
    // checks this same fence while enqueueing, so no request for this slot can
    // be accepted after the provider's client acknowledgements and race behind
    // the flush.
    {
        let mut closed_through = state.closed_through_slot.lock().unwrap();
        if engine_slot < *closed_through {
            return Err(api_error(
                StatusCode::CONFLICT,
                format!("engine slot {engine_slot} is already behind the close-slot barrier"),
            ));
        }
        *closed_through = engine_slot;
    }
    // This wakes the scheduler's existing partial-batch flush condition. It
    // intentionally leaves current_slot and virtual time unchanged.
    state.shared_state.request_pending_flush(engine_slot);

    // The provider's POST remains pending during this loop. Callback traffic
    // uses separate requests to this service and marks each job terminal;
    // there is no follow-up callback from CarbonShift to the provider.
    let timeout_deadline = tokio::time::Instant::now()
        + Duration::from_secs(state.service_cfg.slot_close_drain_timeout_secs);
    loop {
        let (
            unscheduled,
            due_assignment_count,
            dispatching,
            dispatch_failed,
            callbacks_pending,
            callback_count,
        ) = {
            let tracked_by_id: HashMap<u64, (i32, RequestStatus, bool)> = {
                let tracked = state.tracked.lock().unwrap();
                tracked
                    .iter()
                    .map(|(request_id, request)| {
                        (
                            *request_id,
                            (
                                request.arrival_slot,
                                request.status,
                                request.executor_callback_received,
                            ),
                        )
                    })
                    .collect()
            };
            let tracked_ids: HashSet<_> = tracked_by_id.keys().copied().collect();
            let assigned_ids = state.shared_state.get_assigned_request_ids(&tracked_ids);
            let due_assignments = state.shared_state.get_assignments_due_by(engine_slot);

            // Include every accepted request that arrived in or before the
            // closing slot: a solver may legally schedule it in a later slot,
            // but it still must not be left pending when the slot is closed.
            let unscheduled = tracked_by_id
                .iter()
                .filter(|(request_id, (arrival_slot, _, _))| {
                    *arrival_slot <= engine_slot && !assigned_ids.contains(request_id)
                })
                .count();
            // Only work due by this boundary must finish before advancing.
            // Later assignments remain queued for their own slot transitions.
            let dispatching = due_assignments
                .iter()
                .filter(|assignment| {
                    tracked_by_id
                        .get(&assignment.request_id)
                        .is_none_or(|(_, status, _)| {
                            matches!(*status, RequestStatus::Pending | RequestStatus::Scheduled)
                        })
                })
                .count();
            // A terminal dispatch failure is not an executor completion. Fail
            // the barrier explicitly instead of counting it as a callback.
            let dispatch_failed = due_assignments.iter().any(|assignment| {
                tracked_by_id.get(&assignment.request_id).is_some_and(
                    |(_, status, callback_received)| {
                        *status == RequestStatus::Failed && !callback_received
                    },
                )
            });
            // In dry-run mode there is no external executor and therefore no
            // callback to await; successful dispatch is the terminal action.
            let callbacks_pending = if state.service_cfg.executor_url.is_some() {
                due_assignments
                    .iter()
                    .filter(|assignment| {
                        tracked_by_id.get(&assignment.request_id).is_none_or(
                            |(_, status, callback_received)| {
                                !callback_received
                                    || !matches!(
                                        *status,
                                        RequestStatus::Completed | RequestStatus::Failed
                                    )
                            },
                        )
                    })
                    .count()
            } else {
                0
            };
            let callback_count = due_assignments
                .iter()
                .filter(|assignment| {
                    tracked_by_id.get(&assignment.request_id).is_some_and(
                        |(_, status, callback_received)| {
                            *callback_received
                                && matches!(
                                    *status,
                                    RequestStatus::Completed | RequestStatus::Failed
                                )
                        },
                    )
                })
                .count();
            (
                unscheduled,
                due_assignments.len(),
                dispatching,
                dispatch_failed,
                callbacks_pending,
                callback_count,
            )
        };

        if dispatch_failed {
            return Err(api_error(
                StatusCode::SERVICE_UNAVAILABLE,
                format!("slot {engine_slot} has an assignment that failed to dispatch"),
            ));
        }
        // This is the close-slot acknowledgement consumed by the provider.
        // Report only after scheduling, dispatch, and callback barriers pass.
        if unscheduled == 0 && dispatching == 0 && callbacks_pending == 0 {
            // The admission fence and drain barrier prove that no accepted
            // work can still create an assignment or callback for this slot.
            state.shared_state.advance_settled_through_slot(engine_slot);
            return Ok(Json(serde_json::json!({
                "current_slot": body.current_slot,
                "closed": true,
                "assignments": due_assignment_count,
                "callbacks": callback_count,
            })));
        }
        if tokio::time::Instant::now() >= timeout_deadline {
            return Err(api_error(
                StatusCode::SERVICE_UNAVAILABLE,
                format!(
                    "slot {engine_slot} did not drain before timeout \
                     (unscheduled={unscheduled}, dispatching={dispatching}, \
                     callbacks_pending={callbacks_pending})"
                ),
            ));
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

/// Establish or return the fixed provider-to-engine slot-number offset.
///
/// Called by `advance_slot` before it translates provider indices. The first
/// message anchors the provider's global slot to CarbonShift's current local
/// slot; later messages reuse that same mapping instead of recalculating it.
///
/// The provider sends `i64` slot numbers while the engine horizon is `i32`,
/// so every translation is checked instead of truncated.
fn update_slot_epoch_offset(state: &AppState, slot_0: i64) -> Result<i32, String> {
    let mut offset = state.slot_epoch_offset.lock().unwrap();
    if let Some(existing) = *offset {
        return Ok(existing);
    }
    let engine_slot = i64::from(state.shared_state.get_current_slot());
    let learned = slot_0
        .checked_sub(engine_slot)
        .and_then(|difference| i32::try_from(difference).ok())
        .ok_or_else(|| format!("provider slot {slot_0} is outside the supported slot range"))?;
    *offset = Some(learned);
    tracing::info!("Slot epoch offset set to {learned}");
    Ok(learned)
}

/// Translate a provider slot number to an engine slot, or `None` when the
/// result does not fit the engine's `i32` slot range.
fn to_engine_slot(provider_slot: i64, offset: i32) -> Option<i32> {
    provider_slot
        .checked_sub(i64::from(offset))
        .and_then(|slot| i32::try_from(slot).ok())
}

/// `GET /v1/carbon-forecast` — the shared forecast indexed by engine slot.
/// The provider updates it through the advance-slot request's `forecast` field;
/// measured values are stored separately through its `observed` field.
pub async fn carbon_forecast(State(state): State<AppState>) -> Json<serde_json::Value> {
    Json(serde_json::json!({ "forecast": *state.carbon_forecast }))
}

/// `GET /v1/stats` — counts of tracked requests by lifecycle status.
pub async fn stats(State(state): State<AppState>) -> Result<Json<StatsResponse>, ApiError> {
    let (mut stats, live_request_ids) = {
        let guard = state.tracked.lock().unwrap();
        let mut s = StatsResponse {
            total: guard.len(),
            ..Default::default()
        };
        for t in guard.values() {
            match t.status {
                RequestStatus::Pending => s.pending += 1,
                RequestStatus::Scheduled => s.scheduled += 1,
                RequestStatus::Dispatched => s.dispatched += 1,
                RequestStatus::Completed => s.completed += 1,
                RequestStatus::Failed => s.failed += 1,
            }
        }
        let live_request_ids = guard.keys().copied().collect::<HashSet<_>>();
        (s, live_request_ids)
    };

    // Archive and live rows overlap between append and eviction. Count an ID
    // only once, preferring the live lifecycle state during that interval.
    for r in read_archived_requests(&state).await? {
        if live_request_ids.contains(&r.request.request_id) {
            continue;
        }
        stats.total += 1;
        match r.request.status {
            RequestStatus::Pending => stats.pending += 1,
            RequestStatus::Scheduled => stats.scheduled += 1,
            RequestStatus::Dispatched => stats.dispatched += 1,
            RequestStatus::Completed => stats.completed += 1,
            RequestStatus::Failed => stats.failed += 1,
        }
    }

    let g = state.shared_state.get_global_error_stats();
    stats.global_error_count = g.count;
    stats.global_error_avg = if g.count > 0 { Some(g.avg) } else { None };
    stats.solver_strategy = Some(state.scheduler.solver_strategy.clone());
    stats.configured_batch_size = Some(state.scheduler.configured_batch_size);
    stats.cumulative_executor_time_sec = Some(*state.cumulative_executor_time_sec.lock().unwrap());
    if let Some(learner) = &state.estimate_learner {
        stats.estimate_learning = true;
        stats.learned_estimates = Some(learner.snapshot());
    }
    if let Some(reader) = state.scheduler_statistics.as_ref() {
        let timing = reader.snapshot();
        stats.fallback_assigned_count = Some(timing.fallback_assigned_count);
        stats.solver_timing = Some(SolverTimingResponse {
            solver_runs: timing.solver_runs,
            cumulative_solver_time_ms: timing.total_solver_time_ms,
            avg_solver_ms_per_batch: timing.avg_solver_ms_per_batch,
            avg_solver_ms_per_solver_input_request: timing.avg_solver_ms_per_solver_input_request,
            average_batch_size: timing.avg_solver_batch_size,
            min_batch_size: timing.min_solver_batch_size,
            max_batch_size: timing.max_solver_batch_size,
        });
    }
    Ok(Json(stats))
}

/// `GET /v1/carbon_intensity` — the carbon intensity up to a requested slot,
/// both forecast and actual values.
///
/// Use this to inspect the original forecast the scheduler planned against and
/// the actual value the client later reported for each slot.
/// Example response:
/// ```json
/// [
///   {"slot": 0, "forecast": 123.45, "actual": 120.12},
///   {"slot": 1, "forecast": 132.56, "actual": 130.11},
///   {"slot": 2, "forecast": 141.23, "actual": null}
/// ]
/// ```
pub async fn carbon_intensity(
    State(state): State<AppState>,
    Query(query): Query<CarbonIntensityQuery>,
) -> Json<Vec<serde_json::Value>> {
    // `slot` is the preferred query parameter; `until_slot` remains an alias
    // for existing dashboards and scripts.
    let upper = query
        .slot
        .or(query.until_slot)
        .unwrap_or_else(|| state.shared_state.get_current_slot());
    let upper = upper.max(0);
    let forecast = state.carbon_forecast.as_ref();
    let actual = state.actual_carbon_intensity.lock().unwrap();

    // Return a dense series through the requested slot. Missing forecast
    // points are represented as zero and missing observations as JSON null.
    let rows = (0..=upper)
        .map(|slot| {
            let forecast_ci = forecast
                .read()
                .unwrap()
                .get(slot as usize)
                .copied()
                .unwrap_or(0.0);
            let actual_ci = actual.get(&slot).copied();
            serde_json::json!({
                "slot": slot,
                "forecast": forecast_ci,
                "actual": actual_ci,
            })
        })
        .collect();

    Json(rows)
}

// ─── Fine-grained monitoring endpoints ─────────────────────

/// `GET /v1/assignments` — list assignments globally or for one QoS profile.
///
/// Supports query filters:
/// - `from_slot`: minimum scheduled slot (inclusive)
/// - `to_slot`: maximum scheduled slot (inclusive)
/// - `flavour`: filter by flavour name (e.g. "Fast", "Balanced", "Accurate")
/// - `qos_profile_id`: stable profile ID
///
/// Slot/profile filters are applied by the shared-state index before rows are cloned.
pub async fn get_assignments(
    State(state): State<AppState>,
    Query(query): Query<AssignmentsQuery>,
) -> Result<Json<Vec<AssignmentItem>>, ApiError> {
    // Resolve the profile before reading assignments so a
    // misspelled profile is reported as an API error, not an empty list.
    let profile = resolve_profile_query(&state, &query)?;
    // Slot IDs are zero-based and the planning horizon is finite. Use that
    // domain range when callers omit bounds; an inverted explicit range is
    // treated as an empty result by the indexed query below.
    let from = query.from_slot.unwrap_or(0);
    let to = query
        .to_slot
        .unwrap_or(state.scheduler.total_slots.saturating_sub(1));
    validate_slot_range(from, to, state.scheduler.total_slots)?;
    let assignments = state.shared_state.get_assignments_in_range(
        Some(from),
        Some(to),
        profile.as_ref().map(|profile| &profile.profile_id),
    );

    // Only the intersection with settled slots could already be archived.
    // If `from` is beyond the watermark, skip opening/scanning the file.
    let archive_to = to.min(state.shared_state.get_settled_through_slot());
    let archived = if from <= archive_to {
        read_archived_assignments(&state, from, archive_to).await?
    } else {
        Vec::new()
    };

    // Prefer a live row if append succeeded but eviction has not yet run.
    let mut by_id: HashMap<u64, AssignmentItem> = assignments
        .into_iter()
        .filter(|assignment| {
            query
                .flavour
                .as_ref()
                .is_none_or(|flavour| &assignment.flavour_name == flavour)
        })
        .map(assignment_item)
        .map(|item| (item.request_id, item))
        .collect();
    for item in archived {
        let matches_profile = profile
            .as_ref()
            .is_none_or(|profile| item.qos_profile_id == profile.profile_id.to_string());
        let matches_flavour = query
            .flavour
            .as_ref()
            .is_none_or(|flavour| &item.flavour_name == flavour);
        if matches_profile && matches_flavour {
            by_id.entry(item.request_id).or_insert(item);
        }
    }

    let mut items: Vec<_> = by_id.into_values().collect();
    items.sort_by_key(|item| (item.scheduled_slot, item.request_id));

    Ok(Json(items))
}

fn assignment_item(assignment: Assignment) -> AssignmentItem {
    AssignmentItem {
        request_id: assignment.request_id,
        qos_profile_id: assignment.qos_profile_id.to_string(),
        scheduled_slot: assignment.scheduled_slot,
        flavour_name: assignment.flavour_name,
        carbon_cost: assignment.carbon_cost,
        error: assignment.error,
        flavour_duration: assignment.flavour_duration,
        arrival_slot: assignment.arrival_slot,
        deadline_slot: assignment.deadline_slot,
        assignment_time: assignment.assignment_time,
    }
}

/// Run a synchronous archive scan on Tokio's blocking pool.
///
/// The archive is a JSONL file read line by line; doing that on an async
/// worker thread would stall every other request while a large history loads.
async fn read_archive_blocking<T, F>(archive: Arc<RequestArchive>, read: F) -> std::io::Result<T>
where
    T: Send + 'static,
    F: FnOnce(&RequestArchive) -> std::io::Result<T> + Send + 'static,
{
    tokio::task::spawn_blocking(move || read(&archive))
        .await
        .map_err(|join_error| std::io::Error::other(join_error.to_string()))?
}

async fn read_archived_assignments(
    state: &AppState,
    from_slot: i32,
    to_slot: i32,
) -> Result<Vec<AssignmentItem>, ApiError> {
    let Some(archive) = state.request_archive.clone() else {
        return Ok(Vec::new());
    };
    read_archive_blocking(archive, move |archive| {
        archive.read_assignments_in_range(from_slot, to_slot)
    })
    .await
    .map_err(|error| {
        tracing::error!(
            from_slot,
            to_slot,
            %error,
            "could not read archived assignment history"
        );
        api_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "Could not read archived assignment history",
        )
    })
}

/// `GET /v1/slots/:slot` — fine-grained breakdown and status for a specific time slot.
///
/// Returns:
/// - Number of total requests scheduled in this slot
/// - Breakdown of request counts by flavour (e.g. `{"Fast": 12, "Accurate": 3}`)
/// - Total carbon cost accumulated in this slot
/// - Capacity multiplier currently in effect based on slot occupancy
/// - Both forecasted and observed carbon intensity for this slot
pub async fn get_slot_detail(
    State(_state): State<AppState>,
    Path(_slot): Path<i32>,
) -> Result<Json<SlotDetailResponse>, ApiError> {
    let carbon_forecast = _state.carbon_forecast.read().unwrap().clone();

    // Slot details may be inspected through the larger of the active QoS
    // look-ahead and the published forecast. This display/API horizon does not
    // enlarge a request's assignment horizon beyond its profile's
    // `error_window.future_slots`.
    let window_horizon = _state
        .shared_state
        .get_current_slot()
        .checked_add(_state.scheduler.error_window_future)
        .ok_or_else(|| {
            api_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "Configured slot horizon overflowed",
            )
        })?;
    let forecast_horizon = i32::try_from(carbon_forecast.len()).map_err(|_| {
        api_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "Forecast contains more slots than the API can address",
        )
    })?;
    let horizon = window_horizon.max(forecast_horizon);

    // Status code 400 Bad Request for invalid slot
    if _slot < 0 {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "Slot cannot be negative",
        ));
    }
    if _slot >= horizon {
        return Err(api_error(StatusCode::BAD_REQUEST, "Slot exceeds horizon"));
    }

    // Settled slots may already have been evicted from the live map. Only
    // those slots need an archive read; newer slots are guaranteed live.
    let mut assignments_by_id: HashMap<u64, AssignmentItem> = _state
        .shared_state
        .get_requests_in_slot(_slot)
        .into_iter()
        .map(assignment_item)
        .map(|assignment| (assignment.request_id, assignment))
        .collect();
    if _slot <= _state.shared_state.get_settled_through_slot() {
        for assignment in read_archived_assignments(&_state, _slot, _slot).await? {
            // A live row wins during the append-before-evict interval.
            assignments_by_id
                .entry(assignment.request_id)
                .or_insert(assignment);
        }
    }
    let assignments: Vec<_> = assignments_by_id.into_values().collect();

    // Aggregate assignments from every profile. Capacity tiers are global,
    // so slot occupancy is global even when error budgets are profile-scoped.
    // compute flavour counts
    let flavour_counts: HashMap<String, usize> =
        assignments
            .iter()
            .fold(HashMap::new(), |mut acc, assignment| {
                let flavour = assignment.flavour_name.clone();
                *acc.entry(flavour).or_insert(0) += 1;
                acc
            });

    let total_carbon_cost: f64 = assignments
        .iter()
        .map(|assignment| assignment.carbon_cost)
        .sum();

    let capacity_tiers = _state.shared_state.capacity_tiers_snapshot();
    let capacity_multiplier: f64 = capacity_tiers
        .iter()
        // find highest tier where assignments.len() <= tier.max_requests
        // max_requests being None means infinite
        .filter(|tier| assignments.len() as i64 <= tier.max_requests.unwrap_or(i64::MAX))
        .map(|tier| tier.multiplier)
        .max_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal))
        .unwrap_or(1.0);

    let actual_carbon_intensity = _state
        .actual_carbon_intensity
        .lock()
        .unwrap()
        .get(&_slot)
        .copied();

    Ok(Json(SlotDetailResponse {
        slot: _slot,
        total_requests: assignments.len(),
        flavour_counts,
        total_carbon_cost,
        capacity_multiplier,
        forecast_carbon_intensity: carbon_forecast.get(_slot as usize).copied(),
        actual_carbon_intensity,
    }))
}

/// `GET /v1/metrics/costs` — fine-grained carbon cost totals and savings.
///
/// Returns:
/// - `current_actual_carbon_cost`: sum of corrected actual carbon costs for completed requests
/// - `current_actual_baseline_carbon_cost`: sum of corrected actual baseline costs for completed requests
/// - `actual_carbon_saving_pct`: percentage saved: `(baseline - actual) / baseline * 100`
/// - `forecasted_pending_carbon_cost`: predicted carbon cost of requests still pending or scheduled for future slots
/// - `total_forecasted_carbon_cost`: total predicted cost of all scheduled requests
/// - `total_baseline_carbon_cost`: total baseline cost of all requests
///
/// An optional `qos_profile_id` restricts request totals to one profile. The
/// returned `capacity_tiers` are always global because slot occupancy is shared.
pub async fn get_cost_metrics(
    State(state): State<AppState>,
    Query(query): Query<CostMetricsQuery>,
) -> Result<Json<CostMetricsResponse>, ApiError> {
    let selected_profile = resolve_profile_id_query(&state, query.qos_profile_id.as_deref())?;
    let live_requests: Vec<_> = {
        let guard = state.tracked.lock().unwrap();
        guard
            .iter()
            .filter(|(_, request)| {
                selected_profile
                    .as_ref()
                    .is_none_or(|profile| request.qos_profile_id == profile.profile_id)
            })
            .map(|(request_id, request)| {
                (
                    *request_id,
                    request.status,
                    request.qos_profile_id.to_string(),
                    request.baseline_carbon_cost,
                    request.actual_baseline_carbon_cost,
                    request.actual_carbon_cost,
                )
            })
            .collect()
    };
    let live_ids: HashSet<_> = live_requests
        .iter()
        .map(|(request_id, ..)| *request_id)
        .collect();
    let live_assignment_costs = state
        .shared_state
        .assignment_carbon_costs_for_ids(&live_ids);

    // Archive and live rows overlap briefly between append and eviction.
    // Insert archive rows first and live rows second so live state wins.
    let mut requests_by_id: HashMap<
        u64,
        (RequestStatus, f64, Option<f64>, Option<f64>, Option<f64>),
    > = HashMap::new();
    let archived = read_archived_requests(&state).await?;
    for row in archived {
        if selected_profile
            .as_ref()
            .is_some_and(|profile| row.request.qos_profile_id != profile.profile_id.to_string())
        {
            continue;
        }
        let archived_assignment_cost = row.assignment.map(|assignment| assignment.carbon_cost);
        requests_by_id.entry(row.request.request_id).or_insert((
            row.request.status,
            row.request.baseline_carbon_cost,
            row.request.actual_baseline_carbon_cost,
            row.request.actual_carbon_cost,
            archived_assignment_cost,
        ));
    }
    for (
        request_id,
        status,
        _profile_id,
        baseline_carbon_cost,
        actual_baseline_carbon_cost,
        actual_carbon_cost,
    ) in live_requests
    {
        requests_by_id.insert(
            request_id,
            (
                status,
                baseline_carbon_cost,
                actual_baseline_carbon_cost,
                actual_carbon_cost,
                live_assignment_costs.get(&request_id).copied(),
            ),
        );
    }

    let mut current_actual_carbon_cost = 0.0;
    let mut current_actual_baseline_carbon_cost = 0.0;
    let mut forecasted_pending_carbon_cost = 0.0;
    let mut total_baseline_carbon_cost = 0.0;
    let mut total_forecasted_carbon_cost = 0.0;

    // Completed requests contribute measured costs; scheduled but unresolved
    // work contributes forecast cost. Failed requests remain in the baseline
    // total but are excluded from both completed actuals and pending forecast.
    for (status, baseline_carbon_cost, actual_baseline, actual_carbon, assignment_cost) in
        requests_by_id.values()
    {
        total_baseline_carbon_cost += *baseline_carbon_cost;
        if let Some(carbon_cost) = assignment_cost {
            total_forecasted_carbon_cost += *carbon_cost;
        }

        if *status == RequestStatus::Completed {
            current_actual_baseline_carbon_cost +=
                (*actual_baseline).unwrap_or(*baseline_carbon_cost);
            if let Some(carbon_cost) = (*actual_carbon).or(*assignment_cost) {
                current_actual_carbon_cost += carbon_cost;
            }
        } else if *status != RequestStatus::Failed
            && let Some(carbon_cost) = assignment_cost
        {
            forecasted_pending_carbon_cost += *carbon_cost;
        }
    }

    // No baseline energy means the percentage is undefined rather than zero.
    let actual_carbon_saving_pct = if current_actual_baseline_carbon_cost > 0.0 {
        Some(
            ((current_actual_baseline_carbon_cost - current_actual_carbon_cost)
                / current_actual_baseline_carbon_cost)
                * 100.0,
        )
    } else {
        None
    };

    Ok(Json(CostMetricsResponse {
        qos_profile_id: selected_profile.map(|profile| profile.profile_id.to_string()),
        current_actual_carbon_cost,
        current_actual_baseline_carbon_cost,
        actual_carbon_saving_pct,
        forecasted_pending_carbon_cost,
        total_forecasted_carbon_cost,
        total_baseline_carbon_cost,
        capacity_tiers: state.shared_state.capacity_tiers_snapshot(),
    }))
}

/// `GET /v1/metrics/error-history` — fleet telemetry or one profile's error
/// history, selected using `qos_profile_id`. The fleet-wide average is
/// descriptive only, not a cross-profile QoS measure.
pub async fn get_error_history(
    State(_state): State<AppState>,
    Query(_query): Query<AssignmentsQuery>,
) -> Result<Json<ErrorHistoryResponse>, ApiError> {
    // Validate the requested interval before collecting metrics; all slot
    // indexes are local engine slots within this finite horizon.
    let current_slot = _state.shared_state.get_current_slot();
    let horizon = _state.scheduler.total_slots;

    let from = _query.from_slot.unwrap_or(0);
    let to = _query.to_slot.unwrap_or(current_slot);
    validate_slot_range(from, to, horizon)?;

    let selected_profile = resolve_profile_query(&_state, &_query)?;
    let selected_profile_id = selected_profile.as_ref().map(|profile| &profile.profile_id);
    let g = _state.shared_state.get_global_error_stats();
    let global_error_avg = if g.count > 0 { Some(g.avg) } else { None };
    let profile_error_stats = selected_profile_id
        .map(|profile_id| _state.shared_state.get_profile_error_stats(profile_id));
    let profile_error_avg = profile_error_stats
        .as_ref()
        .and_then(|stats| (stats.count > 0).then_some(stats.avg));

    let task_thresholds: HashMap<String, f64> = _state
        .qos_profiles
        .list()
        .into_iter()
        .map(|profile| (profile.profile_id.to_string(), profile.max_error_threshold))
        .collect();
    let max_error_threshold = selected_profile
        .as_ref()
        .map(|profile| profile.max_error_threshold)
        .unwrap_or(_state.scheduler.max_error_threshold);
    let error_semantics = selected_profile
        .as_ref()
        .map(|profile| profile.error_semantics.clone());
    let window_past = selected_profile
        .as_ref()
        .map(|profile| profile.error_window.past_slots)
        .unwrap_or(_state.scheduler.error_window_past);
    let window_future = selected_profile
        .as_ref()
        .map(|profile| profile.error_window.future_slots)
        .unwrap_or(_state.scheduler.error_window_future);
    let window_past_decay_slots = selected_profile
        .as_ref()
        .map(|profile| profile.error_window.past_decay_slots)
        .unwrap_or(_state.scheduler.error_window_past_decay_slots);

    let mut slots = Vec::with_capacity((to - from + 1) as usize);
    for slot in from..=to {
        let stats = if let Some(profile_id) = selected_profile_id {
            _state
                .shared_state
                .get_profile_slot_error_stats(profile_id, slot)
        } else {
            _state.shared_state.get_slot_error_stats(slot)
        };
        // The backend stores these together at the last assignment/execution
        // update in each slot. Recomputing a historical center from today's
        // assignments would make old window points drift as later work arrives.
        let history_point = _state
            .shared_state
            .get_error_history_point(slot, selected_profile_id);

        slots.push(SlotErrorItem {
            slot,
            average_error: stats.average,
            request_count: stats.count as usize,
            window_error: history_point.and_then(|point| point.window_error),
            cumulative_error: history_point.and_then(|point| point.cumulative_error),
        });
    }

    Ok(Json(ErrorHistoryResponse {
        current_slot,
        qos_profile_id: selected_profile.map(|profile| profile.profile_id.to_string()),
        profile_error_avg,
        error_semantics,
        global_error_avg,
        max_error_threshold,
        task_thresholds,
        window_past,
        window_future,
        window_past_decay_slots,
        slots,
    }))
}

/// `POST /v1/requests` — submit a job, get back the assigned slot.
///
/// Adds the request to the engine's pending queue and waits (polling, with a
/// short async sleep between checks) up to `submit_wait_timeout_secs` for the
/// batch solver to commit an assignment. If the solver hasn't produced one
/// yet (e.g. still waiting for a full batch), responds `202 Accepted` with
/// `status: pending`; the caller can poll `GET /v1/requests/{id}` or wait
/// for the callback once the slot is eventually dispatched.
pub async fn submit_request(
    State(state): State<AppState>,
    Json(body): Json<SubmitRequestPayload>,
) -> Result<(StatusCode, Json<RequestStatusResponse>), ApiError> {
    // Reject invalid timing and callback destinations before allocating an ID
    // or mutating either the API's tracked-request table or engine queue.
    if !body.deadline_seconds.is_finite() || body.deadline_seconds < 0.0 {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "deadline_seconds must be finite and >= 0",
        ));
    }
    if let Some(cb) = &body.callback_url {
        validate_callback_url(cb, state.service_cfg.allow_private_callbacks)
            .map_err(|e| api_error(StatusCode::BAD_REQUEST, e))?;
    }
    let profile = resolve_request_profile(&state, &body)?;

    let request_id = state.next_request_id();
    let current_slot = state.shared_state.get_current_slot();
    // Convert the provider's global arrival index only after its epoch offset
    // is known. During the initial announce, or for callers without a global
    // slot, use the engine's current slot as the safe local fallback.
    let arrival_slot = match (
        body.arrival_slot_global,
        *state.slot_epoch_offset.lock().unwrap(),
    ) {
        (Some(global), Some(offset)) => {
            let engine = global.saturating_sub(offset);
            if engine < 0 || engine >= state.scheduler.total_slots {
                tracing::warn!(
                    global,
                    offset,
                    engine,
                    "arrival_slot_global out of range; falling back to current_slot"
                );
                current_slot
            } else {
                engine
            }
        }
        _ => current_slot, // offset not yet known, or client didn't send it
    };

    // Convert the caller's relative time slack to whole slots. Use the
    // resolved arrival as the anchor: during an ordered manual-clock tick
    // CarbonShift can still be at K when the submitted request belongs to K+1.
    let eff_slot_dur = state.scheduler.effective_slot_duration_secs;
    let deadline_slot = deadline_slot_from_slack(
        arrival_slot,
        body.deadline_seconds,
        eff_slot_dur,
        state.scheduler.total_slots,
    );
    if deadline_slot < arrival_slot {
        return Err(api_error(
            StatusCode::BAD_REQUEST,
            "deadline falls before arrival_slot; the request cannot be scheduled",
        ));
    }
    let (profile_id, baseline_carbon_cost) = admit_request(
        &state,
        request_id,
        arrival_slot,
        deadline_slot,
        profile,
        body.callback_url.clone(),
        body.payload.clone(),
    )
    .map_err(|error| api_error(StatusCode::CONFLICT, error))?;

    tracing::debug!(request_id, "request admitted");

    // The engine's solver runs on standard threads. Poll asynchronously so
    // this handler yields to Tokio while waiting; timeout returns 202 but does
    // not cancel or remove the request from the engine queue.
    let deadline = tokio::time::Instant::now()
        + Duration::from_secs_f64(state.service_cfg.submit_wait_timeout_secs);
    loop {
        if let Some(assignment) = state.shared_state.get_assignment(request_id) {
            let eta = ((assignment.scheduled_slot - state.shared_state.get_current_slot()).max(0))
                as f64
                * eff_slot_dur;
            if let Some(t) = state.tracked.lock().unwrap().get_mut(&request_id) {
                mark_request_scheduled_if_pending(t);
            }
            tracing::debug!(
                request_id,
                scheduled_slot = assignment.scheduled_slot,
                current_slot = state.shared_state.get_current_slot(),
                "request scheduled"
            );
            return Ok((
                StatusCode::OK,
                Json(RequestStatusResponse {
                    request_id,
                    qos_profile_id: profile_id.to_string(),
                    status: RequestStatus::Scheduled,
                    scheduled_slot: Some(assignment.scheduled_slot),
                    eta_seconds: Some(eta),
                    flavour: Some(assignment.flavour_name.clone()),
                    carbon_cost: Some(assignment.carbon_cost),
                    scheduled_at: Some(assignment.assignment_time),
                    baseline_carbon_cost,
                    error: None,
                }),
            ));
        }
        if tokio::time::Instant::now() >= deadline {
            return Ok((
                StatusCode::ACCEPTED,
                Json(RequestStatusResponse {
                    request_id,
                    qos_profile_id: profile_id.to_string(),
                    status: RequestStatus::Pending,
                    scheduled_slot: None,
                    eta_seconds: None,
                    flavour: None,
                    carbon_cost: None,
                    scheduled_at: None,
                    baseline_carbon_cost,
                    error: None,
                }),
            ));
        }
        // Never sleep past the deadline, so timeouts below the poll step hold.
        tokio::time::sleep_until(
            deadline.min(tokio::time::Instant::now() + Duration::from_millis(50)),
        )
        .await;
    }
}

/// Atomically install service metadata and enqueue an accepted request.
///
/// The admission mutex is shared with `close_slot`: holding it through both
/// the closed-slot check and queue insertion makes acceptance indivisible
/// with respect to the close barrier. Otherwise a request could pass the
/// check, lose a race to the barrier's flush, and then enter the queue too
/// late to be included in that slot's drain.
///
/// This helper is deliberately synchronous. Its mutex guard is dropped before
/// `submit_request` begins its async assignment wait, so no standard mutex
/// guard is retained across an `.await`.
fn admit_request(
    state: &AppState,
    request_id: u64,
    arrival_slot: i32,
    deadline_slot: i32,
    profile: Arc<QosProfile>,
    callback_url: Option<String>,
    mut executor_payload: serde_json::Value,
) -> Result<(String, f64), String> {
    // Keep the fence through metadata and engine-queue insertion so close_slot
    // cannot seal the slot between validation and admission.
    let _admission = state.closed_through_slot.lock().unwrap();
    if state.scheduler.manual_clock && arrival_slot <= *_admission {
        return Err(format!(
            "arrival slot {arrival_slot} has already been closed"
        ));
    }
    let profile_id = profile.profile_id.clone();
    // Freeze the no-shifting counterfactual before enqueueing. A rejected
    // late request must not affect baseline capacity accounting.
    let task_flavours = state
        .shared_state
        .flavour_override(&profile_id)
        .map_or_else(|| profile.flavours.clone(), |learned| learned.to_vec());
    let (baseline_carbon_cost, baseline_duration) =
        compute_baseline_carbon_cost(state, arrival_slot, &task_flavours);
    if !executor_payload
        .as_object()
        .is_some_and(|payload| payload.contains_key("task"))
    {
        executor_payload["task"] = serde_json::Value::String(profile.task_kind.to_string());
    }

    state.tracked.lock().unwrap().insert(
        request_id,
        TrackedRequest::new(
            callback_url,
            executor_payload,
            baseline_carbon_cost,
            baseline_duration,
            arrival_slot,
            profile_id.clone(),
        ),
    );
    state
        .shared_state
        .add_request(EngineRequest::new_for_qos_profile(
            request_id,
            arrival_slot,
            deadline_slot,
            profile,
        ));
    Ok((profile_id.to_string(), baseline_carbon_cost))
}

/// `GET /v1/requests/{id}` — poll current status of a previously submitted job.
pub async fn get_request_status(
    State(state): State<AppState>,
    Path(request_id): Path<u64>,
) -> Result<Json<RequestStatusResponse>, ApiError> {
    // Copy API-owned lifecycle fields while holding its mutex, then release
    // the lock before reading engine assignments and building the response.
    let tracked_status = {
        let guard = state.tracked.lock().unwrap();
        guard.get(&request_id).map(|request| {
            (
                request.status,
                request.error.clone(),
                request.baseline_carbon_cost,
                request.qos_profile_id.to_string(),
            )
        })
    };

    let (status, error, baseline_carbon_cost, qos_profile_id, archived_assignment) =
        match tracked_status {
            Some((status, error, baseline_carbon_cost, qos_profile_id)) => {
                (status, error, baseline_carbon_cost, qos_profile_id, None)
            }
            None => {
                let archived = read_archived_requests(&state).await?;
                let row = archived
                    .iter()
                    .find(|row| row.request.request_id == request_id)
                    .ok_or_else(|| api_error(StatusCode::NOT_FOUND, "unknown request_id"))?;

                (
                    row.request.status,
                    row.request.error.clone(),
                    row.request.baseline_carbon_cost,
                    row.request.qos_profile_id.clone(),
                    row.assignment.clone(),
                )
            }
        };

    // A request can be accepted before it has an assignment, so scheduled
    // fields are optional even when the tracked request is known.
    let assignment = state.shared_state.get_assignment(request_id);
    let scheduled_slot = assignment
        .as_ref()
        .map(|item| item.scheduled_slot)
        .or_else(|| archived_assignment.as_ref().map(|item| item.scheduled_slot));
    let eff_slot_dur = state.scheduler.effective_slot_duration_secs;
    let eta = scheduled_slot
        .map(|slot| ((slot - state.shared_state.get_current_slot()).max(0)) as f64 * eff_slot_dur);

    Ok(Json(RequestStatusResponse {
        request_id,
        qos_profile_id,
        status,
        scheduled_slot,
        eta_seconds: eta,
        flavour: assignment
            .as_ref()
            .map(|item| item.flavour_name.clone())
            .or_else(|| {
                archived_assignment
                    .as_ref()
                    .map(|item| item.flavour_name.clone())
            }),
        carbon_cost: assignment
            .as_ref()
            .map(|item| item.carbon_cost)
            .or_else(|| archived_assignment.as_ref().map(|item| item.carbon_cost)),
        scheduled_at: assignment
            .as_ref()
            .map(|item| item.assignment_time)
            .or_else(|| {
                archived_assignment
                    .as_ref()
                    .map(|item| item.assignment_time)
            }),
        baseline_carbon_cost,
        error,
    }))
}

/// `GET /v1/requests` — list scheduler-owned state for every tracked request.
pub async fn list_request_statuses(
    State(state): State<AppState>,
) -> Result<Json<Vec<TrackedRequestResponse>>, ApiError> {
    let tracked: Vec<_> = {
        let guard = state.tracked.lock().unwrap();
        guard
            .iter()
            .map(|(request_id, request)| {
                (
                    *request_id,
                    request.status,
                    request.qos_profile_id.to_string(),
                    request.arrival_slot,
                    request.task.clone(),
                    request.baseline_carbon_cost,
                    request.actual_baseline_carbon_cost,
                    request.actual_carbon_cost,
                    request.actual_error_pct,
                    request.execution_time_sec,
                    request.baseline_execution_time_sec,
                    request.error.clone(),
                )
            })
            .collect()
    };
    let request_ids: HashSet<_> = tracked.iter().map(|request| request.0).collect();
    let assignments = state.shared_state.get_assignments_for_ids(&request_ids);
    let responses: Vec<_> = tracked
        .into_iter()
        .map(
            |(
                request_id,
                status,
                qos_profile_id,
                arrival_slot,
                task,
                baseline_carbon_cost,
                actual_baseline_carbon_cost,
                actual_carbon_cost,
                actual_error_pct,
                execution_time_sec,
                baseline_execution_time_sec,
                error,
            )| {
                let assignment = assignments.get(&request_id);
                TrackedRequestResponse {
                    request_id,
                    task,
                    qos_profile_id,
                    status,
                    arrival_slot,
                    scheduled_slot: assignment.map(|item| item.scheduled_slot),
                    flavour: assignment.map(|item| item.flavour_name.clone()),
                    carbon_cost: assignment.map(|item| item.carbon_cost),
                    actual_carbon_cost,
                    baseline_carbon_cost,
                    actual_baseline_carbon_cost,
                    actual_error_pct,
                    execution_time_sec,
                    baseline_execution_time_sec,
                    scheduled_at: assignment.map(|item| item.assignment_time),
                    error,
                }
            },
        )
        .collect();

    let archived_rows = read_archived_requests(&state).await?;
    let mut by_id: HashMap<u64, TrackedRequestResponse> = archived_rows
        .into_iter()
        .map(|row| (row.request.request_id, row.request))
        .collect();

    for live_row in responses {
        by_id.insert(live_row.request_id, live_row); // live wins
    }

    let mut rows: Vec<_> = by_id.into_values().collect();
    rows.sort_by_key(|row| row.request_id);

    Ok(Json(rows))
}

/// Read archived rows for history endpoints.
///
/// Embedded/test AppState instances may intentionally have persistence
/// disabled; those instances have no archived history. In production, archive
/// read failures must be surfaced rather than silently returning incomplete
/// results.
async fn read_archived_requests(state: &AppState) -> Result<Vec<ArchivedRequest>, ApiError> {
    let Some(archive) = state.request_archive.clone() else {
        return Ok(Vec::new());
    };

    read_archive_blocking(archive, |archive| archive.read_all())
        .await
        .map_err(|error| {
            tracing::error!(%error, "could not read request archive");
            api_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "Could not read archived request history",
            )
        })
}

/// `POST /v1/callback/{id}` — result callback from the executor.
///
/// Marks the request completed/failed and forwards the result to the
/// original caller's `callback_url` (if any) as a fire-and-forget task, so
/// a slow/unreachable caller endpoint never blocks the executor's request.
///
/// Also corrects the scheduler's global/window error average with the
/// *real* error measured for this request, if the executor reported a
/// `result.actual_error_pct` (task-appropriate — e.g. word-overlap F1 based
/// for QA/NER, confidence-degradation based for open-ended text_generation;
/// see executor/app/inference.py's `run_task` docstring for why a single
/// formula doesn't fit every task): the DP solver only ever knows the
/// flavour's *predicted* error at scheduling time, so this is the one place
/// real outcomes feed back into it. This only ever runs for real/emulated
/// executions (this endpoint is never hit by offline simulation, which has
/// no executor to call back).
///
/// Also reports the *actual* cost of the assignment and of its baseline, using
/// the *actual* carbon intensity for their slots (if reported via
/// `advance_slot` or `set_carbon_intensity`) AND the *actual* execution time
/// measured by the executor (`execution_time_sec` and
/// `baseline_execution_time_sec`).
/// The assignment's `carbon_cost` is overwritten; its slot is
/// `assignment.scheduled_slot` and its duration `assignment.flavour_duration`.
/// The actual baseline goes to `actual_baseline_carbon_cost` and leaves the
/// forecast `baseline_carbon_cost` untouched; its slot is `t.arrival_slot` (the
/// slot where baseline would execute immediately) and its duration
/// `t.baseline_duration`. Both actual values are forwarded to the caller so it
/// can see the real cost, not just the forecast estimates.
pub async fn executor_callback(
    State(state): State<AppState>,
    Path(request_id): Path<u64>,
    Json(body): Json<ExecutorCallbackPayload>,
) -> Result<StatusCode, ApiError> {
    // Claim the callback exactly once, then release the tracked-request lock
    // before corrections and subsequent bookkeeping. The lexical scope drops
    // the mutex guard here: later code reacquires the lock to update the final
    // status, and callback forwarding must never happen while this lock is held.
    {
        let mut tracked = state.tracked.lock().unwrap();
        let request = tracked
            .get_mut(&request_id)
            .ok_or_else(|| api_error(StatusCode::NOT_FOUND, "unknown request_id"))?;
        if request.executor_callback_received {
            tracing::debug!(request_id, "ignoring duplicate executor callback");
            return Ok(StatusCode::OK);
        }
        request.executor_callback_received = true;
    }

    // Executor feedback corrects predictions in place; absent optional
    // measurements leave the corresponding forecast estimate unchanged.
    if let Some(actual_error) = body.result.get("actual_error_pct").and_then(|v| v.as_f64()) {
        // Audit trail: how far the prediction was from the measurement.
        tracing::debug!(
            request_id,
            predicted_error = ?state.shared_state.get_error_for_assignment(request_id),
            actual_error,
            "executor reported the actual error"
        );

        // Correct the assignment error with the actual error reported by the executor.
        state
            .shared_state
            .correct_assignment_error(request_id, actual_error);
    }

    // Older executor responses may omit the explicit baseline duration. If
    // the Accurate flavour itself ran, its measured time is also the baseline.
    let actual_execution_time_sec = body
        .result
        .get("execution_time_sec")
        .and_then(|v| v.as_f64());
    if let Some(execution_time_sec) = actual_execution_time_sec {
        if execution_time_sec.is_finite() && execution_time_sec >= 0.0 {
            *state.cumulative_executor_time_sec.lock().unwrap() += execution_time_sec;
        } else {
            tracing::warn!(
                request_id,
                execution_time_sec,
                "ignoring invalid executor execution time"
            );
        }
    }
    let baseline_execution_time_sec = body
        .result
        .get("baseline_execution_time_sec")
        .and_then(|v| v.as_f64())
        .or_else(|| {
            body.result
                .get("flavour")
                .and_then(|f| f.as_str())
                .and_then(|f| {
                    if f.eq_ignore_ascii_case("accurate") {
                        actual_execution_time_sec
                    } else {
                        None
                    }
                })
        });

    // The logic behind the formula of actual carbon cost is as follows:
    // actual_carbon_cost = forecast_carbon_cost * (actual_ci / forecast_ci) * (actual_exec_time / forecast_exec_time)
    // being the forecast_carbon_cost = forecast_ci * forecast_exec_time * cap_level_multiplier * hourly_scale
    // we get that the actual carbon cost ultimately is:
    // actual_carbon_cost = actual_ci * actual_exec_time * cap_level_multiplier * hourly_scale
    //
    // The formula is less readable than the direct one, but avoids having here explicit cap_level_multiplier and hourly_scale values.

    // Reprice the committed estimate with whichever actual factors are known.
    // A missing carbon-intensity or runtime measurement contributes a ratio of
    // one, preserving that part of the original estimate.
    let mut forecast_carbon_cost = None;
    let mut actual_carbon_cost = None;
    if let Some(assignment) = state.shared_state.get_assignment(request_id) {
        forecast_carbon_cost = Some(assignment.carbon_cost);
        let ci_ratio = state.carbon_intensity_ratio(assignment.scheduled_slot);
        let time_ratio = match (actual_execution_time_sec, assignment.flavour_duration) {
            (Some(t_exec), dur) if dur > 0.0 => Some(t_exec / dur),
            _ => None,
        };

        if ci_ratio.is_some() || time_ratio.is_some() {
            let cost = assignment.carbon_cost * ci_ratio.unwrap_or(1.0) * time_ratio.unwrap_or(1.0);
            actual_carbon_cost = state
                .shared_state
                .correct_assignment_carbon_cost(request_id, cost);
        }
    }

    // Learning only reads the assignment's flavour and profile, which the cost
    // and error corrections above leave unchanged.
    if body.success {
        learn_from_execution(
            &state,
            request_id,
            actual_execution_time_sec,
            body.result
                .get("actual_error_pct")
                .and_then(|value| value.as_f64()),
            baseline_execution_time_sec,
        );
    }

    // Update lifecycle status and the stable arrival-slot baseline together;
    // copy callback data out so network I/O never happens while the mutex is
    // held.
    let (callback_url, actual_baseline_carbon_cost) = {
        let mut guard = state.tracked.lock().unwrap();
        let t = guard
            .get_mut(&request_id)
            .ok_or_else(|| api_error(StatusCode::NOT_FOUND, "unknown request_id"))?;
        t.status = if body.success {
            RequestStatus::Completed
        } else {
            RequestStatus::Failed
        };
        t.error = body.error.clone();
        t.actual_carbon_cost = actual_carbon_cost;
        t.actual_baseline_carbon_cost = None;
        t.actual_error_pct = body
            .result
            .get("actual_error_pct")
            .and_then(|value| value.as_f64());
        t.execution_time_sec = actual_execution_time_sec;
        t.baseline_execution_time_sec = baseline_execution_time_sec;

        let ci_ratio = state.carbon_intensity_ratio(t.arrival_slot);
        let time_ratio = match (baseline_execution_time_sec, t.baseline_duration) {
            (Some(t_exec), dur) if dur > 0.0 => Some(t_exec / dur),
            _ => None,
        };

        let actual_baseline = if ci_ratio.is_some() || time_ratio.is_some() {
            // Stored apart from the forecast baseline, which must stay
            // comparable with the forecast assignment cost.
            let cost = t.baseline_carbon_cost * ci_ratio.unwrap_or(1.0) * time_ratio.unwrap_or(1.0);
            t.actual_baseline_carbon_cost = Some(cost);
            Some(cost)
        } else {
            None
        };

        // The URL is no longer needed after this callback has been forwarded;
        // release it while retaining the small result metadata for history.
        (t.callback_url.take(), actual_baseline)
    };
    state.notify_archive_sweep();

    // Forward caller notification in the background. The executor callback
    // returns promptly even if a client callback is slow or unavailable.
    if let Some(url) = callback_url {
        let http = state.http.clone();
        let payload = CallerCallbackPayload {
            request_id,
            success: body.success,
            result: body.result,
            error: body.error,
            forecast_carbon_cost,
            actual_carbon_cost,
            actual_baseline_carbon_cost,
            execution_time_sec: actual_execution_time_sec,
            baseline_execution_time_sec,
        };
        tokio::spawn(async move {
            if let Err(e) = http.post(&url).json(&payload).send().await {
                tracing::warn!(request_id, %url, error = %e, "failed to forward callback to caller");
            }
        });
    }

    Ok(StatusCode::OK)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::RwLock;

    #[test]
    fn scheduled_response_does_not_downgrade_dispatch_lifecycle() {
        let mut request = TrackedRequest::new(
            None,
            serde_json::json!({"task": "ner"}),
            1.0,
            1.0,
            0,
            QosProfileId::default_profile(),
        );

        mark_request_scheduled_if_pending(&mut request);
        assert_eq!(request.status, RequestStatus::Scheduled);

        request.status = RequestStatus::Dispatched;
        mark_request_scheduled_if_pending(&mut request);
        assert_eq!(request.status, RequestStatus::Dispatched);

        request.status = RequestStatus::Completed;
        request.executor_callback_received = true;
        mark_request_scheduled_if_pending(&mut request);
        assert_eq!(request.status, RequestStatus::Completed);
    }

    #[test]
    fn relative_deadline_boundaries() {
        // (arrival slot, slack seconds, slot seconds, horizon) -> deadline.
        // CarbonShift may still be at K=10 when a request arrives for K+1=11:
        // six ten-second slots of slack must end at 17, not 16.
        for (arrival, slack, slot_secs, horizon, expected) in [
            (11, 60.0, 10.0, 100, 17),
            (10, 60.0, 10.0, 100, 16),
            (11, 0.0, 10.0, 100, 11),  // same-slot deadline
            (11, 61.0, 10.0, 100, 18), // rounds up
            (95, 60.0, 10.0, 100, 99), // clamped to the horizon
        ] {
            assert_eq!(
                deadline_slot_from_slack(arrival, slack, slot_secs, horizon),
                expected,
                "arrival={arrival} slack={slack}"
            );
        }
    }

    #[test]
    fn provider_slots_translate_without_truncation() {
        assert_eq!(to_engine_slot(1_000_005, 1_000_000), Some(5));
        assert_eq!(to_engine_slot(3, 5), Some(-2));
        // A provider slot beyond i32 must be rejected, not wrapped.
        assert_eq!(to_engine_slot(i64::from(i32::MAX) + 10, 0), None);
        assert_eq!(to_engine_slot(i64::MIN, 1), None);
    }

    #[test]
    fn callback_url_policy() {
        // (url, allow_private, accepted)
        for (url, allow_private, accepted) in [
            ("ftp://example.com/cb", false, false),
            ("http://127.0.0.1:9000/cb", false, false),
            ("http://[::1]:9000/cb", false, false),
            ("http://10.0.0.5:9000/cb", false, false),
            ("http://192.168.1.5:9000/cb", false, false),
            ("http://169.254.169.254/latest", false, false),
            ("http://[fd00::1]:9000/cb", false, false),
            ("http://[fe80::1]:9000/cb", false, false),
            ("http://[::ffff:10.0.0.5]:9000/cb", false, false),
            ("http://127.0.0.1:9000/cb", true, true),
            ("https://example.com/cb", false, true),
            ("http://[2001:db8::1]/cb", false, true),
        ] {
            assert_eq!(
                validate_callback_url(url, allow_private).is_ok(),
                accepted,
                "{url} allow_private={allow_private}"
            );
        }
    }

    #[test]
    fn baseline_carbon_cost_uses_lowest_error_flavour() {
        use crate::engine::config::Config;
        use crate::engine::scheduler::generate_carbon_intensity_forecast;
        use crate::engine::shared_state::SharedState;
        use crate::engine::types::Flavour;
        use crate::service::state::ServiceConfig;
        use std::sync::Arc;

        let mut cfg = Config::default();
        // Whichever flavour has the lowest `error` is the baseline,
        // regardless of its name — mirrors the DP/online solvers' own
        // "reference flavour" lookups (see `Config::flavours` doc).
        cfg.flavours = vec![
            Flavour {
                name: "Cheap".to_string(),
                error: 5.0,
                duration: 60.0,
            },
            Flavour {
                name: "Precise".to_string(),
                error: 0.0,
                duration: 10.0,
            },
        ];
        let cfg = Arc::new(cfg);
        let forecast = Arc::new(RwLock::new(generate_carbon_intensity_forecast(
            cfg.total_slots as usize,
            12,
            26,
            160.0,
            70.0,
            0.25,
            0.75,
            18.0,
            2.0,
            0.95,
            false,
            false,
        )));
        let service_cfg = ServiceConfig {
            executor_url: None,
            self_base_url: "http://localhost:0".to_string(),
            submit_wait_timeout_secs: 0.2,
            slot_close_drain_timeout_secs: 120,
            allow_private_callbacks: false,
            api_key: None,
            executor_token: None,
            executor_max_retries: 3,
            executor_retry_base_ms: 10,
            executor_retry_max_ms: 100,
            horizon_ready_threshold: 0.9,
            dispatcher_poll_interval_ms: 20,
            request_archive_dir: String::new(),
        };
        let state = AppState::new(SharedState::new(), cfg.clone(), service_cfg, forecast);

        let (baseline, duration) = compute_baseline_carbon_cost(&state, 0, &cfg.flavours);
        let carbon = state.carbon_forecast.read().unwrap()[0];
        let expected = carbon * 10.0 * cfg.carbon_cost_duration_scale; // "Precise"'s duration (lowest error), position 1 => multiplier 1.0
        assert!(
            (baseline - expected).abs() < 1e-9,
            "baseline={baseline}, expected={expected}"
        );
        assert_eq!(duration, 10.0);
    }

    #[tokio::test]
    async fn carbon_intensity_endpoint_returns_forecast_and_actual_by_slot() {
        use crate::engine::config::Config;
        use crate::engine::shared_state::SharedState;
        use crate::service::state::ServiceConfig;
        use std::sync::Arc;

        let cfg = Arc::new(Config::default());
        let forecast = Arc::new(RwLock::new(vec![100.0, 110.0, 120.0, 130.0]));
        let service_cfg = ServiceConfig {
            executor_url: None,
            self_base_url: "http://localhost:0".to_string(),
            submit_wait_timeout_secs: 0.2,
            slot_close_drain_timeout_secs: 120,
            allow_private_callbacks: false,
            api_key: None,
            executor_token: None,
            executor_max_retries: 3,
            executor_retry_base_ms: 10,
            executor_retry_max_ms: 100,
            horizon_ready_threshold: 0.9,
            dispatcher_poll_interval_ms: 20,
            request_archive_dir: String::new(),
        };
        let state = AppState::new(SharedState::new(), cfg, service_cfg, forecast);
        state
            .actual_carbon_intensity
            .lock()
            .unwrap()
            .insert(1, 115.0);
        state
            .actual_carbon_intensity
            .lock()
            .unwrap()
            .insert(3, 128.0);

        let response = carbon_intensity(
            State(state),
            Query(CarbonIntensityQuery {
                slot: Some(3),
                until_slot: None,
            }),
        )
        .await;

        let payload = response.0;
        assert_eq!(payload.len(), 4);
        assert_eq!(payload[0]["forecast"], serde_json::json!(100.0));
        assert_eq!(payload[1]["actual"], serde_json::json!(115.0));
        assert_eq!(payload[3]["actual"], serde_json::json!(128.0));
    }
}
