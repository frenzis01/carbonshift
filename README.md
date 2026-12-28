# CarbonShift

CarbonShift is a carbon-aware workload scheduler. It assigns incoming requests to execution strategies (flavours) and time slots using carbon-intensity forecasts, while respecting deadlines and QoS error budgets. The repository contains the Rust scheduler and four supporting Python services: a client, an executor, a carbon-intensity provider, and a visualizer.

## Request flow

```text
Client --POST /v1/requests--> CarbonShift --POST /dispatch--> Executor
   ^                              ^                              |
   |                              |                              |
   +-- POST /callback <---- POST /v1/callback/{id} <--------------+
                                  ^
                                  |
                         Carbon-intensity provider
```

The client submits work to CarbonShift, never directly to the executor. CarbonShift selects the slot and flavour, dispatches due work, and receives the executor's measured result through a callback. It corrects the recorded cost and error, then forwards the result to the client. The provider supplies forecasts and observed carbon intensity; the visualizer can display live operational data or browse saved snapshots without CarbonShift running.

## Components

| Component | Path | Runtime | Purpose |
|---|---|---|---|
| Scheduler and REST service | [`rust/`](rust/) | Rust, edition 2024 | QoS-aware scheduling, carbon-cost optimization, dispatch, and callback handling |
| Client | [`services/client/`](services/client/) | Python 3.11, FastAPI | Generates or accepts request plans, submits work, and collects end-to-end metrics |
| Executor | [`services/executor/`](services/executor/) | Python 3.11, FastAPI | Runs configured Hugging Face models and reports measured execution outcomes |
| Provider | [`services/provider/`](services/provider/) | Python 3.11, FastAPI | Supplies carbon forecasts and observations and drives manual-clock emulation |
| Visualizer | [`services/visualizer/`](services/visualizer/) | Python 3.11, FastAPI | Displays live or snapshotted assignments, error tracking, costs, and carbon intensity |

The services communicate over HTTP/JSON with callback URLs. They do not use a message broker or shared database. Python services append metrics to local JSONL files; CarbonShift's queues, assignments, and QoS profile definitions are held in memory.

## Domain overview

- **Time slots:** Requests have arrival and deadline slots; assignments target a scheduled slot. All services use the same epoch and slot duration.
- **Flavours:** `Accurate`, `Balanced`, and `Fast` are execution strategies with different expected error and duration trade-offs. CarbonShift chooses a flavour; the executor runs it.
- **QoS profiles:** A stable `qos_profile_id` selects the immutable flavour and error-budget policy used for scheduling. Requests using the same profile share its budget.
- **Capacity tiers:** A global tier ladder applies nonlinear carbon-cost multipliers as the number of assignments in a slot grows. It is not a hard admission limit.
- **Carbon estimates and measurements:** Scheduling uses forecast intensity and expected flavour cost. Executor outcomes and provider observations can correct stored assignment metrics after execution.

## Quick start with Docker Compose

From the repository root (the directory containing `docker-compose.yml`), start the five services:

```sh
MANUAL_CLOCK=0 docker compose up --build
```

The default ports are CarbonShift `8080`, executor `9000`, client `8100`, provider `9100`, and visualizer `8500`. The executor downloads Hugging Face model weights on first use and stores them in the `hf-cache` Docker volume.

Submit a small request batch and inspect the client's metrics:

```sh
curl -X POST localhost:8100/run/send-batch \
  -H 'Content-Type: application/json' \
  -d '{"task":"text_generation","count":3,"deadline_seconds":30}'

curl localhost:8100/metrics/summary
```

## Manual-clock emulation

Manual-clock mode advances simulated slots without waiting for wall time. Docker Compose enables the manual clocks by default; use the one-off `emulation` service to run a plan:

```sh
docker compose down
export MANUAL_CLOCK=1 SUBMIT_WAIT_TIMEOUT_SECS=0.3
docker compose up -d --build
docker compose run --rm emulation --slots 4 --per-slot 3 --task text_generation
```

