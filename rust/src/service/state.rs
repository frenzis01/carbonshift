//! Shared application state for the REST service.

use std::collections::HashMap;
use std::fmt;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime};
use tokio::sync::Notify;

use crate::engine::config::Config;
use crate::engine::qos::{
    CumulativeErrorPolicy, DEFAULT_TASK_ERROR_SEMANTICS, ErrorWindowPolicy, QosProfile,
    QosProfileId, TaskKindId,
};
use crate::engine::scheduler::SchedulerStatisticsReader;
use crate::engine::shared_state::SharedState;
use crate::engine::types::Flavour;
use crate::metrics_logger::MetricsLogger;
use crate::service::archive::RequestArchive;
use crate::service::estimates::EstimateLearner;
use crate::service::models::RequestStatus;
use chrono::{SecondsFormat, Utc};

/// Wall-clock position captured when CarbonShift's local slot zero is started.
///
/// The global slot identifies the shared calendar boundary; `elapsed_in_slot_ms`
/// lets the local engine reach its next transition at the next wall-clock edge.
#[derive(Debug, Clone, Copy)]
pub struct WallClockAlignment {
    /// Provider-global slot that corresponds to CarbonShift local slot zero.
    pub global_slot: i32,
    /// UTC start boundary of CarbonShift local slot zero.
    pub slot_start_utc: SystemTime,
    /// Elapsed milliseconds within the active wall-clock slot at startup.
    pub elapsed_in_slot_ms: u64,
}

/// Calculate the global slot and elapsed fraction for a wall-clock instant.
///
/// This keeps CarbonShift's local horizon zero-based while ensuring local slot
/// transitions land on the same epoch-anchored boundaries as the provider.
pub fn wall_clock_alignment(
    now: SystemTime,
    // The service default is 2020-01-01 00:00:00 UTC; the environment may override it.
    epoch: SystemTime,
    // The service's effective slot duration, in seconds.
    slot_duration_secs: f64,
) -> Result<WallClockAlignment, String> {
    let slot_duration = Duration::try_from_secs_f64(slot_duration_secs)
        .map_err(|error| format!("invalid slot duration: {error}"))?;
    let slot_duration_ms = u64::try_from(slot_duration.as_millis())
        .map_err(|error| format!("slot duration is too large: {error}"))?;
    if slot_duration_ms == 0 {
        return Err("slot duration must be at least one millisecond".to_string());
    }

    // Keep the global slot number tied to the shared epoch, not to process uptime.
    let elapsed = now
        .duration_since(epoch)
        .map_err(|error| format!("provider epoch is in the future: {error}"))?;
    let elapsed_ms = u64::try_from(elapsed.as_millis())
        .map_err(|error| format!("elapsed wall time is too large: {error}"))?;
    // The quotient is the global slot; the remainder seeds local slot zero so
    // CarbonShift reaches the next boundary at the correct wall-clock time.
    let global_slot = elapsed_ms / slot_duration_ms;
    let global_slot = i32::try_from(global_slot)
        .map_err(|error| format!("global slot does not fit the service index: {error}"))?;
    let slot_offset_ms = u64::try_from(global_slot)
        .map_err(|error| format!("global slot is negative: {error}"))?
        .checked_mul(slot_duration_ms)
        .ok_or_else(|| "slot boundary offset overflowed".to_string())?;
    let slot_start_utc = epoch
        .checked_add(Duration::from_millis(slot_offset_ms))
        .ok_or_else(|| "slot boundary is outside the system clock range".to_string())?;

    Ok(WallClockAlignment {
        global_slot,
        slot_start_utc,
        elapsed_in_slot_ms: elapsed_ms % slot_duration_ms,
    })
}

