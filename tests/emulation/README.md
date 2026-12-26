# End-to-end emulation experiments

This directory owns the emulation experiment catalogue, both Python plan runners, and the shell launcher. The runners import client application helpers from `services/client/app`; Compose bind-mounts them into the existing client-based one-off image, which already includes those dependencies. Compose remains at the project root because it defines the services themselves.

Run commands from the `carbonshift/` repository root:

```sh
# Show the experiment matrix.
python tests/emulation/run_emulations.py --list

# Preview all experiments without starting Docker.
python tests/emulation/run_emulations.py --dry-run

# Run all experiments sequentially.
python tests/emulation/run_emulations.py

# Run only selected experiments, in the order supplied.
python tests/emulation/run_emulations.py 00 01 30

# Override the calibrated-profile error quantile for these experiments.
python tests/emulation/run_emulations.py 10 11 --threshold-position 0.75

# Disable the default estimate learning for these experiments.
python tests/emulation/run_emulations.py 10 11 --no-learn-estimates
```

## Experiment catalogue

The catalogue is organized by workload, in ascending ID order:

| ID range | Workload | Clients |
|---|---|---:|
| 00-05 | TEXT generation | 1 |
| 10-15 | NER | 1 |
| 20-25 | Question answering | 1 |
| 30-35 | TEXT, QA, NER | 3 |

Within each workload, the experiments cover 2F, 2F with replanning, CarbonShift-DP, Bandit, disabled estimate learning, and a 0.75 threshold position.

| ID | Solver / variant | Seed | Batch size |
|---:|---|---:|---:|
| 00, 10, 20, 30 | 2F | 27 (30-35: 42) | 8 |
| 01, 11, 21, 31 | 2F with replanning | 27 (30-35: 42) | 8 |
| 02, 12, 22, 32 | CarbonShift-DP | 27 (30-35: 42) | 4 |
| 03, 13, 23, 33 | Bandit | 27 (30-35: 42) | 8 |
| 04, 14, 24, 34 | 2F with replanning, learning disabled | 27 (30-35: 42) | 8 |
| 05, 15, 25, 35 | 2F with replanning, threshold position 0.75 | 27 (30-35: 42) | 8 |

## Flavour estimate learning

Catalogue runs through `run_emulations.py` enable learning by default, except experiments 04, 14, 24, and 34. Pass `--no-learn-estimates` to disable it for the other selected catalogue runs. The direct `run_emulation_test.sh` launcher keeps learning off unless passed `--learn-estimates` (or `CARBONSHIFT_LEARN_ESTIMATES=1`). When enabled, the live scheduler updates each profile's flavour duration and error estimates after every successful execution: `estimate = (prior × n0 + Σ measurements) / (n0 + k)`. `n0` is the calibration `sample_count` the client sends with the profile (100 when unknown) and `k` the number of measurements. The executor's `Accurate` shadow run also updates the `Accurate` duration. Later batches are solved and priced with the learned values, and new baselines use them too; the registered profile and its error threshold do not change. Learned values are lost when the service stops, so every run starts from the calibration. Offline simulations (`nshift`) are unaffected.

With the current calibration (`n0 = 400`) an estimate is halfway to the measured mean only after 400 executions of that flavour, so short runs adapt partially. Summaries record `estimate_learning`; the analysis notebook keeps the catalogue test ID unchanged and groups results using a separate `learn` column.