If the stack is already running in another clock mode, run `docker compose down` before restarting it with the new environment. The provider is the sole clock driver. It synchronizes CarbonShift and the executor, then ticks clients for the active slot. While clients submit requests, CarbonShift schedules work and dispatches assignments due in that slot, and the executor can process them concurrently. Before advancing, the provider waits for every client tick response and calls CarbonShift's `POST /v1/admin/close-slot`; CarbonShift flushes pending batches and waits for callbacks for assignments due in the closing slot. Only after that barrier succeeds does the provider enter the next slot, notifying CarbonShift, the executor, and then the clients. The executor's clock advance wakes its worker without waiting for inference to complete. See the provider [interface contract](services/provider/INTERFACE.md) for the full protocol.

For 30-minute slots, keep the service settings aligned:

```sh
MANUAL_CLOCK=1 \
PROVIDER_SLOT_MINUTES=30 \
EXECUTOR_SLOT_MINUTES=30 \
SLOT_DURATION_SECONDS=1800 \
docker compose up --build
```

For multi-client emulation, use the `multi-client` Compose profile and the `emulation-multi` runner defined in [`docker-compose.yml`](docker-compose.yml).

Both emulation runners save a chart-ready snapshot and a matching client-summary JSON file under `tests/emulation/snapshots/YYYYMMDD/`. Experiment snapshots use an `E<id>` filename prefix and six-character hexadecimal IDs. The multi-client summary retains labels such as `_1` and `_2`. The visualizer mounts this directory, offers `Live data` and `Choose snapshot` modes, and stops polling while a saved snapshot is selected. The visualizer can also export the currently displayed live or saved data under a custom name with the same six-character ID format; snapshots remain available after CarbonShift stops. The shared directory is mounted read/write because both the runners and the visualizer's export action can create paired files. Use `python tests/emulation/run_emulations.py --list` to inspect the matrix, `--dry-run` to preview it, and no experiment IDs to run all rows sequentially.

## Rust crate

`rust/` builds three binaries (all declared in `rust/Cargo.toml`):

| Binary | Purpose |
|---|---|
| `carbonshift-service` | The REST scheduler service used by Docker Compose. |
| `nshift` | Scenario runner behind the simulation battery. Run with `cargo run --release --bin nshift -- --config config.json` (see the module docs in `rust/src/bin/nshift/main.rs` for the JSON schema). |
| `simulate` | Older stand-alone simulator, kept for comparison. |

The service reads its settings from environment variables. The ones that matter most:

| Variable | Default | Meaning |
|---|---|---|
| `LISTEN_ADDR` | `0.0.0.0:8080` | Bind address. |
| `EXECUTOR_URL` | unset | Executor `/dispatch` URL; unset means dry-run (nothing is dispatched). |
| `TOTAL_SLOTS` | `8640` | Length of the finite planning horizon, in slots. |
| `SLOT_DURATION_SECONDS` / `PROVIDER_SLOT_MINUTES` | `10` / derived | Slot length; the two must agree or the service refuses to start. The provider and `EXECUTOR_SLOT_MINUTES` must use the same length. |
| `PROVIDER_EPOCH` | `2020-01-01T00:00:00+00:00` | Shared slot-0 anchor for all services. |
| `MANUAL_CLOCK` | `0` | Freeze the clock until the provider advances it (emulation only). |
| `CARBONSHIFT_SOLVER_STRATEGY` | `dp` | Selects a registered solver strategy; `2f_replan` selects 2F with replanning and one worker. |
| `CARBONSHIFT_BATCH_SIZE` | `4` | New-request count that normally triggers a full scheduler batch; flushes may be smaller and replanning may enlarge solver inputs. |
| `CARBONSHIFT_BATCH_SIZE` | `4` | Number of new requests that normally triggers a full scheduling batch; slot-close flushes may be smaller and replanning may enlarge solver inputs. |
| `SLOT_CLOSE_DRAIN_TIMEOUT_SECS` | `120` service / `600` Compose | Maximum time CarbonShift waits for due executor callbacks before the provider can advance; Compose gives the provider a longer `PROVIDER_NOTIFY_TIMEOUT_SECONDS` (`660`). |
| `CARBONSHIFT_API_KEY` | unset | Required as `X-API-Key` on caller routes when set. |
| `CARBONSHIFT_EXECUTOR_TOKEN` | unset | Required as `X-Executor-Token` on `/v1/callback/*` when set. |
| `CARBONSHIFT_ALLOW_PRIVATE_CALLBACKS` | `0` | Allow loopback/private callback URLs (local testing). |
| `CARBONSHIFT_ARCHIVE_DIR` (or `REQUEST_ARCHIVE_DIR`) | `/tmp/carbonshift-archive` | Where settled requests are archived as JSONL. |
| `EXECUTOR_MAX_RETRIES`, `EXECUTOR_RETRY_BASE_MS`, `EXECUTOR_RETRY_MAX_MS` | `5`, `500`, `30000` | Dispatch retry policy. |
| `HORIZON_READY_THRESHOLD` | `0.9` | `/ready` turns 503 once this fraction of the horizon is used. |