/// Per-request bookkeeping that lives outside the scheduling engine: the
/// caller's callback URL, the opaque payload to forward to the executor, and
/// where the request currently stands in the dispatch/callback lifecycle.
/// The engine (`SharedState`) only knows about `Request`/`Assignment`; it has
/// no notion of HTTP callbacks.
pub struct TrackedRequest {
    pub callback_url: Option<String>,
    /// Small task label retained for history responses after the large payload is dropped.
    pub task: Option<String>,
    pub payload: serde_json::Value,
    pub status: RequestStatus,
    pub error: Option<String>,
    /// True once the executor has called back for this request. Kept separate
    /// from `status` because dispatch failures are also marked `Failed`.
    pub executor_callback_received: bool,
    /// Number of failed dispatch attempts to the executor so far.
    pub dispatch_attempts: u32,
    /// Backoff gate: the dispatcher skips this request until this instant.
    pub next_attempt_at: Option<Instant>,
    /// What this request would have cost with the "no carbonshift" baseline:
    /// most-accurate flavour, executed immediately at its arrival slot (see
    /// `handlers::compute_baseline_carbon_cost`). Computed once at submit
    /// time so it stays comparable even after the real assignment changes.
    pub baseline_carbon_cost: f64,
    /// Duration in seconds of the accurate flavour used to compute baseline_carbon_cost.
    pub baseline_duration: f64,
    /// Slot the request arrived at — needed to look up the *actual* (not
    /// forecast) carbon intensity for that slot once known, to correct
    /// `baseline_carbon_cost` the same way `Assignment::carbon_cost` gets
    /// corrected (see `executor_callback`).
    pub arrival_slot: i32,
    /// QoS budget identity selected when the request was accepted.
    pub qos_profile_id: QosProfileId,
    /// Executor measurements retained for scheduler-owned monitoring.
    pub actual_carbon_cost: Option<f64>,
    pub actual_baseline_carbon_cost: Option<f64>,
    pub actual_error_pct: Option<f64>,
    pub execution_time_sec: Option<f64>,
    pub baseline_execution_time_sec: Option<f64>,
}

impl TrackedRequest {
    pub fn new(
        callback_url: Option<String>,
        payload: serde_json::Value,
        baseline_carbon_cost: f64,
        baseline_duration: f64,
        arrival_slot: i32,
        qos_profile_id: QosProfileId,
    ) -> Self {
        let task = payload
            .get("task")
            .and_then(serde_json::Value::as_str)
            .map(str::to_owned);
        Self {
            callback_url,
            task,
            payload,
            status: RequestStatus::Pending,
            error: None,
            executor_callback_received: false,
            dispatch_attempts: 0,
            next_attempt_at: None,
            baseline_carbon_cost,
            baseline_duration,
            arrival_slot,
            qos_profile_id,
            actual_carbon_cost: None,
            actual_baseline_carbon_cost: None,
            actual_error_pct: None,
            execution_time_sec: None,
            baseline_execution_time_sec: None,
        }
    }
}

/// HTTP/service-layer knobs, kept separate from the engine's `Config` since
/// they govern the REST/dispatch machinery rather than scheduling itself.
#[derive(Clone)]
pub struct ServiceConfig {
    /// Base URL of the external executor. `None` = dry-run: the dispatcher
    /// logs what it would have sent instead of making a request.
    pub executor_url: Option<String>,
    /// Base URL this service is reachable at, used to build the
    /// `callback_url` handed to the executor (e.g. `http://localhost:8080`).
    pub self_base_url: String,
    /// How long `POST /v1/requests` waits for the solver to assign a slot
    /// before returning a `pending` response instead of `scheduled`.
    pub submit_wait_timeout_secs: f64,
    /// Maximum time the provider's close-slot request waits for due executor
    /// callbacks after pending work has been flushed and dispatched.
    pub slot_close_drain_timeout_secs: u64,
    /// Allow `callback_url`s pointing at loopback/private addresses
    /// (otherwise rejected as a basic SSRF guard). Only for local testing.
    pub allow_private_callbacks: bool,
    /// If set, `POST /v1/requests` and `GET /v1/requests/{id}` require an
    /// `X-API-Key` header matching this value.
    pub api_key: Option<String>,
    /// If set, `POST /v1/callback/{id}` requires an `X-Executor-Token`
    /// header matching this value.
    pub executor_token: Option<String>,
    /// Give up on dispatching a request to the executor after this many
    /// failed attempts, marking it `Failed`.
    pub executor_max_retries: u32,
    /// Exponential backoff base delay between dispatch retries.
    pub executor_retry_base_ms: u64,
    /// Cap on the exponential backoff delay.
    pub executor_retry_max_ms: u64,
    /// Fraction of `Config::total_slots` used (by wall-clock elapsed time)
    /// beyond which `GET /ready` starts returning 503, signalling an
    /// orchestrator to roll a replacement instance before the horizon is
    /// exhausted (see notes/PROJECT_DOCUMENTATION.md).
    pub horizon_ready_threshold: f64,
    /// How often the dispatcher polls for newly-committed assignments ready
    /// to send to the executor. Lower this (e.g. to 10-20ms) for snappier
    /// "fake time" emulation tests; the default is fine for real-time use.
    pub dispatcher_poll_interval_ms: u64,
    /// Directory where the production service creates one settled-request
    /// JSONL archive per process run.
    pub request_archive_dir: String,
}

