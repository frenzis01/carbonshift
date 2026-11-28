# 2F Solver

2F separates the choice of **when** a request runs from the choice of **which
flavour** it uses. It is implemented by `TwoFAlgorithm` in
[`src/engine/solver_algorithms/two_f.rs`](./src/engine/solver_algorithms/two_f.rs)
and registered as `2f` for online scheduling and `offline_2f` for offline
whole-scenario runs.

Rust identifiers cannot start with a digit, so `2FAlgorithm` is not a legal
Rust type name. `TwoFAlgorithm` is the equivalent legal identifier.

## Shared algorithm stages

### 1. EDF placement

Sort the batch by `(deadline_slot, arrival_slot, request_id)`. For each request
in that order, inspect its legal assignment slots and choose the slot with the
lowest next-request cost factor:

`carbon_intensity[slot] × capacity_multiplier(next_global_position) × duration_scale`

Flavour duration is omitted because flavours are assigned only in Stage 3.
Capacity occupancy is updated after each placement, so crossing a global
capacity tier changes the price considered for later requests. Equal slot
costs choose the earlier slot. These placements stay fixed for the rest of the
solve.

### 2. Online flavour distributions

For `N` requests and `M` profile flavours, a distribution is a count vector
`(n₀, ..., nₘ₋₁)` of non-negative integers summing to `N`. Online 2F supports
any profile flavour count; a flavour may have count zero.

The original design described the built-in flavour case as `(nA, nB, nF)`.
The implementation generalizes that tuple to the profile's actual flavour
count so custom profiles with one, two, or more flavours remain valid.

Online 2F exhaustively enumerates every count vector and retains those that
satisfy the active global and current-window constraints. A hard cumulative
policy is active on every batch, including while the running average is below
the threshold, so it prevents overshoot rather than only triggering recovery.
The threshold is a ceiling, not a target: the current-window budget can be
tighter than the global budget, so the final global average need not equal it.

To avoid repeating small enumerations, the runtime caches complete
count-vector sets by `(batch size, flavour count)`, up to 2,000 distributions
total. Cached sets are rechecked against the current QoS limits and ranked
using current Stage-1 costs. If a set is larger than the cache capacity, it is
still exhaustively enumerated for that batch but is not cached. Cache eviction
removes whole sets, never truncating an enumeration and turning a cache hit
into an approximate search.

Online mode also checks the window centered on the current slot, using
`SolveInput.qos.error_window.baseline_err` plus the distribution's error sum
and request count. This is intentionally the requested batch-aggregate rule:
all `N` flavours in a distribution contribute to that current-window check,
independently of their fixed Stage-1 slots.

Online mode colors only after applying these aggregate constraints. Offline
uses only the cumulative global error limit; it does not apply the sliding
window policy.

### 3. Colouring and cost

Online coloring does not enumerate permutations. For a fixed distribution,
each placed request has a fixed unit carbon coefficient (forecast intensity,
capacity tier at that request's Stage-1 occupancy position, and duration
scale). Aggregate Online QoS is independent of which request gets which
flavour, so the rearrangement inequality gives the exact minimum: pair
ascending unit costs with descending flavour durations.

Offline coloring is a small greedy pass. It processes requests by descending
`unit_cost` and tries flavours from shortest to longest duration, accepting a
flavour only when the minimum-error flavour for every remaining request keeps
the cumulative global average under the threshold. This preserves a feasible
completion, avoids request permutations, and scales to large batches. The
greedy order is not guaranteed to find the globally cheapest coloring. When
the all-minimum-error coloring cannot meet the global limit, the existing
marked fallback is used without relaxing the threshold. Sliding-window
history is intentionally ignored by Offline 2F.

If Online has no admissible distribution, or Offline's all-minimum-error
coloring cannot satisfy the global constraint, 2F preserves the Stage-1 placements,
assigns the profile's minimum-error flavour to every request, and marks each
placement as an infeasibility fallback. Late requests remain marked late.
This best-effort recovery does not relax the QoS threshold.

## Online and offline execution

These are separate registered modes because their QoS checks differ:

| Mode | Registry name | Stage 2 | Stage 3 |
|---|---|---|---|
| Online | `2f` | Exhaustively enumerate distributions satisfying active global and current-window constraints | Exact rearrangement matching per distribution |
| Offline | `offline_2f` | Use only the active global cumulative error limit | Greedy per-request coloring with a minimum-error completion reserve |

For nshift, `additional_strategies` accepts `offline_2f` (or `2f`, which is
normalized to the offline mode). `online_strategies` uses `2f`.

## Dominance pruning

`SolverConfig::two_f_dominance_pruning` defaults to `false`. It applies only
to Online 2F and can be enabled for the live service with
`TWO_F_DOMINANCE_PRUNING=1`, or in the nshift runner configuration with
`runner.two_f_dominance_pruning: true`. The Python `run_battery.py` config
accepts the top-level `two_f_dominance_pruning` boolean and forwards it to
nshift. Dominance pruning applies only to Online 2F; Offline's greedy coloring
does not enumerate distributions to prune.

- **Online:** after Stage 2 has filtered inadmissible distributions, compare
  their exact minimum coloring costs. A strictly more
  expensive distribution is removed; equal-cost ties retain the
  lexicographically earliest count vector. This is safe because Stage 2 has
  already applied all aggregate feasibility constraints.

## Configuration and integration

The live service defaults to no dominance pruning. To opt in through Compose,
set `TWO_F_DOMINANCE_PRUNING=1` when starting the service.

For nshift, add `2f` to `runner.online_strategies` for online runs or
`offline_2f` to `runner.additional_strategies` for whole-scenario runs. The
online runner's batch-size sweep applies to `2f`.
`runner.two_f_dominance_pruning` affects only online `2f`.
