# 2F Solver

2F separates the choice of **when** a request runs from the choice of **which flavour** it uses.
It is implemented by `TwoFAlgorithm` in [`src/engine/solver_algorithms/two_f.rs`](./src/engine/solver_algorithms/two_f.rs) and registered as `2f` for online scheduling and `offline_2f` for offline whole-scenario runs.

Rust identifiers cannot start with a digit, so `2FAlgorithm` is not a legal Rust type name.
`TwoFAlgorithm` is the equivalent legal identifier.

## The three stages

| Stage | Question | Online `2f` | Offline `offline_2f` |
|---|---|---|---|
| 1 | When does each request run? | EDF placement | EDF placement |
| 2 | How many requests use each flavour (the **mix**)? | Cheapest mix that respects the quality rules, found by a boundary search | Not a separate step |
| 3 | Which request gets which flavour? | Cheapest requests get the longest flavours | Greedy per-request colouring |

### 1. EDF placement

Sort the batch by `(deadline_slot, arrival_slot, request_id)`.
For each request in that order, inspect its legal assignment slots and choose the slot with the lowest next-request cost factor:

`carbon_intensity[slot] × capacity_multiplier(next_global_position) × duration_scale`

This factor is the request's **price** (`unit_cost` in the code).
Flavour duration is omitted because flavours are chosen later.
Capacity occupancy is updated after each placement, so crossing a global capacity tier changes the price considered for later requests.
Equal slot costs choose the earlier slot.
These placements stay fixed for the rest of the solve.

### 2. Online: choosing the flavour mix

A **mix** is a count vector `(n₀, …, nₘ₋₁)`: how many of the `N` requests use each of the profile's `M` flavours.
Any number of flavours is supported, and a flavour may have count zero.

A mix is **admissible** when its total predicted error keeps both averages at or below the threshold:

* the **window** average, centred on the current slot, using `SolveInput.qos.error_window.baseline_err` plus the whole batch.
  This is deliberately a batch-aggregate rule, independent of the batch's Stage-1 slots.
* the **cumulative** average, when the profile has a hard cumulative limit (see "Hard cumulative limit" below).

Stage 2 returns the **cheapest admissible mix**.
The cost of a mix is exact for the Stage-1 prices, because Stage 3's hand-out is known in closed form (next section).
So for the fixed slots the choice is optimal, not a heuristic.

It does not enumerate mixes.
It exploits that, once the number of requests on all but the last two flavours is fixed, the best split of the last two is simply "as many on the faster one as the error budget admits".
That is found by halving the range.
The work grows linearly with the batch size for three flavours (about `N` tries of `log₂ N` steps), instead of quadratically.
A batch of 5,000 requests takes about 0.25 ms.

The full explanation, with a worked example and no maths prerequisites, is in [`TWO_F_FLAVOUR_MIX_SEARCH.md`](./TWO_F_FLAVOUR_MIX_SEARCH.md).

Two details worth knowing:

* Flavours that are never useful (another flavour has lower or equal error and shorter or equal duration) are dropped before the search.
* The threshold is a ceiling, not a target.
  The window rule can be tighter than the cumulative rule, so the final global average need not reach the threshold.

### 3. Handing the flavours out

For a fixed mix the best hand-out needs no search.
By the rearrangement inequality, pair ascending prices with descending durations: the cheapest requests get the longest (most accurate) flavours.
Aggregate QoS does not depend on which request gets which flavour, so this cannot affect feasibility.

Offline coloring is a small greedy pass instead.
It processes requests by descending price and tries flavours from shortest to longest duration, accepting a flavour only when the minimum-error flavour for every remaining request keeps the cumulative global average under the threshold.
This preserves a feasible completion, avoids permutations, and scales to large batches.
It is not guaranteed to find the globally cheapest colouring.
Sliding-window history is intentionally ignored by Offline 2F.

### Infeasibility fallback

If no mix is admissible (Online), or the all-minimum-error colouring already breaks the cumulative limit (Offline), 2F preserves the Stage-1 placements, assigns the profile's minimum-error flavour to every request, and marks each placement as an infeasibility fallback.
Late requests remain marked late.
This best-effort recovery does not relax the QoS threshold.

## Hard cumulative limit

The solver input carries two cumulative flags:

* `cumulative_error_hard_limit` is true whenever the profile enables a hard cumulative limit.
  2F reads this one.
* `cumulative_error_constraint_active` is the older gate, which the live scheduler switches on only once the running average already exceeds the threshold.
  DP, bandit, ACO, hazard and singleton-best keep reading it, so their behaviour is unchanged.

2F needs the always-on flag because it assigns a whole batch at once.
Waiting for the average to cross the threshold would let a single large batch overshoot it, and the next batch would then be forced into the all-minimum-error fallback.
Request-by-request solvers overshoot only negligibly, so they are left as they were.

## Limits of the approach

* Stage 2 and 3 are optimal only for the slots chosen in Stage 1.
  Stage 1 places requests one at a time and never revisits a choice, so the whole schedule is not globally optimal.
* Errors are predictions.
  The real error is known only after the executor reports back.
* With many flavours the Stage-2 work grows like `N^(M−2)`.
  Three flavours is the fast case.

## Online and offline in nshift

For nshift, `additional_strategies` accepts `offline_2f` (or `2f`, which is normalized to the offline mode).
`online_strategies` uses `2f`, and the online runner's batch-size sweep applies to it.
2F has no tunable settings.
