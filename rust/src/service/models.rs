//! Request/response DTOs for the REST API.

use std::collections::{BTreeMap, HashMap};

use serde::{Deserialize, Serialize};

use crate::engine::qos::{CumulativeErrorPolicy, ErrorWindowPolicy, QosProfile};
use crate::engine::types::Flavour;
use crate::service::estimates::LearnedFlavour;
use crate::types::CapacityTier;

/// Registration body for a stable, reusable QoS profile.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RegisterQosProfilePayload {
    pub profile_id: String,
    pub task_kind: String,
    pub flavours: Vec<Flavour>,
    /// Versioned metric label; descriptive metadata, never executable code.
    pub error_semantics: String,
    pub max_error_threshold: f64,
    pub error_window: ErrorWindowPolicy,
    pub cumulative_error: CumulativeErrorPolicy,
    /// Calibration samples behind each flavour's estimates, used as their
    /// prior weight when estimate learning is enabled. Not part of the
    /// profile's identity.
    #[serde(default)]
    pub estimate_sample_counts: HashMap<String, u64>,
}

/// Body of the administrative global-capacity-tier replacement endpoint.
///
/// Capacity tiers intentionally live outside `QosProfile`: one update changes
/// the shared slot-pricing policy for every profile.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SetCapacityTiersPayload {
    pub capacity_tiers: Vec<CapacityTier>,
}

/// Optional profile-catalog listing behavior.
#[derive(Debug, Deserialize, Default)]
pub struct QosProfilesQuery {
    /// Include registered profiles that have not been assigned yet.
    /// Ordinary callers see only active profiles.
    #[serde(default)]
    pub include_inactive: bool,
}

/// Public profile metadata with its runtime activity state.
#[derive(Debug, Serialize, Clone)]
pub struct QosProfileResponse {
    /// Keep the profile's existing fields at the top level of the JSON
    /// response while adding activity as derived runtime metadata.
    #[serde(flatten)]
    pub profile: QosProfile,
    /// True once Carbonshift has at least one committed assignment for this ID.
    pub active: bool,
}

/// Body of `POST /v1/requests`.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SubmitRequestPayload {
    /// Relative time slack, in seconds, from request arrival to its deadline.
    /// CarbonShift rounds this up to whole slots and adds it to the resolved
    /// `arrival_slot` (the current slot when no provider-aligned arrival is
    /// supplied), then clamps the result to the planning horizon.
    pub deadline_seconds: f64,
    /// URL the service will POST the final result to once a result callback
    /// is received from the executor. Optional: if omitted, the caller must
    /// poll `GET /v1/requests/{id}` instead.
    #[serde(default)]
    pub callback_url: Option<String>,
    /// Opaque payload forwarded verbatim to the executor at dispatch time.
    #[serde(default)]
    pub payload: serde_json::Value,
    /// Stable reusable QoS budget. Omitted requests select the profile for
    /// their task kind, or the task kind's default profile.
    #[serde(default)]
    pub qos_profile_id: Option<String>,
    /// Executor operation. If omitted, `payload.task` is used when present.
    #[serde(default)]
    pub task_kind: Option<String>,

    /// Optional provider-global arrival slot, translated to the engine's
    /// local slot using the offset learned during the provider announce.
    #[serde(default)]
    pub arrival_slot_global: Option<i32>,
}

/// Status returned to callers, mirroring `TrackedRequest`'s lifecycle.
#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum RequestStatus {
    /// Accepted, waiting for the batch solver to assign a slot.
    Pending,
    /// A slot/flavour has been assigned; waiting for the slot to arrive.
    Scheduled,
    /// Sent to the executor (or, in dry-run mode, would-have-been-sent).
    Dispatched,
    /// A callback result was received and (if configured) forwarded.
    Completed,
    /// The executor could not be reached, or reported failure.
    Failed,
}

