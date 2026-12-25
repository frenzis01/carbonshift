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
```

The source of truth is the `EXPERIMENTS` dictionary in `run_emulations.py`. Its workload fields are `tasks` and `solver_strategy`; shared parameters are in `COMMON_PARAMETERS`. Current common settings are 72 slots, 20 requests per task/client/slot, seed 27, 60-minute slots, Hugging Face dataset examples, and a 3600-second completion timeout. The Compose stack starts three client services for every experiment. Three-task experiments submit 20 requests per client per slot (60 aggregate); single-task experiments submit only to the first client.

| ID | Tasks | Active client plans | Solver |
|---|---|---:|---|
| 00 | TEXT | 1 | 2F |
| 01 | TEXT | 1 | 2F with replanning |
| 10 | NER | 1 | 2F |
| 11 | NER | 1 | 2F with replanning |
| 20 | QA | 1 | 2F |
| 21 | QA | 1 | 2F with replanning |
| 30 | TEXT, QA, NER | 3 | 2F with replanning |
| 31 | TEXT, QA, NER | 3 | 2F |
| 32 | TEXT, QA, NER | 3 | CarbonShift-DP |
| 33 | TEXT, QA, NER | 3 | Bandit |

Each experiment starts a fresh manual-clock stack using `runners/run_emulation_test.sh` and saves a uniquely labelled snapshot named with `E<experiment-id>` first (for example, `E10_...`). New snapshot IDs are six hexadecimal characters. Each client's saved summary includes a live `scheduler.solver_timing` section with cumulative successful solver time, average milliseconds per batch and per solver input request, and average/minimum/maximum solver input size. Replanned requests are counted each time they are included in a solve. For multi-client runs, this is one fleet-wide scheduler measurement repeated in each client summary; do not sum the copies. The runner continues to the remaining experiments if one fails, then exits with a non-zero status and lists failed IDs. Model downloads are retained in the Docker `hf-cache` volume.

The launcher uses Hugging Face offline mode by default to avoid repeated network lookups and rate limiting when the executor switches models. On a fresh cache, perform an initial run with `HF_HUB_OFFLINE=0`; after the required task/flavour model weights have downloaded, subsequent runs use offline mode. Compose allows up to nine loaded model pipelines for the three-task comparison; this reduces cache thrashing but can require several gigabytes of RAM.

CarbonShift's close-slot drain timeout defaults to 600 seconds in Compose, while the provider's notification HTTP timeout defaults to 660 seconds so it can await that barrier. Both are configurable with `SLOT_CLOSE_DRAIN_TIMEOUT_SECS` and `PROVIDER_NOTIFY_TIMEOUT_SECONDS`; keep the provider timeout longer than the CarbonShift drain timeout.

## Snapshot storage and visualizer

Snapshot/summary JSON pairs are stored under `tests/emulation/snapshots/YYYYMMDD/` on the host. The emulation runner and the visualizer mount this same directory at `/snapshots`, so snapshots remain available after the emulation containers stop. To browse them later, start the visualizer from the repository root:

```sh
docker compose up -d visualizer
```

Open `http://localhost:8500` and select snapshot mode. Snapshot loading uses the local snapshot files and does not require CarbonShift or the executor to be running. The original `carbonshift/snapshots/` directory is left in place; existing snapshot files were copied to the new location rather than removed.

For manual-clock protocol details and lower-level runner options, see `services/client/README.md` and `services/provider/INTERFACE.md`.
