//! `carbonshift-service` — dockerizable REST front-end for the CarbonShift
//! scheduling engine. See `notes/PROJECT_DOCUMENTATION.md` for the architecture.
//!
//! Configuration is via environment variables (kept simple for containers):
//! - `LISTEN_ADDR` (default `0.0.0.0:8080`): HTTP bind address.
//! - `SELF_BASE_URL` (default `http://LISTEN_ADDR`): base URL this service is
//!   reachable at, used to build the executor callback URL.
//! - `EXECUTOR_URL` (optional): base URL of the downstream executor that
//!   receives dispatched jobs. Unset = dry-run mode (nothing is sent; used
//!   for tests).
//! - `SUBMIT_WAIT_TIMEOUT_SECS` (default `5`): how long `POST /v1/requests`
//!   waits for the solver to assign a slot before replying `202 pending`.
//! - `SLOT_CLOSE_DRAIN_TIMEOUT_SECS` (default `120`): maximum time
//!   `POST /v1/admin/close-slot` waits for pending assignments and executor
//!   callbacks before returning `503`.
//! - `TOTAL_SLOTS` (default `8640`, i.e. 24h at 10s/slot): planning horizon
//!   size. The engine currently assumes a bounded horizon (there is no rolling
//!   window; `GET /ready` signals when to replace the instance) — pick a value large enough for how long the
//!   service will run before a restart.
//! - `CARBONSHIFT_API_KEY` (optional): if set, `/v1/requests*` require an
//!   `X-API-Key` header matching this value.
//! - `CARBONSHIFT_EXECUTOR_TOKEN` (optional): if set, `/v1/callback/{id}`
//!   requires an `X-Executor-Token` header matching this value.
//! - `CARBONSHIFT_ALLOW_PRIVATE_CALLBACKS` (default `0`): allow
//!   `callback_url`s pointing at loopback/private addresses (dev/test only).
//! - `CARBONSHIFT_ARCHIVE_DIR` (default `/tmp/carbonshift-archive`): parent
//!   directory for per-run request logs. Each run creates a readable UTC
//!   timestamp directory with a two-digit hexadecimal suffix. The older
//!   `REQUEST_ARCHIVE_DIR` name is accepted as an alias.
//! - `EXECUTOR_MAX_RETRIES` (default `5`), `EXECUTOR_RETRY_BASE_MS` (default
//!   `500`), `EXECUTOR_RETRY_MAX_MS` (default `30000`): dispatcher retry
//!   policy (exponential backoff) before giving up and marking a request
//!   `Failed`.
//! - `HORIZON_READY_THRESHOLD` (default `0.9`): fraction of `TOTAL_SLOTS`
//!   elapsed beyond which `GET /ready` returns `503`, so an orchestrator can
//!   roll a replacement instance before the finite planning horizon runs out
//!   (see notes/PROJECT_DOCUMENTATION.md — there is no in-engine rolling window).
//! - `SLOT_DURATION_SECONDS` (default `10`): length of one planning slot;
//!   use `1800` for 30-minute timeslots.
//! - `PROVIDER_SLOT_MINUTES` (default derived from `SLOT_DURATION_SECONDS`):
//!   the shared wall-clock slot length; it must match the scheduler duration.
//! - `PROVIDER_EPOCH` (default `2020-01-01T00:00:00+00:00`): global slot-number
//!   origin shared with the provider and client.
//! - `MANUAL_CLOCK` (default `0`): in emulation, freezes the virtual clock
//!   except via `POST /v1/admin/advance-slot`. In realtime, local engine slot
//!   zero starts at the current epoch-aligned boundary and advances with wall
//!   time.
//! - `CARBONSHIFT_SOLVER_STRATEGY` (default `dp`): registered solver strategy
//!   name. `2f_replan` selects the `2f` engine with future-assignment
//!   replanning and automatically limits the scheduler to one solver worker.
//! - `CARBONSHIFT_BATCH_SIZE` (default `4`): number of new requests that
//!   normally triggers a full batch; slot-close flushes may solve smaller
//!   batches, while replanning may make a solver input larger.
//! - `CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM` (default `12`): maximum
//!   number of simultaneous solver workers. Emulation sets this to `1` by
//!   default to avoid multiplying DP's per-batch memory use.
//! - `DISPATCHER_POLL_INTERVAL_MS` (default `200`): how often the dispatcher
//!   checks for assignments ready to send to the executor; lower it (e.g.
//!   `20`) for snappier emulation tests.
//!
//! Shuts down gracefully on SIGINT or SIGTERM (the latter is what
//! `docker stop`/Kubernetes send), letting in-flight requests finish.