/// Response of `POST /v1/requests` and `GET /v1/requests/{id}`.
#[derive(Debug, Serialize)]
pub struct RequestStatusResponse {
    pub request_id: u64,
    pub qos_profile_id: String,
    pub status: RequestStatus,
    pub scheduled_slot: Option<i32>,
    /// Estimated seconds from now until the assigned slot executes.
    pub eta_seconds: Option<f64>,
    pub flavour: Option<String>,
    pub carbon_cost: Option<f64>,
    /// Unix epoch seconds when the DP solver committed this assignment
    /// (`Assignment::assignment_time`); `None` while still `Pending`.
    pub scheduled_at: Option<f64>,
    /// What this request would have cost with the "no carbonshift" baseline
    /// (most-accurate flavour, executed immediately at arrival) — always
    /// present (computed at submit time), even while `carbon_cost` is still
    /// `None` because the DP solver hasn't assigned a slot yet.
    pub baseline_carbon_cost: f64,
    pub error: Option<String>,
}

/// Scheduler-owned lifecycle and result metadata for one tracked request.
///
/// Unlike the submit response, this summary is intended for monitoring every
/// request without consulting the caller that originally submitted it.
#[derive(Debug, Serialize, Deserialize)]
pub struct TrackedRequestResponse {
    pub request_id: u64,
    pub task: Option<String>,
    pub qos_profile_id: String,
    pub status: RequestStatus,
    pub arrival_slot: i32,
    pub scheduled_slot: Option<i32>,
    pub flavour: Option<String>,
    pub carbon_cost: Option<f64>,
    pub actual_carbon_cost: Option<f64>,
    pub baseline_carbon_cost: f64,
    pub actual_baseline_carbon_cost: Option<f64>,
    pub actual_error_pct: Option<f64>,
    pub execution_time_sec: Option<f64>,
    pub baseline_execution_time_sec: Option<f64>,
    pub scheduled_at: Option<f64>,
    pub error: Option<String>,
}

/// Body of `POST /v1/callback/{request_id}`, sent by the executor.
#[derive(Debug, Deserialize)]
pub struct ExecutorCallbackPayload {
    #[serde(default)]
    pub success: bool,
    #[serde(default)]
    pub result: serde_json::Value,
    #[serde(default)]
    pub error: Option<String>,
    /// Actual execution time reported by the executor, if available.
    #[serde(default)]
    pub execution_time_sec: Option<f64>,
    /// Actual baseline execution time, if available.
    #[serde(default)]
    pub baseline_execution_time_sec: Option<f64>,
}

/// Body POSTed by this service to the executor at dispatch time, and in turn
/// (wrapped as `result`) forwarded to the original caller's `callback_url`.
#[derive(Debug, Serialize)]
pub struct ExecutorDispatchPayload {
    pub request_id: u64,
    pub scheduled_slot: i32,
    /// RFC 3339 UTC instant at which this assignment's slot begins.
    pub execute_at: String,
    pub flavour: String,
    pub carbon_cost: f64,
    /// Where the executor should POST its `ExecutorCallbackPayload` result.
    pub callback_url: String,
    pub payload: serde_json::Value,
}

/// Body this service forwards to the original caller's `callback_url`.
#[derive(Debug, Serialize)]
pub struct CallerCallbackPayload {
    pub request_id: u64,
    pub success: bool,
    pub result: serde_json::Value,
    pub error: Option<String>,
    /// Forecast estimate for the final committed assignment, captured before
    /// the actual carbon correction mutates the assignment in shared state.
    pub forecast_carbon_cost: Option<f64>,
    /// `carbon_cost` rescaled by actual/forecast carbon intensity for the
    /// scheduled slot, if the client ever reported an actual reading for it
    /// (see `handlers::advance_slot`). `None` if no actual reading is known.
    pub actual_carbon_cost: Option<f64>,
    /// Same rescaling applied to `baseline_carbon_cost`, using the actual
    /// carbon intensity at the request's *arrival* slot instead.
    pub actual_baseline_carbon_cost: Option<f64>,
    /// Actual execution time reported by the executor, if available.
    pub execution_time_sec: Option<f64>,
    /// Actual baseline execution time, if available.
    pub baseline_execution_time_sec: Option<f64>,
}