/// The subset of scheduler configuration needed by the HTTP service.
#[derive(Clone)]
pub struct ServiceSchedulerConfig {
    /// Effective strategy name, preserving `2f_replan` as a reportable policy.
    pub solver_strategy: String,
    /// Configured number of new requests that normally triggers a full batch.
    /// Actual solver inputs can be larger after replanning or smaller on flush.
    pub configured_batch_size: usize,
    /// Number of slots in the scheduler's finite planning horizon.
    pub total_slots: i32,
    /// Effective wall-clock duration of one slot after speed scaling.
    pub effective_slot_duration_secs: f64,
    /// Whether slot advancement is controlled through the manual-clock API.
    pub manual_clock: bool,
    /// Default execution flavours for requests without a task override.
    pub flavours: Vec<Flavour>,
    /// Conversion factor from intensity and duration to carbon cost.
    pub carbon_cost_duration_scale: f64,
    /// Global maximum average error accepted by the scheduler.
    pub max_error_threshold: f64,
    /// Number of preceding slots included in the error window.
    pub error_window_past: i32,
    /// Number of following slots included in the error window.
    pub error_window_future: i32,
    /// Additional preceding slots included with linear decay.
    pub error_window_past_decay_slots: i32,
    /// Whether to enforce a per-profile cumulative error constraint.
    pub cumulative_error_enabled: bool,
    /// Whether the per-profile cumulative error constraint is hard.
    pub cumulative_error_hard: bool,
}

/// Outcome of registering a profile under a stable shared ID.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProfileRegistration {
    Created,
    AlreadyRegistered,
}

/// Invalid profile data or conflicting reuse of an existing profile ID.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProfileRegistryError {
    Invalid(String),
    Conflict(QosProfileId),
}

impl fmt::Display for ProfileRegistryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(message) => f.write_str(message),
            Self::Conflict(profile_id) => {
                write!(
                    f,
                    "profile_id {profile_id} is already registered with different settings"
                )
            }
        }
    }
}

/// In-memory registry for reusable QoS profiles.
///
/// Registration is idempotent for identical definitions and immutable for a
/// given ID, preventing one client from silently changing another client's
/// budget or the interpretation of existing assignments.
#[derive(Clone)]
pub struct QosProfileRegistry {
    profiles: Arc<RwLock<HashMap<QosProfileId, QosProfile>>>,
}