Outbound calls (executor dispatch and caller callbacks) use a 5 s connect and 30 s total timeout and never follow redirects.
The service defaults to the scheduler settings in `rust/src/engine/config.rs` (solver `dp`). Set `CARBONSHIFT_SOLVER_STRATEGY` to any strategy registered by the backend; the service validates it against that registry at startup and reports the available names on error. `2f_replan` is a service-facing alias that enables future-assignment replanning on the `2f` solver and forces the required single worker.
The one-command emulation launcher sets `HF_HUB_OFFLINE=1` to avoid repeated Hub requests when cycling the executor model cache; first download all models with `HF_HUB_OFFLINE=0` if they are not cached yet. Compose defaults the executor cache to nine loaded models for multi-task comparisons.
`GET /v1/stats` also reports `solver_timing` for the running service: cumulative successful solver time, average time per batch and solver input request, and mean/minimum/maximum solver batch sizes. The mean/min/max sizes include replanned requests each time they are included in a solve. Cumulative solver time sums invocation durations (so parallel solver runs can make it greater than elapsed wall time).
Code navigation: [codebase guide](rust/CODEBASE_GUIDE.md).
Solver-specific documentation: [2F algorithm](rust/TWO_F_ALGORITHM.md) and [2F mix search](rust/TWO_F_FLAVOUR_MIX_SEARCH.md).

## Development and tests

Rust tests are in `rust/`; Python service tests are located under each service's `tests/` directory. The Rust crate can be checked with:

```sh
cd rust
cargo check --offline --all-targets
cargo test --offline --lib
cargo test --offline --bin nshift
cargo test --offline --test service_api
cargo test --offline --test integration_scenario
```

Run a Python service's tests from its directory after installing `requirements-dev.txt`:

```sh
python -m pytest -q
```

The executor and client defer heavy optional imports so their services and unit tests can run without the full ML or dataset packages when those features are not being exercised.

## Offline simulation battery

The simulation battery runs the Rust `nshift` binary over generated scenarios,
for both online strategies (`dp`, `bandit`, `ant_colony`, `singleton_best`,
`hazard`, `2f`, `2f_replan`, `random_slotflav`, `random_flav`) and offline
baselines (`offline_*`, including `offline_2f`). These simulation-only settings
do not change client emulation. See the
[simulation battery guide](tests/simulation/README.md) for configuration,
strategy semantics, and test instructions.

## Documentation

- [Project documentation](notes/PROJECT_DOCUMENTATION.md) — system overview, responsibilities, metrics, and HTTP surfaces.
- [Component interactions](notes/PROJECT_INTERACTIONS.md) — request lifecycle and manual-clock sequence diagrams.
- [Scheduler structure](rust/SCHEDULER_STRUCTURE.md) — Rust scheduler modules, batch flow, and strategy extension point.
- [Client guide](services/client/README.md) — request plans, emulation, QoS profiles, metrics, and tests.
- [Executor guide](services/executor/README.md) — model execution, API, calibration, and tests.
- [Provider guide](services/provider/README.md) — configuration and run instructions.
- [Provider interface](services/provider/INTERFACE.md) — clock notification and slot-close contract.