use std::path::Path;
use std::sync::{Arc, RwLock};
use std::time::{Duration, SystemTime};

use carbonshift_rs::engine::config::Config;
use carbonshift_rs::engine::metrics_logger::MetricsLogger;
use carbonshift_rs::engine::scheduler::BatchScheduler;
use carbonshift_rs::engine::shared_state::SharedState;
use carbonshift_rs::service::archive::RequestArchive;
use carbonshift_rs::service::server::build_router;
use carbonshift_rs::service::state::{AppState, ServiceConfig, wall_clock_alignment};
use carbonshift_rs::service::{archive_coordinator, dispatcher};

fn env_or(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.to_string())
}

fn env_secret(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|s| !s.trim().is_empty())
}

/// Apply the service-facing strategy name to the engine's solver settings.
///
/// Replanning is a mode of the 2F engine rather than a separate registered
/// solver. Normalize names consistently with the registry so every registered
/// strategy can be selected and the `2f_replan` alias remains case-insensitive.
fn configure_solver_strategy(cfg: &mut Config, requested: &str) {
    let strategy = requested.trim().to_ascii_lowercase();
    let (engine, replanning) = match strategy.as_str() {
        "2f_replan" => ("2f", true),
        "random_slotflav" => ("random_slot", false),
        "random_flav" => ("arrival_slot", false),
        _ => (strategy.as_str(), false),
    };
    cfg.solver.solver_strategy = engine.to_owned();
    cfg.solver.replan_future_assignments = replanning;
    if replanning {
        cfg.solver.max_batch_solver_parallelism = 1;
    }
    cfg.solver.validate_replan().unwrap_or_else(|error| {
        panic!("invalid CARBONSHIFT_SOLVER_STRATEGY={requested:?}: {error}")
    });
}

fn configure_solver_parallelism(cfg: &mut Config, requested: Option<&str>) {
    let Some(requested) = requested else {
        return;
    };
    let parallelism = requested.parse::<usize>().unwrap_or_else(|error| {
        panic!("CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM must be a positive integer: {error}")
    });
    if parallelism == 0 {
        panic!("CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM must be greater than zero");
    }
    if cfg.solver.replan_future_assignments && parallelism != 1 {
        panic!("CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM must be 1 when using 2f_replan");
    }
    cfg.solver.max_batch_solver_parallelism = parallelism;
}