impl QosProfileRegistry {
    fn from_config(cfg: &Config) -> Self {
        let profiles = DEFAULT_TASK_ERROR_SEMANTICS
            .iter()
            .map(|(task_kind_name, error_semantics)| {
                let task_kind =
                    TaskKindId::parse(*task_kind_name).expect("valid default task kind");
                let task_suffix = task_kind.as_str().replace('_', "-");
                let profile_id = QosProfileId::parse(format!("default-{task_suffix}"))
                    .expect("valid default profile ID");
                let profile = QosProfile {
                    profile_id: profile_id.clone(),
                    task_kind,
                    flavours: cfg.flavours.clone(),
                    error_semantics: (*error_semantics).to_string(),
                    max_error_threshold: cfg.max_error_threshold,
                    error_window: ErrorWindowPolicy {
                        past_slots: cfg.error_window_past,
                        future_slots: cfg.error_window_future,
                        past_decay_slots: cfg.error_window_past_decay_slots,
                    },
                    cumulative_error: CumulativeErrorPolicy {
                        enabled: cfg.global_error_constraint_enabled,
                        hard: cfg.global_error_constraint_hard,
                    },
                };
                (profile_id, profile)
            })
            .collect();
        Self {
            profiles: Arc::new(RwLock::new(profiles)),
        }
    }

    pub fn register(
        &self,
        profile: QosProfile,
    ) -> Result<ProfileRegistration, ProfileRegistryError> {
        QosProfileId::parse(profile.profile_id.as_str().to_string())
            .map_err(ProfileRegistryError::Invalid)?;
        profile.validate().map_err(ProfileRegistryError::Invalid)?;

        let mut profiles = self.profiles.write().unwrap();
        match profiles.get(&profile.profile_id) {
            Some(existing) if existing == &profile => Ok(ProfileRegistration::AlreadyRegistered),
            Some(_) => Err(ProfileRegistryError::Conflict(profile.profile_id)),
            None => {
                profiles.insert(profile.profile_id.clone(), profile);
                Ok(ProfileRegistration::Created)
            }
        }
    }

    pub fn get(&self, profile_id: &QosProfileId) -> Option<QosProfile> {
        self.profiles.read().unwrap().get(profile_id).cloned()
    }

    pub fn get_by_str(&self, profile_id: &str) -> Result<Option<QosProfile>, String> {
        let profile_id = QosProfileId::parse(profile_id.to_string())?;
        Ok(self.get(&profile_id))
    }

    pub fn default_for_task_kind(&self, task_kind: &TaskKindId) -> Option<QosProfile> {
        let suffix = task_kind.as_str().replace('_', "-");
        let profile_id = QosProfileId::parse(format!("default-{suffix}")).ok()?;
        self.get(&profile_id)
    }

    pub fn list(&self) -> Vec<QosProfile> {
        let mut profiles: Vec<_> = self.profiles.read().unwrap().values().cloned().collect();
        profiles.sort_by(|left, right| left.profile_id.cmp(&right.profile_id));
        profiles
    }
}

impl ServiceSchedulerConfig {
    fn from_config(cfg: &Config) -> Self {
        Self {
            solver_strategy: if cfg.solver.replan_future_assignments {
                "2f_replan".to_owned()
            } else {
                cfg.solver.solver_strategy.clone()
            },
            configured_batch_size: cfg.solver.batch_size,
            total_slots: cfg.total_slots,
            effective_slot_duration_secs: cfg.effective_slot_duration_secs(),
            manual_clock: cfg.simulation.manual_clock,
            flavours: cfg.flavours.clone(),
            carbon_cost_duration_scale: cfg.carbon_cost_duration_scale,
            max_error_threshold: cfg.max_error_threshold,
            error_window_past: cfg.error_window_past,
            error_window_future: cfg.error_window_future,
            error_window_past_decay_slots: cfg.error_window_past_decay_slots,
            cumulative_error_enabled: cfg.global_error_constraint_enabled,
            cumulative_error_hard: cfg.global_error_constraint_hard,
        }
    }
}