/// Response of `GET /v1/stats` — counts of tracked requests by status plus
/// descriptive fleet-wide error telemetry. This aggregate is not a QoS limit:
/// hard error constraints are scoped to each request's QoS profile.
#[derive(Debug, Serialize, Default)]
pub struct StatsResponse {
    pub total: usize,
    pub pending: usize,
    pub scheduled: usize,
    pub dispatched: usize,
    pub completed: usize,
    pub failed: usize,
    /// Effective scheduler policy name, including aliases such as
    /// `2f_replan`, when service state has engine configuration.
    pub solver_strategy: Option<String>,
    /// Configured request threshold for a full batch; actual solver input
    /// sizes are reported separately in `solver_timing`.
    pub configured_batch_size: Option<usize>,
    /// Whether flavour estimates are being learned from executor results.
    pub estimate_learning: bool,
    /// Learned flavour estimates per profile ID; only profiles with at least
    /// one measurement appear.
    pub learned_estimates: Option<BTreeMap<String, Vec<LearnedFlavour>>>,
    /// Average `error` (%) across every assignment ever committed, updated
    /// in place by real outcomes when available (see `POST /v1/callback/{id}`).
    /// `null` if nothing has been scheduled yet.
    pub global_error_avg: Option<f64>,
    pub global_error_count: u64,
    /// Distinct requests whose latest committed placement used a fallback.
    /// `None` means no live scheduler statistics reader is attached.
    pub fallback_assigned_count: Option<u64>,
    /// Sum of assigned-flavour `execution_time_sec` callback measurements.
    /// The separate Accurate baseline execution time is not included.
    pub cumulative_executor_time_sec: Option<f64>,
    /// Cumulative scheduler solver timings for this service process. `null`
    /// for embedded/test states without an attached live scheduler.
    pub solver_timing: Option<SolverTimingResponse>,
}

/// Solver-specific timing and batch-size metrics exposed in `/v1/stats`.
#[derive(Debug, Serialize)]
pub struct SolverTimingResponse {
    /// Successfully committed solver invocations.
    pub solver_runs: u64,
    /// Sum of all successful solver invocation durations in milliseconds.
    /// With parallel workers this can exceed wall-clock run duration.
    pub cumulative_solver_time_ms: f64,
    /// Arithmetic mean of solver invocation durations in milliseconds.
    pub avg_solver_ms_per_batch: f64,
    /// Cumulative solver time divided by the number of input requests across
    /// all solves; requests that are replanned count again each time.
    pub avg_solver_ms_per_solver_input_request: f64,
    /// Arithmetic mean number of request inputs per successful solver run.
    pub average_batch_size: f64,
    /// Smallest successful solver input size; zero means there were no runs.
    pub min_batch_size: usize,
    /// Largest successful solver input size.
    pub max_batch_size: usize,
}

/// Response of `GET /v1/horizon` and (in abbreviated form) `GET /ready`.
///
/// The engine's DP solver allocates arrays sized to the whole planning
/// horizon (`Config::total_slots`) on every batch solve, so `total_slots` is a hard, finite ceiling rather than a true
/// rolling window. This endpoint lets an orchestrator (k8s, docker-compose)
/// detect the horizon running out and roll a replacement instance before it
/// does, using `GET /ready` as the readiness probe.
#[derive(Debug, Serialize)]
pub struct HorizonResponse {
    pub current_slot: i32,
    pub total_slots: i32,
    pub used_fraction: f64,
    /// `used_fraction >= ServiceConfig::horizon_ready_threshold`.
    pub near_exhaustion: bool,
}

// ─── Fine-grained monitoring DTOs ───────────────────────────────────────────