fn provider_epoch() -> SystemTime {
    let raw = env_or("PROVIDER_EPOCH", "2020-01-01T00:00:00+00:00");
    chrono::DateTime::parse_from_rfc3339(&raw)
        .unwrap_or_else(|error| panic!("PROVIDER_EPOCH must be an RFC 3339 timestamp: {error}"))
        .with_timezone(&chrono::Utc)
        .into()
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt::init();

    let listen_addr = env_or("LISTEN_ADDR", "0.0.0.0:8080");
    let self_base_url = env_or("SELF_BASE_URL", &format!("http://{listen_addr}"));
    let executor_url = env_secret("EXECUTOR_URL");
    let submit_wait_timeout_secs: f64 = env_or("SUBMIT_WAIT_TIMEOUT_SECS", "5")
        .parse()
        .expect("SUBMIT_WAIT_TIMEOUT_SECS must be a number");
    let slot_close_drain_timeout_secs: u64 = env_or("SLOT_CLOSE_DRAIN_TIMEOUT_SECS", "120")
        .parse()
        .expect("SLOT_CLOSE_DRAIN_TIMEOUT_SECS must be an integer");
    assert!(
        slot_close_drain_timeout_secs > 0,
        "SLOT_CLOSE_DRAIN_TIMEOUT_SECS must be greater than zero"
    );
    let total_slots: i32 = env_or("TOTAL_SLOTS", "8640")
        .parse()
        .expect("TOTAL_SLOTS must be an integer");
    let slot_duration_seconds: f64 = env_or("SLOT_DURATION_SECONDS", "10")
        .parse()
        .expect("SLOT_DURATION_SECONDS must be a number");
    let provider_slot_minutes: f64 = env_or(
        "PROVIDER_SLOT_MINUTES",
        &(slot_duration_seconds / 60.0).to_string(),
    )
    .parse()
    .expect("PROVIDER_SLOT_MINUTES must be a number");
    if !provider_slot_minutes.is_finite()
        || (provider_slot_minutes * 60.0 - slot_duration_seconds).abs() > 1e-6
    {
        panic!(
            "PROVIDER_SLOT_MINUTES ({provider_slot_minutes}) must match \
             SLOT_DURATION_SECONDS ({slot_duration_seconds})"
        );
    }
    let manual_clock = env_or("MANUAL_CLOCK", "0") == "1";
    let provider_epoch = provider_epoch();
    let requested_solver_strategy = env_or("CARBONSHIFT_SOLVER_STRATEGY", "dp");

    let mut cfg = Config::default();
    cfg.total_slots = total_slots;
    cfg.slot_duration_seconds = slot_duration_seconds;
    // Live service: the slot clock must track wall-clock time, never skip
    // ahead (skip_empty_slots is only correct for finite offline replays).
    cfg.simulation.skip_empty_slots = false;
    cfg.simulation.slot_speed_scale = 1.0;
    cfg.simulation.manual_clock = manual_clock;
    cfg.logging.verbose = false;
    cfg.logging.enable_progress_display = false;
    cfg.logging.enable_solver_logging = env_or("CARBONSHIFT_ENABLE_SOLVER_LOGGING", "0") == "1";
    configure_solver_strategy(&mut cfg, &requested_solver_strategy);
    configure_solver_parallelism(
        &mut cfg,
        env_secret("CARBONSHIFT_MAX_BATCH_SOLVER_PARALLELISM").as_deref(),
    );
    cfg.solver.batch_size = env_or("CARBONSHIFT_BATCH_SIZE", "4")
        .parse()
        .expect("CARBONSHIFT_BATCH_SIZE must be a positive integer");
    if cfg.solver.batch_size == 0 {
        panic!("CARBONSHIFT_BATCH_SIZE must be greater than zero");
    }
    tracing::info!(
        requested_strategy = %requested_solver_strategy,
        engine = %cfg.solver.solver_strategy,
        replanning = cfg.solver.replan_future_assignments,
        max_parallelism = cfg.solver.max_batch_solver_parallelism,
        "configured scheduler solver"
    );
    let cfg = Arc::new(cfg);

    match &executor_url {
        Some(url) => tracing::info!(executor_url = %url, "executor dispatch enabled"),
        None => {
            tracing::warn!(
                "EXECUTOR_URL not set — running in dry-run mode (no dispatch will be sent)"
            )
        }
    }
    if manual_clock {
        tracing::warn!(
            "MANUAL_CLOCK=1: virtual clock frozen except via POST /v1/admin/advance-slot \
             (test/emulation mode only — never enable in production)"
        );
    }
    if env_secret("CARBONSHIFT_API_KEY").is_none() {
        tracing::warn!("CARBONSHIFT_API_KEY not set — /v1/requests* is unauthenticated");
    }
    if env_secret("CARBONSHIFT_EXECUTOR_TOKEN").is_none() {
        tracing::warn!(
            "CARBONSHIFT_EXECUTOR_TOKEN not set — /v1/callback/{{id}} is unauthenticated"
        );
    }

    let shared_state = SharedState::new();
    let carbon_forecast = carbonshift_rs::engine::scheduler::generate_carbon_intensity_forecast(
        // Placeholder forecast over the configured horizon (`TOTAL_SLOTS`);
        // the provider overwrites it with real values on every advance-slot.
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
    );

    // build one Arc<RwLock<Vec<f64>>> and hand the same Arc to both BatchScheduler::new and AppState::new.
    let shared_carbon_forecast = Arc::new(RwLock::new(carbon_forecast));

    let metrics_logger = Arc::new(MetricsLogger::new_with_profile_files(
        cfg.logging.enable_solver_logging,
        cfg.logging.solver_runs_file.clone(),
        cfg.logging.solver_assignments_file.clone(),
        cfg.logging.solver_profiles_file.clone(),
        cfg.logging.solver_profile_flavours_file.clone(),
    ));

    // No RequestGenerator: HTTP submissions feed `shared_state` directly.
    let mut scheduler = BatchScheduler::new_with_parallel_profile_batches(
        shared_state.clone(),
        cfg.clone(),
        Arc::clone(&metrics_logger),
        shared_carbon_forecast.clone(),
    );
    scheduler
        .validate_solver_strategy()
        .unwrap_or_else(|error| panic!("invalid CARBONSHIFT_SOLVER_STRATEGY: {error}"));
    // Realtime slot zero is a local horizon index, but its first transition
    // must still land on the same global wall-clock boundary as every peer.
    let realtime_alignment = if manual_clock {
        None
    } else {
        let alignment = wall_clock_alignment(
            SystemTime::now(),
            provider_epoch,
            cfg.effective_slot_duration_secs(),
        )
        .unwrap_or_else(|error| panic!("cannot align CarbonShift to the slot clock: {error}"));
        shared_state.set_virtual_elapsed_ms(alignment.elapsed_in_slot_ms);
        Some(alignment)
    };
    let service_cfg = ServiceConfig {
        executor_url,
        self_base_url,
        submit_wait_timeout_secs,
        slot_close_drain_timeout_secs,
        allow_private_callbacks: env_or("CARBONSHIFT_ALLOW_PRIVATE_CALLBACKS", "0") == "1",
        api_key: env_secret("CARBONSHIFT_API_KEY"),
        executor_token: env_secret("CARBONSHIFT_EXECUTOR_TOKEN"),
        executor_max_retries: env_or("EXECUTOR_MAX_RETRIES", "5")
            .parse()
            .expect("EXECUTOR_MAX_RETRIES must be an integer"),
        executor_retry_base_ms: env_or("EXECUTOR_RETRY_BASE_MS", "500")
            .parse()
            .expect("EXECUTOR_RETRY_BASE_MS must be an integer"),
        executor_retry_max_ms: env_or("EXECUTOR_RETRY_MAX_MS", "30000")
            .parse()
            .expect("EXECUTOR_RETRY_MAX_MS must be an integer"),
        horizon_ready_threshold: env_or("HORIZON_READY_THRESHOLD", "0.9")
            .parse()
            .expect("HORIZON_READY_THRESHOLD must be a number"),
        dispatcher_poll_interval_ms: env_or("DISPATCHER_POLL_INTERVAL_MS", "200")
            .parse()
            .expect("DISPATCHER_POLL_INTERVAL_MS must be an integer"),
        request_archive_dir: env_or(
            "CARBONSHIFT_ARCHIVE_DIR",
            &env_or("REQUEST_ARCHIVE_DIR", "/tmp/carbonshift-archive"),
        ),
    };
    // Open the run archive before starting the scheduler or accepting HTTP.
    let request_archive = Arc::new(
        RequestArchive::open(Path::new(&service_cfg.request_archive_dir))
            .unwrap_or_else(|error| panic!("cannot open request archive: {error}")),
    );
    tracing::info!(
        archive_run_id = %request_archive.run_id(),
        "opened per-run request archive"
    );
    let mut state = AppState::new_with_metrics_logger_and_archive(
        shared_state,
        cfg,
        service_cfg,
        shared_carbon_forecast,
        metrics_logger,
        request_archive,
    );
    state.set_scheduler_statistics(scheduler.statistics_reader());
    if env_or("CARBONSHIFT_LEARN_ESTIMATES", "0") == "1" {
        state.enable_estimate_learning();
        tracing::info!("learning flavour estimates from executor results");
    }
    if let Some(alignment) = realtime_alignment {
        state.set_wall_clock_alignment(alignment);
    }
    scheduler.start();
    tokio::spawn(dispatcher::run(state.clone()));
    tokio::spawn(archive_coordinator::run(
        state.clone(),
        Duration::from_millis(100),
    ));

    let app = build_router(state);
    let listener = tokio::net::TcpListener::bind(&listen_addr)
        .await
        .unwrap_or_else(|e| panic!("cannot bind {listen_addr}: {e}"));
    tracing::info!(%listen_addr, "carbonshift-service listening");

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .expect("server error");

    scheduler.stop();
}