#[derive(Clone)]
pub struct AppState {
    pub shared_state: SharedState,
    pub scheduler: ServiceSchedulerConfig,
    /// Sum of executor-reported assigned-flavour `execution_time_sec` values
    /// for callbacks received during this service process.
    pub cumulative_executor_time_sec: Arc<Mutex<f64>>,
    /// Live engine statistics for service responses; absent only in embedded
    /// or test states that were constructed without a running scheduler.
    pub scheduler_statistics: Option<SchedulerStatisticsReader>,
    /// Present only when flavour estimates are learned from executor results.
    pub estimate_learner: Option<Arc<EstimateLearner>>,
    pub qos_profiles: QosProfileRegistry,
    /// Optional sink for immutable profile definitions received by the service.
    pub profile_metrics_logger: Option<Arc<MetricsLogger>>,
    /// `None` for tests/embedded callers that intentionally disable persistence.
    /// The production binary always supplies an opened per-run archive.
    pub request_archive: Option<Arc<RequestArchive>>,
    pub(crate) archive_sweep_notify: Arc<Notify>,
    pub http: reqwest::Client,
    pub service_cfg: Arc<ServiceConfig>,
    pub tracked: Arc<Mutex<HashMap<u64, TrackedRequest>>>,
    /// Precomputed carbon-intensity forecast (index = slot), used only to
    /// compute `TrackedRequest::baseline_carbon_cost` — the real scheduling
    /// decision is entirely the engine's own concern.
    pub carbon_forecast: Arc<RwLock<Vec<f64>>>,
    /// How many requests have arrived at each slot so far, used to give the
    /// hypothetical baseline the same per-slot capacity-tier repricing an
    /// immediate/no-batching execution would have faced.
    pub baseline_slot_counts: Arc<Mutex<HashMap<i32, i64>>>,
    /// Real (not forecast) carbon intensity per slot, reported by the provider
    /// piggybacked on `POST /v1/admin/advance-slot` (see
    /// `handlers::advance_slot`). Used to correct already-committed
    /// `carbon_cost`/`baseline_carbon_cost` after the fact (see
    /// `handlers::executor_callback`). The scheduler also plans the entered
    /// slot with this value through `SharedState::set_observed_intensity`,
    /// while the stored forecast stays untouched so this ratio keeps meaning.
    pub actual_carbon_intensity: Arc<Mutex<HashMap<i32, f64>>>,

    /// Offset from the provider's fixed-epoch global slot numbers to the local
    /// engine horizon. Manual mode learns it from the provider's first announce;
    /// realtime mode installs it from the shared epoch at service startup.
    pub slot_epoch_offset: Arc<Mutex<Option<i32>>>,
    /// UTC start of engine slot zero. Manual announcements or realtime startup
    /// align this anchor to the shared wall-clock boundary.
    pub slot_epoch_start_utc: Arc<Mutex<SystemTime>>,
    /// Highest manual-clock slot whose client submissions have been closed.
    /// Submissions and slot closure share this lock so an accepted request
    /// cannot race in after the close-slot barrier has started.
    pub closed_through_slot: Arc<Mutex<i32>>,
    next_id: Arc<AtomicU64>,
}

/// Outbound HTTP client shared by executor dispatch and caller callbacks.
///
/// It never follows redirects: the callback URL is validated once at
/// submission, and following a redirect would let a validated public URL
/// bounce the service to an address that validation would have refused. The
/// timeouts keep a stalled peer from pinning the dispatcher loop (which would
/// also stall `close-slot`) or from accumulating detached callback tasks.
fn build_http_client() -> reqwest::Client {
    reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(30))
        .build()
        .expect("static HTTP client configuration is valid")
}

impl AppState {
    pub fn new(
        shared_state: SharedState,
        cfg: Arc<Config>,
        service_cfg: ServiceConfig,
        carbon_forecast: Arc<RwLock<Vec<f64>>>,
    ) -> Self {
        Self::new_inner(shared_state, cfg, service_cfg, carbon_forecast, None, None)
    }

    /// Construct service state with the shared metrics logger so the profile
    /// catalog is emitted at startup and when new definitions are registered.
    pub fn new_with_metrics_logger(
        shared_state: SharedState,
        cfg: Arc<Config>,
        service_cfg: ServiceConfig,
        carbon_forecast: Arc<RwLock<Vec<f64>>>,
        metrics_logger: Arc<MetricsLogger>,
    ) -> Self {
        Self::new_inner(
            shared_state,
            cfg,
            service_cfg,
            carbon_forecast,
            Some(metrics_logger),
            None,
        )
    }