The source of truth is the `EXPERIMENTS` dictionary in `run_emulations.py`. Its workload fields are `tasks` and `solver_strategy`; shared parameters are in `COMMON_PARAMETERS`. The configured scheduler batch size is 4 and is recorded separately from measured solver input sizes, which can vary because of flushes and replanning. The launcher accepts `--batch-size N` to change this threshold. `threshold_position` defaults to 0.4 (40% of the interval from the task's minimum to maximum calibrated flavour error); set it in `COMMON_PARAMETERS` or on an individual experiment entry, or override all selected runs with `--threshold-position`. This threshold policy belongs to calibrated profiles and changes the selected flavour mix; the runner passes it into Compose so profiles register with the requested value. Other common settings are 72 slots, 20 requests per task/client/slot, seed 27, 60-minute slots, Hugging Face dataset examples, and a 3600-second completion timeout. The Compose stack starts three client services for every experiment. Three-task experiments submit 20 requests per client per slot (60 aggregate); single-task experiments submit only to the first client.

The catalogue passes `run_id=E<experiment-id>` into each saved summary so repeated invocations of the same experiment are grouped together. Estimate learning is enabled for catalogue runs by default, except experiments 04, 14, 24, and 34; pass `--no-learn-estimates` to disable it for the other tests. Each summary records the threshold quantile used, effective solver strategy and configured batch threshold, cumulative assigned-flavour execution time summed from callback `execution_time_sec` values, final fleet and per-profile registered error, final assignment counts per flavour across profiles, and the number of distinct requests whose final committed placement used fallback. The cumulative execution time excludes the separate Accurate baseline execution measurement. The fallback count is `null` in older runs that did not retain fallback provenance; `null` means unknown, not zero. Configured batch size is separate from measured solver input sizes: manual slot flushes can submit smaller inputs, and 2F replanning can include old assignments and create larger ones. For an ad-hoc run, provide a custom ID if you want its repeats analyzed as a group:

```sh
bash tests/emulation/runners/run_emulation_test.sh \
  --solver-strategy 2f --task ner --slots 6 --per-slot 10 \
  --seed 10 --timeout 3600 --source dataset --run-id exploratory-ner
```

Omitting `--run-id` is supported; the notebook counts that summary as unassigned and does not include it in experiment results.

`emulation_analysis.ipynb` includes a per-flavour specification table comparing registered estimated duration/error with measured mean execution duration/error from executor callbacks. It displays only averaged rows after at least two summaries exist for the same run ID, task, profile, and flavour; older summaries use their stored forecast estimates when profile definitions were not included.

Each experiment starts a fresh manual-clock stack using `runners/run_emulation_test.sh` and saves a uniquely labelled snapshot named with `E<experiment-id>` first (for example, `E10_...`). New snapshot IDs are six hexadecimal characters. After each run the launcher prints a concise report with the run ID, completed/total requests, solver, carbon saving percentage, and relative summary/snapshot paths. Both JSON files record `total_elapsed_seconds` (from the `Driving emulation...` marker through final request progress) and `total_run_elapsed_seconds` (from before Compose teardown/build/startup through request completion and final client-summary collection). The total-run field also includes runner setup such as profile registration and plan construction; when invoking a Python runner directly, it starts at runner entry because the process cannot measure container startup that occurred before it launched. Neither elapsed-time field is displayed in the analysis notebook. The saved summary includes solver settings, final error and assignment metrics, plus `scheduler.solver_timing` with cumulative successful solver time, average milliseconds per batch and per solver input request, and average/minimum/maximum measured solver input size. Replanned requests count each time they are included in a solve. In multi-client runs, scheduler timing and fallback counts are fleet-wide and repeated under each client; the summary stores one run-level value, so do not sum those copies. The visualizer's execution-time-by-flavour table shows the profile's estimated error and duration beside measured execution time; in all-profile mode it displays a range when profiles define different estimates for a flavour. The runner continues to the remaining experiments if one fails, then exits with a non-zero status and lists failed IDs. Model downloads are retained in the Docker `hf-cache` volume.

The analysis notebook's flavour-specification table compares each registered estimated duration/error with the executor-measured mean duration/error, using only repeated runs. New client summaries retain the flavour specifications with the scheduler profile; older summaries fall back to their stored forecast estimates.

The launcher uses Hugging Face offline mode by default to avoid repeated network lookups and rate limiting when the executor switches models. On a fresh cache, perform an initial run with `HF_HUB_OFFLINE=0`; after the required task/flavour model weights have downloaded, subsequent runs use offline mode. Compose allows up to nine loaded model pipelines for the three-task comparison; this reduces cache thrashing but can require several gigabytes of RAM.

CarbonShift's close-slot drain timeout defaults to 600 seconds in Compose, while the provider's notification HTTP timeout defaults to 660 seconds so it can await that barrier. Both are configurable with `SLOT_CLOSE_DRAIN_TIMEOUT_SECS` and `PROVIDER_NOTIFY_TIMEOUT_SECONDS`; keep the provider timeout longer than the CarbonShift drain timeout.

## Snapshot storage and visualizer

Snapshot/summary JSON pairs are stored under `tests/emulation/snapshots/YYYYMMDD/` on the host. The emulation launcher passes the host UID/GID to the one-off container, which assigns ownership of each output directory and JSON pair to the invoking user so they can edit or replace the files without `sudo`. The emulation runner and the visualizer mount this same directory at `/snapshots`, so snapshots remain available after the emulation containers stop. To browse them later, start the visualizer from the repository root:

```sh
docker compose up -d visualizer
```

Open `http://localhost:8500` and select snapshot mode. Snapshot loading uses the local snapshot files and does not require CarbonShift or the executor to be running. The original `carbonshift/snapshots/` directory is left in place; existing snapshot files were copied to the new location rather than removed.

For manual-clock protocol details and lower-level runner options, see `services/client/README.md` and `services/provider/INTERFACE.md`.