async fn shutdown_signal() {
    let ctrl_c = async {
        tokio::signal::ctrl_c()
            .await
            .expect("failed to install Ctrl-C handler");
    };

    #[cfg(unix)]
    let terminate = async {
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("failed to install SIGTERM handler")
            .recv()
            .await;
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => tracing::info!("SIGINT received"),
        _ = terminate => tracing::info!("SIGTERM received"),
    }
}

#[cfg(test)]
mod tests {
    use super::{configure_solver_parallelism, configure_solver_strategy};
    use carbonshift_rs::engine::config::Config;
    use carbonshift_rs::engine::metrics_logger::MetricsLogger;
    use carbonshift_rs::engine::scheduler::BatchScheduler;
    use carbonshift_rs::engine::shared_state::SharedState;
    use std::sync::{Arc, RwLock};

    fn scheduler_for(config: Config) -> BatchScheduler {
        let forecast = Arc::new(RwLock::new(vec![100.0; config.total_slots as usize]));
        BatchScheduler::new_with_parallel_profile_batches(
            SharedState::new(),
            Arc::new(config),
            Arc::new(MetricsLogger::new(false, String::new(), String::new())),
            forecast,
        )
    }

    #[test]
    fn two_f_replan_selects_two_f_and_forces_one_worker() {
        let mut config = Config::default();

        configure_solver_strategy(&mut config, "2f_replan");

        assert_eq!(config.solver.solver_strategy, "2f");
        assert!(config.solver.replan_future_assignments);
        assert_eq!(config.solver.max_batch_solver_parallelism, 1);
        assert!(config.solver.validate_replan().is_ok());
    }