    /// Construct service state with its persistent per-run request archive.
    pub fn new_with_metrics_logger_and_archive(
        shared_state: SharedState,
        cfg: Arc<Config>,
        service_cfg: ServiceConfig,
        carbon_forecast: Arc<RwLock<Vec<f64>>>,
        metrics_logger: Arc<MetricsLogger>,
        request_archive: Arc<RequestArchive>,
    ) -> Self {
        Self::new_inner(
            shared_state,
            cfg,
            service_cfg,
            carbon_forecast,
            Some(metrics_logger),
            Some(request_archive),
        )
    }

    fn new_inner(
        shared_state: SharedState,
        cfg: Arc<Config>,
        service_cfg: ServiceConfig,
        carbon_forecast: Arc<RwLock<Vec<f64>>>,
        profile_metrics_logger: Option<Arc<MetricsLogger>>,
        request_archive: Option<Arc<RequestArchive>>,
    ) -> Self {
        // Tests and integrations can construct AppState without a live
        // BatchScheduler. Initialize the shared policy here too; in the
        // service binary the scheduler constructor has already done so.
        shared_state.initialize_capacity_tiers(cfg.capacity_tiers.clone());
        let qos_profiles = QosProfileRegistry::from_config(&cfg);
        let profile_error_windows = qos_profiles
            .list()
            .into_iter()
            .map(|profile| (profile.profile_id, profile.error_window))
            .collect();
        shared_state.initialize_error_history_windows(
            ErrorWindowPolicy {
                past_slots: cfg.error_window_past,
                future_slots: cfg.error_window_future,
                past_decay_slots: cfg.error_window_past_decay_slots,
            },
            profile_error_windows,
        );
        if let Some(logger) = &profile_metrics_logger {
            for profile in qos_profiles.list() {
                logger.log_qos_profile(&profile);
            }
        }
        let engine_elapsed =
            Duration::try_from_secs_f64(shared_state.virtual_elapsed_secs().max(0.0))
                .expect("engine virtual elapsed time must be finite and non-negative");
        let slot_epoch_start_utc = SystemTime::now()
            .checked_sub(engine_elapsed)
            .expect("engine slot-zero UTC anchor is outside the system clock range");
        Self {
            slot_epoch_offset: Arc::new(Mutex::new(None)),
            slot_epoch_start_utc: Arc::new(Mutex::new(slot_epoch_start_utc)),
            shared_state,
            scheduler: ServiceSchedulerConfig::from_config(&cfg),
            cumulative_executor_time_sec: Arc::new(Mutex::new(0.0)),
            scheduler_statistics: None,
            estimate_learner: None,
            qos_profiles,
            profile_metrics_logger,
            request_archive,
            archive_sweep_notify: Arc::new(Notify::new()),
            http: build_http_client(),
            service_cfg: Arc::new(service_cfg),
            tracked: Arc::new(Mutex::new(HashMap::new())),
            carbon_forecast,
            baseline_slot_counts: Arc::new(Mutex::new(HashMap::new())),
            actual_carbon_intensity: Arc::new(Mutex::new(HashMap::new())),
            closed_through_slot: Arc::new(Mutex::new(-1)),
            next_id: Arc::new(AtomicU64::new(1)),
        }
    }

    /// Attach the running scheduler's read-only metrics handle to this service
    /// state so `/v1/stats` can report solve timings without owning its thread.
    pub fn set_scheduler_statistics(&mut self, statistics: SchedulerStatisticsReader) {
        self.scheduler_statistics = Some(statistics);
    }

    /// Start learning flavour estimates. Call before serving profile
    /// registrations, which carry the prior sample counts.
    pub fn enable_estimate_learning(&mut self) {
        self.estimate_learner = Some(Arc::new(EstimateLearner::default()));
    }