/// Query parameters for assignment listing and error-history endpoints.
#[derive(Debug, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct AssignmentsQuery {
    #[serde(default)]
    pub from_slot: Option<i32>,
    #[serde(default)]
    pub to_slot: Option<i32>,
    #[serde(default)]
    pub flavour: Option<String>,
    /// Filter by stable QoS budget ID.
    #[serde(default)]
    pub qos_profile_id: Option<String>,
}

/// Profile filter for cost metrics; slot filters do not apply to cost totals.
#[derive(Debug, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct CostMetricsQuery {
    /// Optional stable QoS budget ID; absent means all profiles.
    #[serde(default)]
    pub qos_profile_id: Option<String>,
}

/// DTO for a single assignment returned in `GET /v1/assignments`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct AssignmentItem {
    pub request_id: u64,
    pub qos_profile_id: String,
    pub scheduled_slot: i32,
    pub flavour_name: String,
    pub carbon_cost: f64,
    pub error: f64,
    #[serde(rename = "flavour_duration_sec")]
    pub flavour_duration: f64,
    pub arrival_slot: Option<i32>,
    pub deadline_slot: Option<i32>,
    pub assignment_time: f64,
}

/// Detailed slot status for `GET /v1/slots/{slot}`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct SlotDetailResponse {
    pub slot: i32,
    pub total_requests: usize,
    pub flavour_counts: std::collections::HashMap<String, usize>,
    pub total_carbon_cost: f64,
    pub capacity_multiplier: f64,
    pub forecast_carbon_intensity: Option<f64>,
    pub actual_carbon_intensity: Option<f64>,
}

/// Fine-grained cost breakdown for `GET /v1/metrics/costs`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct CostMetricsResponse {
    /// `None` means totals cover every QoS profile; otherwise all request
    /// totals are restricted to this profile. Capacity tiers remain global.
    pub qos_profile_id: Option<String>,
    pub current_actual_carbon_cost: f64,
    pub current_actual_baseline_carbon_cost: f64,
    pub actual_carbon_saving_pct: Option<f64>,
    pub forecasted_pending_carbon_cost: f64,
    pub total_forecasted_carbon_cost: f64,
    pub total_baseline_carbon_cost: f64,
    /// Shared slot-pricing policy. It is intentionally not profile-scoped.
    pub capacity_tiers: Vec<crate::types::CapacityTier>,
}

/// Slot error item for `GET /v1/metrics/error-history`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct SlotErrorItem {
    pub slot: i32,
    /// Assignment count and average grouped by scheduled slot.
    pub request_count: usize,
    pub average_error: f64,
    /// Window average captured at the last state update in this scheduler slot.
    /// It uses the configured future/past range and linearly decayed past.
    #[serde(default)]
    pub window_error: Option<f64>,
    /// Global/profile cumulative average captured at the same event-time point.
    #[serde(default)]
    pub cumulative_error: Option<f64>,
}

/// Error history response for `GET /v1/metrics/error-history`.
#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct ErrorHistoryResponse {
    pub current_slot: i32,
    /// Selected budget identity; `None` means this is descriptive fleet telemetry.
    #[serde(default)]
    pub qos_profile_id: Option<String>,
    /// Cumulative error for the selected QoS budget, if one was selected.
    #[serde(default)]
    pub profile_error_avg: Option<f64>,
    #[serde(default)]
    pub error_semantics: Option<String>,
    /// Fleet-wide descriptive average. Do not compare it against a profile QoS threshold.
    pub global_error_avg: Option<f64>,
    /// Legacy profile/task threshold lookup by stable profile ID.
    pub max_error_threshold: f64,
    pub task_thresholds: std::collections::HashMap<String, f64>,
    #[serde(default)]
    pub window_past: i32,
    #[serde(default)]
    pub window_future: i32,
    /// Additional preceding slots included with linear decay in `window_error`.
    #[serde(default)]
    pub window_past_decay_slots: i32,
    pub slots: Vec<SlotErrorItem>,
}