    #[test]
    fn ordinary_two_f_does_not_enable_replanning() {
        let mut config = Config::default();

        configure_solver_strategy(&mut config, "2f");

        assert_eq!(config.solver.solver_strategy, "2f");
        assert!(!config.solver.replan_future_assignments);
        assert_eq!(config.solver.max_batch_solver_parallelism, 12);
    }

    #[test]
    fn solver_parallelism_can_be_overridden_without_changing_the_default() {
        let mut config = Config::default();
        configure_solver_parallelism(&mut config, None);
        assert_eq!(config.solver.max_batch_solver_parallelism, 12);

        configure_solver_parallelism(&mut config, Some("1"));
        assert_eq!(config.solver.max_batch_solver_parallelism, 1);
    }

    #[test]
    #[should_panic(expected = "must be 1 when using 2f_replan")]
    fn replan_rejects_parallel_worker_overrides() {
        let mut config = Config::default();
        configure_solver_strategy(&mut config, "2f_replan");
        configure_solver_parallelism(&mut config, Some("2"));
    }

    #[test]
    fn registered_backend_strategies_are_available_to_the_service() {
        let mut config = Config::default();
        configure_solver_strategy(&mut config, "ant_colony");

        let scheduler = scheduler_for(config);

        assert!(scheduler.validate_solver_strategy().is_ok());
    }

    #[test]
    fn unknown_strategy_error_lists_backend_registry_names() {
        let mut config = Config::default();
        configure_solver_strategy(&mut config, "not_a_solver");

        let error = scheduler_for(config)
            .validate_solver_strategy()
            .unwrap_err();

        assert!(error.contains("registered strategies"));
        assert!(error.contains("ant_colony"));
    }

    #[test]
    fn nshift_random_strategy_names_map_to_the_registered_engines() {
        let mut config = Config::default();

        configure_solver_strategy(&mut config, "random_slotflav");
        assert_eq!(config.solver.solver_strategy, "random_slot");

        configure_solver_strategy(&mut config, "random_flav");
        assert_eq!(config.solver.solver_strategy, "arrival_slot");
    }
}