    pub(crate) fn notify_archive_sweep(&self) {
        self.archive_sweep_notify.notify_one();
    }

    pub fn next_request_id(&self) -> u64 {
        self.next_id.fetch_add(1, Ordering::Relaxed)
    }

    /// Ratio of actual-to-forecast carbon intensity at `slot`, if the client
    /// ever reported an actual reading for it — `None` otherwise (nothing
    /// to correct with).
    pub fn carbon_intensity_ratio(&self, slot: i32) -> Option<f64> {
        let actual = *self.actual_carbon_intensity.lock().unwrap().get(&slot)?;
        let forecast = *self.carbon_forecast.read().unwrap().get(slot as usize)?;
        if forecast <= 0.0 {
            None
        } else {
            Some(actual / forecast)
        }
    }

    /// Re-anchor engine slot zero using a known UTC boundary for `slot`.
    pub fn set_slot_time_anchor(
        &self,
        slot: i32,
        slot_start_utc: SystemTime,
    ) -> Result<(), String> {
        if slot < 0 {
            return Err(format!("engine slot must be non-negative, got {slot}"));
        }
        let offset = Duration::try_from_secs_f64(
            self.scheduler.effective_slot_duration_secs * f64::from(slot),
        )
        .map_err(|error| format!("invalid slot time offset: {error}"))?;
        let epoch_start = slot_start_utc
            .checked_sub(offset)
            .ok_or_else(|| "slot-zero UTC anchor is outside the system clock range".to_string())?;
        *self.slot_epoch_start_utc.lock().unwrap() = epoch_start;
        Ok(())
    }

    /// Apply the wall-clock origin captured before the scheduler loop starts.
    ///
    /// Unlike a provider announcement, realtime mode has no peer tick to teach
    /// CarbonShift the global-to-local offset, so install that same mapping at
    /// startup instead.
    pub fn set_wall_clock_alignment(&self, alignment: WallClockAlignment) {
        *self.slot_epoch_offset.lock().unwrap() = Some(alignment.global_slot);
        *self.slot_epoch_start_utc.lock().unwrap() = alignment.slot_start_utc;
    }

    /// Return the RFC 3339 UTC boundary for an engine slot.
    pub fn execute_at_for_slot(&self, slot: i32) -> Result<String, String> {
        if slot < 0 {
            return Err(format!("engine slot must be non-negative, got {slot}"));
        }
        let offset = Duration::try_from_secs_f64(
            self.scheduler.effective_slot_duration_secs * f64::from(slot),
        )
        .map_err(|error| format!("invalid slot time offset: {error}"))?;
        let epoch_start = *self.slot_epoch_start_utc.lock().unwrap();
        let boundary = epoch_start
            .checked_add(offset)
            .ok_or_else(|| "slot UTC boundary is outside the system clock range".to_string())?;
        Ok(chrono::DateTime::<Utc>::from(boundary).to_rfc3339_opts(SecondsFormat::Millis, true))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::engine::config::Config;
    use crate::engine::shared_state::SharedState;
    use crate::types::CapacityTier;
    use std::sync::RwLock;
    use std::time::UNIX_EPOCH;

    #[test]
    fn realtime_alignment_starts_local_slot_zero_at_the_current_boundary() {
        let epoch = UNIX_EPOCH + Duration::from_secs(1_700_000_000);
        let now = epoch + Duration::from_secs(16 * 60 * 60 + 43 * 60);
        let alignment = wall_clock_alignment(now, epoch, 60.0 * 60.0).unwrap();

        assert_eq!(alignment.global_slot, 16);
        assert_eq!(
            alignment.slot_start_utc,
            epoch + Duration::from_secs(16 * 60 * 60)
        );
        assert_eq!(alignment.elapsed_in_slot_ms, 43 * 60 * 1000);
    }

    #[test]
    fn realtime_alignment_uses_half_hour_boundaries() {
        let epoch = UNIX_EPOCH;
        let now = epoch + Duration::from_secs(16 * 60 * 60 + 43 * 60);
        let alignment = wall_clock_alignment(now, epoch, 30.0 * 60.0).unwrap();

        assert_eq!(alignment.global_slot, 33);
        assert_eq!(
            alignment.slot_start_utc,
            epoch + Duration::from_secs(16 * 60 * 60 + 30 * 60)
        );
        assert_eq!(alignment.elapsed_in_slot_ms, 13 * 60 * 1000);
    }

    #[test]
    fn service_scheduler_projection_preserves_custom_runtime_settings() {
        let mut cfg = Config::default();
        cfg.total_slots = 37;
        cfg.slot_duration_seconds = 120.0;
        cfg.solver.batch_size = 9;
        cfg.solver.solver_strategy = "2f".to_owned();
        cfg.solver.replan_future_assignments = true;
        cfg.simulation.slot_speed_scale = 0.25;
        cfg.simulation.manual_clock = true;
        cfg.flavours = vec![Flavour {
            name: "ServiceSentinel".to_string(),
            error: 3.75,
            duration: 91.0,
        }];
        cfg.capacity_tiers = vec![
            CapacityTier {
                max_requests: Some(9),
                multiplier: 2.25,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 7.0,
            },
        ];
        cfg.carbon_cost_duration_scale = 0.375;
        cfg.max_error_threshold = 8.25;
        cfg.error_window_past = 5;
        cfg.error_window_future = 7;

        let service = ServiceSchedulerConfig::from_config(&cfg);

        assert_eq!(service.solver_strategy, "2f_replan");
        assert_eq!(service.configured_batch_size, 9);
        assert_eq!(service.total_slots, 37);
        assert_eq!(service.effective_slot_duration_secs, 30.0);
        assert!(service.manual_clock);
        assert_eq!(service.flavours.len(), 1);
        assert_eq!(service.flavours[0].name, "ServiceSentinel");
        assert_eq!(service.flavours[0].error, 3.75);
        assert_eq!(service.flavours[0].duration, 91.0);
        assert_eq!(service.carbon_cost_duration_scale, 0.375);
        assert_eq!(service.max_error_threshold, 8.25);
        assert_eq!(service.error_window_past, 5);
        assert_eq!(service.error_window_future, 7);
        assert_eq!(
            service.error_window_past_decay_slots,
            cfg.error_window_past_decay_slots
        );
        assert_eq!(
            service.cumulative_error_enabled,
            cfg.global_error_constraint_enabled
        );
        assert_eq!(
            service.cumulative_error_hard,
            cfg.global_error_constraint_hard
        );
    }

    #[test]
    fn executor_time_uses_the_synchronized_utc_slot_boundary() {
        let mut cfg = Config::default();
        cfg.total_slots = 10;
        cfg.slot_duration_seconds = 60.0;
        let state = AppState::new(
            SharedState::new(),
            Arc::new(cfg),
            ServiceConfig {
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
                request_archive_dir: "/tmp/carbonshift-archive".to_string(),
            },
            Arc::new(RwLock::new(vec![100.0; 10])),
        );
        let provider_slot_two = UNIX_EPOCH + Duration::from_secs(1_700_000_120);
        state.set_slot_time_anchor(2, provider_slot_two).unwrap();

        assert_eq!(
            state.execute_at_for_slot(3).unwrap(),
            "2023-11-14T22:16:20.000Z"
        );

        let realtime_boundary = UNIX_EPOCH + Duration::from_secs(1_800_000_000);
        state.set_wall_clock_alignment(WallClockAlignment {
            global_slot: 59_480,
            slot_start_utc: realtime_boundary,
            elapsed_in_slot_ms: 0,
        });
        assert_eq!(*state.slot_epoch_offset.lock().unwrap(), Some(59_480));
        assert_eq!(
            state.execute_at_for_slot(0).unwrap(),
            chrono::DateTime::<Utc>::from(realtime_boundary)
                .to_rfc3339_opts(SecondsFormat::Millis, true)
        );
    }
}
