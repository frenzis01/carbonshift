/// Rolling-window DP solver for the CarbonShift batch scheduler.
///
/// Mirrors `rolling_window_dp.py::RollingWindowDPScheduler`.
///
/// # Algorithm overview
/// One DP layer is processed per request in the batch.  Each layer expands
/// every live `DpState` by trying every feasible `(flavour, slot)` pair.
/// States with the same key are merged by keeping the minimum-cost path
/// (optimal sub-structure).  After each layer the state space is pruned to
/// at most `pruning_k` states (beam or kbest strategy).
///
/// # Warm-start variant
/// Before the main DP begins, a sequential (request-by-request) solution is
/// built.  This solution is used as a safety net:
/// • its DP state survives pruning even when it would normally be discarded;
/// • it is returned on timeout or infeasibility instead of a generic greedy
///   fallback.
///
/// # Error representation
/// Window error is tracked in *basis points* (integer, ×100) to avoid
/// floating-point accumulation drift in the per-state totals.
///
/// # Carbon cost
/// `cost [gCO₂] = carbon_intensity [gCO₂/kWh] × duration_seconds × scale`
/// where `scale = 1/3600`.  The scale factor comes from `Config`.
use std::collections::HashMap;
use std::time::Instant;

use crate::config::{AssignmentPolicy, SolverConfig};
pub use crate::engine::solver::SolveRequest;
use crate::types::{CapacityTier, Flavour, RequestAssignment, get_capacity_multiplier};

// ─── DP state key ─────────────────────────────────────────────────────────────

/// Per-state key for the DP hash map.
///
/// All fields together uniquely identify the "progress" made so far:
/// - `error_sum_bp`     total error in window, multiplied by 100 (integer arith.)
/// - `error_count`      number of requests counted in that sum (×1000 for int)
/// - `inc_counts`       per-candidate-slot count delta introduced by this batch
///
/// `error_count` is stored as `(f64 * 1000) as i64` to avoid f64 in HashMap
/// keys (f64 doesn't implement `Eq + Hash`).
///
/// `inc_durations` was removed: the new per-request tier model charges each
/// request `carbon × mult(position) × duration` directly, so slot duration
/// totals no longer affect the marginal cost formula.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct DpStateKey {
    error_sum_bp: i64,
    error_count_milli: i64, // error_count × 1000, rounded
    inc_counts: Vec<i64>,
}

impl DpStateKey {
    /// Build a hashable description of the solver's accumulated error and
    /// per-slot load. Floating-point request counts are quantized because
    /// `HashMap` keys must support exact equality and hashing.
    fn new(error_sum_bp: i64, error_count: f64, inc_counts: Vec<i64>) -> Self {
        Self {
            error_sum_bp,
            error_count_milli: (error_count * 1000.0).round() as i64,
            inc_counts,
        }
    }

    /// Convert the stored milli-request count back to the weighted count used
    /// by the error-average calculation.
    fn error_count(&self) -> f64 {
        self.error_count_milli as f64 / 1000.0
    }
}

// ─── solver ───────────────────────────────────────────────────────────────────

/// Configurable input for a single batch solve call.
pub struct SolveBatchInput<'a> {
    /// Requests to schedule with per-request earliest and latest slots.
    pub requests: &'a [SolveRequest],
    /// Engine slot from which this solve is allowed to make assignments.
    pub current_slot: i32,
    /// Capacity multiplier fallback (used when capacity_tiers is empty).
    pub capacity_multiplier: f64,
    /// Capacity tiers for slot repricing.
    pub capacity_tiers: &'a [CapacityTier],
    /// Per-slot baseline request counts from already-fixed assignments.
    pub baseline_slot_counts: &'a HashMap<i32, i64>,
    /// Pre-computed error baseline for the window.
    pub error_window_baseline: ErrorWindowBaseline,
    /// Maximum allowed average window error (None = no constraint).
    pub max_error_threshold: Option<f64>,
    /// Number of historical slots included before `current_slot`.
    pub error_window_past: i32,
    /// Future error-window extent and maximum assignment offset from arrival.
    pub error_window_future: i32,
    /// Last absolute slot with forecast data available to this solve.
    pub forecast_max_slot: Option<i32>,
}

#[derive(Debug, Clone, Copy)]
struct DeadlineOrderedRequest<'a> {
    input_index: usize,
    request: &'a SolveRequest,
    effective_deadline_slot: i32,
}

/// Normalize each request's effective bound once and use that same ordering
/// for the warm-start path and every DP layer.
/// assignment_deadline_slot already provides a valid and capped deadline,
/// but we still normalize as a defensive approach.
fn order_requests_by_effective_deadline<'a>(
    requests: &'a [SolveRequest],
    current_slot: i32,
    future_slots: i32,
    forecast_cap: i32,
    window_size: i32,
) -> Option<Vec<DeadlineOrderedRequest<'a>>> {
    if future_slots < 0 || window_size <= 0 {
        return None;
    }

    let last_slot = window_size - 1;
    let mut ordered = Vec::with_capacity(requests.len());
    for (input_index, request) in requests.iter().enumerate() {
        let effective_deadline_slot = if current_slot > request.deadline_slot {
            current_slot
        } else {
            let arrival_horizon = i64::from(request.arrival_slot) + i64::from(future_slots);
            let deadline = i64::from(request.assignment_deadline_slot)
                .min(i64::from(request.deadline_slot))
                .min(arrival_horizon)
                .min(i64::from(forecast_cap))
                .min(i64::from(last_slot));
            i32::try_from(deadline).ok()?
        };

        if request.arrival_slot.max(current_slot) > effective_deadline_slot {
            return None;
        }

        ordered.push(DeadlineOrderedRequest {
            input_index,
            request,
            effective_deadline_slot,
        });
    }

    ordered.sort_by_key(|item| {
        (
            item.effective_deadline_slot,
            item.request.arrival_slot,
            item.request.request_id,
            item.input_index,
        )
    });
    Some(ordered)
}

/// Return the compact slot range covering all candidates in one ordered batch.
///
/// DP states only need occupancy for slots a request in this batch can use;
/// allocating a vector for the entire service horizon multiplies that cost by
/// every retained state.
fn candidate_slot_range(
    ordered_requests: &[DeadlineOrderedRequest<'_>],
    current_slot: i32,
) -> Option<(i32, usize)> {
    let first_slot = ordered_requests
        .iter()
        .map(|item| item.request.arrival_slot.max(current_slot))
        .min()?;
    let last_slot = ordered_requests
        .iter()
        .map(|item| item.effective_deadline_slot)
        .max()?;
    let slot_count = usize::try_from(i64::from(last_slot) - i64::from(first_slot) + 1).ok()?;
    Some((first_slot, slot_count))
}

#[derive(Debug, Clone, Default)]
pub struct ErrorWindowBaseline {
    /// Sum of errors already present in the profile's active window.
    pub error_sum: f64,
    /// Number of real or weighted requests represented by `error_sum`.
    pub request_count: f64,
}

/// Stateless rolling-window optimizer. A worker constructs one solver for a
/// batch, supplies the current forecast, and receives proposed assignments;
/// the scheduler separately validates and commits those proposals.
pub struct DpSolver {
    /// Candidate strategies supplied by the request batch's QoS profile.
    pub flavours: Vec<Flavour>,
    /// Carbon-intensity estimate indexed by local planning slot.
    pub carbon_forecast: Vec<f64>,
    /// Number of local slots in the finite planning horizon.
    pub window_size: i32,
    /// "beam" | "kbest" | "none"
    pub pruning: String,
    /// Maximum retained DP states when pruning is enabled.
    pub pruning_k: usize,
    /// Search time limit in seconds before the warm-start result is returned.
    pub timeout: f64,
    /// Converts flavour duration into the units used by the carbon estimate.
    pub carbon_cost_scale: f64,
}

impl DpSolver {
    /// Copy the assignment policy and solver-specific search settings needed
    /// by this solve. The forecast is initialized to zero and normally
    /// replaced with [`with_carbon_forecast`](Self::with_carbon_forecast)
    /// before solving.
    pub fn new(solver: &SolverConfig, assignment: &AssignmentPolicy<'_>) -> Self {
        Self {
            flavours: assignment.flavours.to_vec(),
            carbon_forecast: vec![0.0; assignment.total_slots as usize],
            window_size: assignment.total_slots,
            pruning: solver.dp_pruning_method.clone(),
            pruning_k: solver.dp_pruning_k,
            timeout: solver.dp_timeout,
            carbon_cost_scale: assignment.carbon_cost_duration_scale,
        }
    }

    pub fn with_carbon_forecast(mut self, forecast: Vec<f64>) -> Self {
        // Fail at construction time rather than silently indexing unrelated
        // slots or treating a short forecast as valid throughout the horizon.
        assert_eq!(
            forecast.len(),
            self.window_size as usize,
            "carbon_forecast length must equal window_size"
        );
        self.carbon_forecast = forecast;
        self
    }

    // ── public API ────────────────────────────────────────────────────────

    /// Find a minimum-carbon feasible placement for a batch of requests.
    ///
    /// Returns an empty `Vec` only when *both* the full DP and the warm-start
    /// sequential solution are provably infeasible. The live scheduler calls
    /// this through `solve_dp`; after it returns, the scheduler still performs
    /// an atomic capacity check before committing the assignments.
    pub fn solve_batch(&self, input: SolveBatchInput<'_>) -> Vec<RequestAssignment> {
        // Empty work and an exhausted finite horizon have no legal DP layers.
        if input.requests.is_empty() {
            return vec![];
        }
        if input.current_slot >= self.window_size {
            return vec![];
        }

        let t = self.window_size as usize;

        // Resolve capacity tiers: fall back to flat multiplier if empty.
        let tiers: Vec<CapacityTier> = if input.capacity_tiers.is_empty() {
            vec![CapacityTier {
                max_requests: None,
                multiplier: input.capacity_multiplier,
            }]
        } else {
            input.capacity_tiers.to_vec()
        };

        let window_start = (input.current_slot - input.error_window_past).max(0);
        let window_end = (input.current_slot + input.error_window_future).min(self.window_size - 1);
        let forecast_cap = input
            .forecast_max_slot
            .unwrap_or(self.window_size - 1)
            .min(self.window_size - 1)
            .max(input.current_slot);

        // `assignment_deadline_slot` is already capped in the common solver
        // path. Reapply the arrival, forecast, and horizon caps defensively
        // for direct callers, then sort once so warm keys match DP prefixes.
        let Some(ordered_requests) = order_requests_by_effective_deadline(
            input.requests,
            input.current_slot,
            input.error_window_future,
            forecast_cap,
            self.window_size,
        ) else {
            return vec![];
        };
        let Some((state_slot_start, state_slot_count)) =
            candidate_slot_range(&ordered_requests, input.current_slot)
        else {
            return vec![];
        };

        // Copy fixed assignments into an indexed array; state transitions can
        // then price each candidate slot without repeatedly looking up a map.
        let mut base_counts = vec![0i64; t];
        for (&slot, &cnt) in input.baseline_slot_counts {
            if slot >= 0 && (slot as usize) < t {
                base_counts[slot as usize] = cnt;
            }
        }

        // Store errors in basis points inside DP keys to keep accumulation
        // deterministic; retain fractional request counts for decayed history.
        let initial_error_sum_bp = (input.error_window_baseline.error_sum * 100.0).round() as i64;
        let initial_error_count = input.error_window_baseline.request_count;

        // ── warm start: sequential (request-by-request) solution ─────────
        // This is equivalent to calling solve_batch once per request and
        // updating baseline_slot_counts each time.  It is fast and gives a
        // good upper bound on cost.
        let (warm_assignments, warm_keys) = self.compute_sequential_solution(
            &input,
            &ordered_requests,
            state_slot_start,
            state_slot_count,
            &base_counts,
            &tiers,
            initial_error_sum_bp,
            initial_error_count,
            window_start,
            window_end,
        );

        // The warm start enforces the running error threshold greedily, but
        // cannot choose a temporarily over-budget flavour expecting later
        // requests to compensate. The joint DP keeps those alternatives and
        // checks feasibility on complete paths.
        let warm_is_feasible = input.max_error_threshold.is_none_or(|threshold| {
            warm_keys.last().is_none_or(|k| {
                let ec = k.error_count();
                ec == 0.0 || (k.error_sum_bp as f64 / 100.0) / ec <= threshold
            })
        });

        // Each map entry is one distinct feasibility/load state paired with
        // its cheapest path so far. The initial state contains no new work.
        let init_key = DpStateKey::new(
            initial_error_sum_bp,
            initial_error_count,
            vec![0i64; state_slot_count],
        );
        let mut dp_prev: HashMap<DpStateKey, (f64, Vec<RequestAssignment>)> = HashMap::new();
        dp_prev.insert(init_key, (0.0, vec![]));

        let start = Instant::now();

        // Process the same effective-deadline order as the warm start so each
        // warm key describes the matching DP-layer prefix.
        for (layer_index, ordered_request) in ordered_requests.iter().enumerate() {
            let request = ordered_request.request;
            let deadline = ordered_request.effective_deadline_slot;
            let earliest_slot = request.arrival_slot.max(input.current_slot);
            let mut dp_curr: HashMap<DpStateKey, (f64, Vec<RequestAssignment>)> = HashMap::new();

            for (state_key, (prev_cost, prev_assignments)) in &dp_prev {
                let inc_counts = state_key.inc_counts.clone();

                for flavour in &self.flavours {
                    let f_error_bp = (flavour.error * 100.0).round() as i64;
                    let f_duration = flavour.duration;

                    for slot in earliest_slot..=deadline {
                        let s = slot as usize;
                        let state_slot = (slot - state_slot_start) as usize;

                        let delta_cost = self.incremental_carbon_cost(
                            slot,
                            f_duration,
                            base_counts[s],
                            inc_counts[state_slot],
                            &tiers,
                        );

                        // Only assignments inside the active window affect
                        // this QoS check; older/newer placements still count
                        // toward carbon and capacity, but not this window.
                        let mut new_error_sum_bp = state_key.error_sum_bp;
                        let mut new_error_count = state_key.error_count();

                        if slot >= window_start && slot <= window_end {
                            new_error_sum_bp += f_error_bp;
                            new_error_count += 1.0;
                        }

                        let mut new_inc_counts = inc_counts.clone();
                        new_inc_counts[state_slot] += 1;

                        let new_cost = prev_cost + delta_cost;
                        let new_key =
                            DpStateKey::new(new_error_sum_bp, new_error_count, new_inc_counts);

                        let assignment = RequestAssignment {
                            request_id: request.request_id,
                            flavour_name: flavour.name.clone(),
                            slot,
                            carbon_cost: delta_cost,
                            error: flavour.error,
                        };

                        // Different paths can end with identical error and
                        // occupancy state. Keep only the cheaper path because
                        // every possible future choice is then shared.
                        let entry = dp_curr.entry(new_key).or_insert((f64::INFINITY, vec![]));
                        if new_cost < entry.0 {
                            let mut new_assignments = prev_assignments.clone();
                            new_assignments.push(assignment);
                            *entry = (new_cost, new_assignments);
                        }
                    }
                }
            }

            if dp_curr.is_empty() {
                // DP dead-end (unreachable in practice: flavours and the
                // slot range are always non-empty, so `dp_curr` can never
                // actually end up empty here — kept as a defensive guard).
                // Same rule as everywhere else: only return the warm-start
                // answer if it satisfies the error threshold.
                return if warm_is_feasible {
                    warm_assignments
                } else {
                    vec![]
                };
            }

            // Pruning bounds the number of states for large batches. Preserve
            // the warm-start path separately so a feasible incumbent is not
            // lost merely because it falls outside the top-K candidates.
            if matches!(self.pruning.as_str(), "beam" | "kbest") && dp_curr.len() > self.pruning_k {
                let mut items: Vec<(DpStateKey, (f64, Vec<RequestAssignment>))> =
                    dp_curr.into_iter().collect();

                if self.pruning == "beam" {
                    items.sort_unstable_by(|a, b| a.1.0.partial_cmp(&b.1.0).unwrap());
                } else {
                    // kbest: sort by (cost, avg_error)
                    items.sort_unstable_by(|a, b| {
                        let a_avg = if a.0.error_count() > 0.0 {
                            a.0.error_sum_bp as f64 / a.0.error_count()
                        } else {
                            0.0
                        };
                        let b_avg = if b.0.error_count() > 0.0 {
                            b.0.error_sum_bp as f64 / b.0.error_count()
                        } else {
                            0.0
                        };
                        a.1.0
                            .partial_cmp(&b.1.0)
                            .unwrap()
                            .then(a_avg.partial_cmp(&b_avg).unwrap())
                    });
                }

                // Locate the warm-start state for this layer.
                let warm_key = &warm_keys[layer_index + 1];
                let warm_idx = items.iter().position(|(k, _)| k == warm_key);

                // If the warm state is outside the top-K, reserve one slot for it.
                let take_n = if warm_idx.is_some_and(|i| i >= self.pruning_k) {
                    self.pruning_k.saturating_sub(1)
                } else {
                    self.pruning_k
                };

                let mut trimmed: HashMap<_, _> = items.drain(..take_n.min(items.len())).collect();

                // Inject the warm state if it was pruned away.
                if let Some(wi) = warm_idx
                    && wi >= self.pruning_k
                    && wi < take_n + items.len()
                {
                    let actual_idx = wi - take_n;
                    let (k, v) = items.remove(actual_idx);
                    trimmed.insert(k, v);
                }

                dp_curr = trimmed;
            }

            // Return a known feasible incumbent on timeout. If that incumbent
            // violates the threshold, report infeasibility instead of
            // pretending the QoS constraint was satisfied.
            if start.elapsed().as_secs_f64() > self.timeout {
                return if warm_is_feasible {
                    warm_assignments
                } else {
                    vec![]
                };
            }

            dp_prev = dp_curr;
        }

        // Enforce the average-error budget on complete paths only; checking
        // partial paths can incorrectly reject a currently high average that
        // later low-error requests would bring back under the limit.
        if let Some(threshold) = input.max_error_threshold {
            dp_prev.retain(|k, _| {
                let ec = k.error_count();
                ec == 0.0 || (k.error_sum_bp as f64 / 100.0) / ec <= threshold
            });
            if dp_prev.is_empty() {
                // Every explored combination violates the error threshold:
                // this batch is genuinely infeasible. Falling back to
                // `warm_assignments` here would silently relax the
                // constraint (it ignores error entirely); the caller must
                // see this as infeasible so it can route to greedy fallback
                // instead.
                return vec![];
            }
        }

        // Return the minimum-cost feasible assignment. `dp_prev` is
        // guaranteed non-empty here (either no threshold was given, or the
        // retain+empty-check above already returned): the `.unwrap_or(...)`
        // is unreachable defensive code, kept consistent with the same rule
        // as everywhere else in this function.
        dp_prev
            .into_values()
            .min_by(|a, b| a.0.partial_cmp(&b.0).unwrap())
            .map(|(_, assignments)| assignments)
            .unwrap_or_else(|| {
                if warm_is_feasible {
                    warm_assignments
                } else {
                    vec![]
                }
            })
    }

    // ── warm-start helper ─────────────────────────────────────────────────

    /// Build a sequential (request-by-request) solution.
    ///
    /// For each request we greedily pick the cheapest (flavour, slot) pair
    /// given the *current* incremental counts.  This is exactly optimal when
    /// a batch contains a single request, and it mirrors the behaviour the
    /// user observed to be cheaper than the full-batch DP (which likely
    /// hit timeout / pruning).
    ///
    /// Returns:
    /// • `assignments` – the full sequential assignment vector.
    /// • `keys`        – the `DpStateKey` *before* the first request and
    ///                   after each processed request (`len = N+1`).
    /// Sequential (request-by-request) warm-start solution.
    ///
    /// Unlike a pure cost-greedy scan, this mirrors `SingletonBestAlgorithm`'s
    /// feasibility rule: for each request, only cost-compare (flavour, slot)
    /// candidates that keep the running window-average error within
    /// `max_error_threshold` (checked a priori, before committing), and only
    /// if *no* candidate is feasible does it fall back to the most-accurate
    /// (min-error) flavour at its cheapest slot — the same "guaranteed to
    /// schedule" last resort `greedy_fallback`/`SingletonBestAlgorithm` use.
    /// This makes the resulting `warm_assignments` a real, constraint-respecting
    /// solution whenever one is reachable via request-by-request placement, so
    /// callers that return it directly (DP dead-end, DP timeout) are safe by
    /// construction rather than relying on the caller's own after-the-fact check.
    /// The only way the very last state can still violate the threshold is if a
    /// request truly cannot be placed feasibly at all even with the most
    /// accurate flavour — genuine infeasibility for this heuristic, which is
    /// exactly what `solve_batch`'s `warm_is_feasible` check (and its
    /// `greedy_fallback` fallback) exists to catch.
    fn compute_sequential_solution(
        &self,
        input: &SolveBatchInput<'_>,
        ordered_requests: &[DeadlineOrderedRequest<'_>],
        state_slot_start: i32,
        state_slot_count: usize,
        base_counts: &[i64],
        tiers: &[CapacityTier],
        initial_error_sum_bp: i64,
        initial_error_count: f64,
        window_start: i32,
        window_end: i32,
    ) -> (Vec<RequestAssignment>, Vec<DpStateKey>) {
        let mut key = DpStateKey::new(
            initial_error_sum_bp,
            initial_error_count,
            vec![0i64; state_slot_count],
        );
        let mut keys = vec![key.clone()];
        let mut assignments = Vec::new();

        for ordered_request in ordered_requests {
            let request = ordered_request.request;
            let deadline = ordered_request.effective_deadline_slot;
            let earliest_slot = request.arrival_slot.max(input.current_slot);
            let mut best: Option<(f64, &Flavour, i32)> = None;

            // Most-accurate (min-error) flavour, and its cheapest slot — the
            // last-resort candidate if nothing keeps the window error within
            // threshold (mirrors `SingletonBestAlgorithm`'s fallback).
            let candidate_flavours = &self.flavours;
            let min_error_flavour = candidate_flavours
                .iter()
                .min_by(|a, b| {
                    a.error
                        .total_cmp(&b.error)
                        .then_with(|| b.duration.total_cmp(&a.duration))
                        .then_with(|| a.name.cmp(&b.name))
                })
                .expect("at least one flavour");
            let mut fallback: Option<(f64, i32)> = None;

            for flavour in candidate_flavours {
                for slot in earliest_slot..=deadline {
                    let s = slot as usize;
                    let state_slot = (slot - state_slot_start) as usize;
                    let cost = self.incremental_carbon_cost(
                        slot,
                        flavour.duration,
                        base_counts[s],
                        key.inc_counts[state_slot],
                        tiers,
                    );

                    if std::ptr::eq(flavour, min_error_flavour)
                        && fallback.is_none_or(|(c, _)| cost < c)
                    {
                        fallback = Some((cost, slot));
                    }

                    // Feasibility check (a priori): would committing this
                    // candidate keep the window-average error within
                    // threshold? Same accounting as the state update below
                    // and as `solve_batch`'s end-of-loop filter, just applied
                    // per-candidate instead of only at the very end.
                    if let Some(threshold) = input.max_error_threshold
                        && slot >= window_start
                        && slot <= window_end
                    {
                        let f_error_bp = (flavour.error * 100.0).round() as i64;
                        let proj_sum = key.error_sum_bp + f_error_bp;
                        let proj_cnt = key.error_count() + 1.0;
                        if proj_cnt > 0.0 && (proj_sum as f64 / 100.0) / proj_cnt > threshold {
                            continue; // infeasible candidate: skip it
                        }
                    }

                    if best.is_none_or(|(c, _, _)| cost < c) {
                        best = Some((cost, flavour, slot));
                    }
                }
            }

            // No candidate kept the window error within threshold: fall back
            // to the most-accurate flavour at its cheapest slot. This may
            // still violate the threshold if even that can't recover it
            // (genuine infeasibility for a request-by-request heuristic) —
            // `solve_batch`'s final `warm_is_feasible` check catches that.
            let (cost, flavour, slot) = match best {
                Some(b) => b,
                None => {
                    let Some((cost, slot)) = fallback else {
                        return (vec![], keys);
                    };
                    (cost, min_error_flavour, slot)
                }
            };

            {
                let state_slot = (slot - state_slot_start) as usize;
                let f_error_bp = (flavour.error * 100.0).round() as i64;

                let mut new_error_sum_bp = key.error_sum_bp;
                let mut new_error_count = key.error_count();

                if slot >= window_start && slot <= window_end {
                    new_error_sum_bp += f_error_bp;
                    new_error_count += 1.0;
                }

                let mut new_inc = key.inc_counts.clone();
                new_inc[state_slot] += 1;

                key = DpStateKey::new(new_error_sum_bp, new_error_count, new_inc);
                keys.push(key.clone());

                assignments.push(RequestAssignment {
                    request_id: request.request_id,
                    flavour_name: flavour.name.clone(),
                    slot,
                    carbon_cost: cost,
                    error: flavour.error,
                });
            }
        }

        (assignments, keys)
    }

    /// Last-resort placement when the DP cannot cover every request.
    ///
    /// For each remaining request, use the profile's minimum-error flavour
    /// and choose its cheapest legal slot. This prioritizes coverage over a
    /// global optimum; it is not proof that the batch error constraint was
    /// feasible.
    pub fn greedy_fallback(
        &self,
        requests: &[SolveRequest],
        current_slot: i32,
        capacity_tiers: &[CapacityTier],
        base_counts: &[i64],
    ) -> Vec<RequestAssignment> {
        let mut inc_counts = base_counts.to_vec();
        let mut assignments = Vec::new();

        for request in requests {
            // Keep the request's arrival as a lower bound and respect the
            // precomputed profile/forecast assignment deadline.
            let earliest_slot = request.arrival_slot.max(current_slot);
            let deadline = if current_slot > request.deadline_slot {
                current_slot
            } else {
                request.assignment_deadline_slot.min(self.window_size - 1)
            };
            // The caller provides one flavour set for the whole QoS-profile batch.
            let fallback_flavour = self
                .flavours
                .iter()
                .min_by(|left, right| {
                    left.error
                        .total_cmp(&right.error)
                        .then_with(|| right.duration.total_cmp(&left.duration))
                        .then_with(|| left.name.cmp(&right.name))
                })
                .expect("at least one flavour");
            let mut best: Option<(f64, i32)> = None;

            for slot in earliest_slot..=deadline {
                let s = slot as usize;
                let cost = self.incremental_carbon_cost(
                    slot,
                    fallback_flavour.duration,
                    0,
                    inc_counts[s],
                    capacity_tiers,
                );
                if best.is_none_or(|(c, _)| cost < c) {
                    best = Some((cost, slot));
                }
            }

            if let Some((cost, best_slot)) = best {
                let s = best_slot as usize;
                // Later requests in this same fallback batch see the
                // occupancy created by this placement.
                inc_counts[s] += 1;
                assignments.push(RequestAssignment {
                    request_id: request.request_id,
                    flavour_name: fallback_flavour.name.clone(),
                    slot: best_slot,
                    carbon_cost: cost,
                    error: fallback_flavour.error,
                });
            }
        }
        assignments
    }

    // ── internal helpers ──────────────────────────────────────────────────

    /// Marginal carbon cost of placing one request in `slot`.
    ///
    /// Under the per-request tier model, each request is charged based solely
    /// on its position (1-indexed count) within the slot.  The request at
    /// position K pays `carbon[slot] × mult(K) × duration × scale`, where
    /// `mult(K)` is the multiplier of the capacity tier that K falls into.
    ///
    /// This is a pure additive model: placing a new request never retroactively
    /// reprices earlier requests in the same slot.
    fn incremental_carbon_cost(
        &self,
        slot: i32,
        add_duration: f64,
        base_count: i64,
        increment_count: i64,
        tiers: &[CapacityTier],
    ) -> f64 {
        let s = slot as usize;
        let position = base_count + increment_count + 1; // 1-indexed position of this request
        let mult = get_capacity_multiplier(tiers, position);
        let carbon = self.carbon_forecast[s];
        carbon * mult * add_duration * self.carbon_cost_scale
    }
}

// ─── tests ────────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Config;

    fn make_solver(forecast: Vec<f64>) -> DpSolver {
        let cfg = Config::default();
        let assignment = cfg.assignment_policy();
        DpSolver::new(&cfg.solver, &assignment).with_carbon_forecast(forecast)
    }

    fn flat_forecast(n: usize, value: f64) -> Vec<f64> {
        vec![value; n]
    }

    fn no_tiers() -> Vec<CapacityTier> {
        vec![CapacityTier {
            max_requests: None,
            multiplier: 1.0,
        }]
    }

    fn make_input_with_maps<'a>(
        requests: &'a [SolveRequest],
        current_slot: i32,
        tiers: &'a [CapacityTier],
        counts: &'a HashMap<i32, i64>,
    ) -> SolveBatchInput<'a> {
        SolveBatchInput {
            requests,
            current_slot,
            capacity_multiplier: 1.0,
            capacity_tiers: tiers,
            baseline_slot_counts: counts,
            error_window_baseline: ErrorWindowBaseline::default(),
            max_error_threshold: Some(4.0),
            error_window_past: 2,
            error_window_future: 2,
            forecast_max_slot: None,
        }
    }

    fn make_input<'a>(
        requests: &'a [SolveRequest],
        current_slot: i32,
        tiers: &'a [CapacityTier],
        counts: &'a HashMap<i32, i64>,
    ) -> SolveBatchInput<'a> {
        make_input_with_maps(requests, current_slot, tiers, counts)
    }

    #[test]
    fn requests_are_ordered_by_normalized_assignment_deadline() {
        let requests = [
            SolveRequest {
                request_id: 4,
                arrival_slot: 0,
                deadline_slot: 7,
                assignment_deadline_slot: 7,
            },
            SolveRequest {
                request_id: 1,
                arrival_slot: 0,
                deadline_slot: 7,
                assignment_deadline_slot: 1,
            },
            SolveRequest {
                request_id: 3,
                arrival_slot: 1,
                deadline_slot: 7,
                assignment_deadline_slot: 7,
            },
            SolveRequest {
                request_id: 2,
                arrival_slot: 0,
                deadline_slot: 7,
                assignment_deadline_slot: 7,
            },
        ];

        let ordered = order_requests_by_effective_deadline(&requests, 0, 2, 7, 8).unwrap();
        let order: Vec<_> = ordered
            .iter()
            .map(|request| (request.request.request_id, request.effective_deadline_slot))
            .collect();

        assert_eq!(order, vec![(1, 1), (2, 2), (4, 2), (3, 3)]);
    }

    #[test]
    fn state_slot_range_covers_candidates_not_the_service_horizon() {
        let requests = [
            SolveRequest {
                request_id: 1,
                arrival_slot: 7000,
                deadline_slot: 8000,
                assignment_deadline_slot: 7005,
            },
            SolveRequest {
                request_id: 2,
                arrival_slot: 7004,
                deadline_slot: 8000,
                assignment_deadline_slot: 7014,
            },
        ];
        let ordered =
            order_requests_by_effective_deadline(&requests, 7000, 14, 8639, 8640).unwrap();

        assert_eq!(candidate_slot_range(&ordered, 7000), Some((7000, 15)));
    }

    #[test]
    fn four_request_dp_batch_handles_full_horizon_with_compact_state() {
        let horizon = 8640;
        let solver = DpSolver {
            flavours: vec![
                Flavour {
                    name: "Accurate".to_string(),
                    error: 0.0,
                    duration: 30.0,
                },
                Flavour {
                    name: "Balanced".to_string(),
                    error: 50.0,
                    duration: 20.0,
                },
                Flavour {
                    name: "Fast".to_string(),
                    error: 100.0,
                    duration: 10.0,
                },
            ],
            carbon_forecast: vec![100.0; horizon],
            window_size: horizon as i32,
            pruning: "none".to_string(),
            pruning_k: 3500,
            timeout: 30.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests: Vec<_> = (0..4)
            .map(|request_id| SolveRequest {
                request_id,
                arrival_slot: 100,
                deadline_slot: 114,
                assignment_deadline_slot: 114,
            })
            .collect();
        let tiers = no_tiers();
        let baseline_slot_counts = HashMap::new();
        let assignments = solver.solve_batch(SolveBatchInput {
            requests: &requests,
            current_slot: 100,
            capacity_multiplier: 1.0,
            capacity_tiers: &tiers,
            baseline_slot_counts: &baseline_slot_counts,
            error_window_baseline: ErrorWindowBaseline::default(),
            max_error_threshold: Some(100.0),
            error_window_past: 0,
            error_window_future: 14,
            forecast_max_slot: Some(horizon as i32 - 1),
        });

        assert_eq!(assignments.len(), requests.len());
    }

    #[test]
    fn single_request_assigned_cheapest_slot() {
        // Carbon forecast has a valley at slot 2; solver should place there.
        let forecast = vec![100.0, 80.0, 20.0, 80.0, 100.0];
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "A".to_string(),
                error: 0.0,
                duration: 60.0,
            }],
            window_size: 5,
            carbon_forecast: forecast,
            pruning: "none".to_string(),
            pruning_k: 100,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests = vec![SolveRequest {
            request_id: 1,
            arrival_slot: 0,
            deadline_slot: 4,
            assignment_deadline_slot: 4,
        }];
        let tiers = no_tiers();
        let counts = HashMap::new();
        let result = solver.solve_batch(make_input(&requests, 0, &tiers, &counts));
        assert_eq!(result.len(), 1);
        assert_eq!(result[0].slot, 2);
    }

    #[test]
    fn request_is_never_assigned_before_its_arrival_slot() {
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "A".to_string(),
                error: 0.0,
                duration: 60.0,
            }],
            window_size: 5,
            carbon_forecast: vec![1.0, 100.0, 10.0, 20.0, 30.0],
            pruning: "none".to_string(),
            pruning_k: 100,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests = vec![SolveRequest {
            request_id: 1,
            arrival_slot: 2,
            deadline_slot: 4,
            assignment_deadline_slot: 4,
        }];
        let tiers = no_tiers();
        let counts = HashMap::new();

        let result = solver.solve_batch(make_input(&requests, 0, &tiers, &counts));

        assert_eq!(result.len(), 1);
        assert_eq!(result[0].slot, 2);
    }

    #[test]
    fn request_that_arrived_before_current_slot_is_not_scheduled_in_the_past() {
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "A".to_string(),
                error: 0.0,
                duration: 60.0,
            }],
            window_size: 5,
            carbon_forecast: vec![1.0, 100.0, 10.0, 20.0, 30.0],
            pruning: "none".to_string(),
            pruning_k: 100,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests = vec![SolveRequest {
            request_id: 1,
            arrival_slot: 0,
            deadline_slot: 4,
            assignment_deadline_slot: 4,
        }];
        let tiers = no_tiers();
        let counts = HashMap::new();

        let mut input = make_input(&requests, 3, &tiers, &counts);
        input.error_window_future = 4;
        let result = solver.solve_batch(input);

        assert_eq!(result.len(), 1);
        assert!(result[0].slot >= 3);
    }

    #[test]
    fn greedy_fallback_never_assigns_before_arrival_slot() {
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "Accurate".to_string(),
                error: 0.0,
                duration: 60.0,
            }],
            window_size: 5,
            carbon_forecast: vec![1.0, 100.0, 10.0, 20.0, 30.0],
            pruning: "none".to_string(),
            pruning_k: 100,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests = vec![SolveRequest {
            request_id: 1,
            arrival_slot: 2,
            deadline_slot: 4,
            assignment_deadline_slot: 4,
        }];
        let tiers = no_tiers();
        let base = vec![0; 5];

        let result = solver.greedy_fallback(&requests, 0, &tiers, &base);

        assert_eq!(result.len(), 1);
        assert_eq!(result[0].slot, 2);
    }

    #[test]
    fn per_request_tier_model_no_repricing() {
        // Tier threshold at 1 request: the 2nd request uses multiplier 2.0
        // but the 1st request keeps multiplier 1.0 (no repricing).
        let tiers = vec![
            CapacityTier {
                max_requests: Some(1),
                multiplier: 1.0,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 2.0,
            },
        ];
        let forecast = vec![40.0; 5]; // flat carbon
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "A".to_string(),
                error: 0.0,
                duration: 60.0,
            }],
            window_size: 5,
            carbon_forecast: forecast,
            pruning: "none".to_string(),
            pruning_k: 1000,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        // First request is at position 1 → tier 1 (mult=1.0): cost = 40 * 1.0 * 60/3600
        let cost_first = solver.incremental_carbon_cost(0, 60.0, 0, 0, &tiers);
        assert!(
            (cost_first - 40.0 * 1.0 * 60.0 / 3600.0).abs() < 1e-9,
            "cost_first={cost_first}"
        );

        // Second request is at position 2 → tier 2 (mult=2.0): cost = 40 * 2.0 * 60/3600
        // Previous request is NOT repriced — this is the per-request model.
        let cost_second = solver.incremental_carbon_cost(0, 60.0, 0, 1, &tiers);
        let expected_second = 40.0 * 2.0 * 60.0 / 3600.0;
        assert!(
            (cost_second - expected_second).abs() < 1e-9,
            "cost_second={cost_second}, expected={expected_second}"
        );

        // Total cost for 2 requests = cost_first + cost_second (additive, no repricing)
        let total = cost_first + cost_second;
        let expected_total = 40.0 * (1.0 * 60.0 + 2.0 * 60.0) / 3600.0;
        assert!(
            (total - expected_total).abs() < 1e-9,
            "total={total}, expected={expected_total}"
        );
    }

    #[test]
    fn tier_crossing_does_not_reprice_earlier_requests() {
        // 3 tiers: ≤2 mult=1.0, ≤4 mult=2.0, else mult=5.0; duration=30
        let tiers = vec![
            CapacityTier {
                max_requests: Some(2),
                multiplier: 1.0,
            },
            CapacityTier {
                max_requests: Some(4),
                multiplier: 2.0,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 5.0,
            },
        ];
        let forecast = vec![60.0; 5];
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "F".to_string(),
                error: 0.0,
                duration: 30.0,
            }],
            window_size: 5,
            carbon_forecast: forecast.clone(),
            pruning: "none".to_string(),
            pruning_k: 1000,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let scale = 1.0 / 3600.0;
        // positions 1,2 → mult 1.0; positions 3,4 → mult 2.0; position 5 → mult 5.0
        let expected_costs = [
            60.0 * 1.0 * 30.0 * scale, // position 1
            60.0 * 1.0 * 30.0 * scale, // position 2
            60.0 * 2.0 * 30.0 * scale, // position 3 (crosses tier)
            60.0 * 2.0 * 30.0 * scale, // position 4
            60.0 * 5.0 * 30.0 * scale, // position 5 (crosses tier)
        ];
        for (i, &expected) in expected_costs.iter().enumerate() {
            let cost = solver.incremental_carbon_cost(0, 30.0, 0, i as i64, &tiers);
            assert!(
                (cost - expected).abs() < 1e-9,
                "position={}: cost={cost}, expected={expected}",
                i + 1
            );
        }
    }

    #[test]
    fn error_constraint_filters_infeasible_states() {
        // Force deadline=2 so ALL valid slots (0..=2) are inside the error window.
        // With threshold=0.0, only Accurate (error=0) is feasible for any in-window slot.
        let forecast = flat_forecast(5, 40.0);
        let solver = DpSolver {
            flavours: vec![
                Flavour {
                    name: "Accurate".to_string(),
                    error: 0.0,
                    duration: 60.0,
                },
                Flavour {
                    name: "Fast".to_string(),
                    error: 5.0,
                    duration: 10.0,
                },
            ],
            window_size: 5,
            carbon_forecast: forecast,
            pruning: "none".to_string(),
            pruning_k: 1000,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests = vec![SolveRequest {
            request_id: 1,
            arrival_slot: 0,
            deadline_slot: 2,
            assignment_deadline_slot: 2,
        }];
        let tiers = no_tiers();
        let counts = HashMap::new();
        let mut input = make_input(&requests, 0, &tiers, &counts);
        input.max_error_threshold = Some(0.0);
        let result = solver.solve_batch(input);
        assert_eq!(result.len(), 1);
        assert_eq!(result[0].flavour_name, "Accurate");
        assert_eq!(result[0].error, 0.0);
    }

    #[test]
    fn beam_pruning_still_finds_feasible_solution() {
        // Forecast: slots 0-2 (in window) are expensive, slots 3+ are cheap.
        // Beam pruning will keep cheapest states → assigns to slots 3+, outside
        // the error window → error_count == 0 → feasibility filter always passes.
        let forecast = {
            let mut f = vec![100.0f64; 24];
            for v in &mut f[3..] {
                *v = 50.0;
            }
            f
        };
        let solver = DpSolver {
            flavours: vec![
                Flavour {
                    name: "A".to_string(),
                    error: 0.0,
                    duration: 60.0,
                },
                Flavour {
                    name: "B".to_string(),
                    error: 2.5,
                    duration: 30.0,
                },
                Flavour {
                    name: "C".to_string(),
                    error: 5.0,
                    duration: 10.0,
                },
            ],
            window_size: 24,
            carbon_forecast: forecast,
            pruning: "beam".to_string(),
            pruning_k: 5,
            timeout: 10.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests: Vec<SolveRequest> = (1..=5)
            .map(|i| SolveRequest {
                request_id: i,
                arrival_slot: 0,
                deadline_slot: 23,
                assignment_deadline_slot: 23,
            })
            .collect();
        let tiers = no_tiers();
        let counts = HashMap::new();
        let result = solver.solve_batch(make_input(&requests, 0, &tiers, &counts));
        assert_eq!(result.len(), 5, "all requests must be scheduled");
        // The configured future-window size is also the assignment look-ahead,
        // so no request can be placed after arrival slot 0 + 2.
        for a in &result {
            assert!(
                a.slot <= 2,
                "DP must keep assignments within the QoS future horizon"
            );
        }
    }

    #[test]
    fn greedy_fallback_covers_all_requests() {
        let solver = DpSolver {
            flavours: vec![
                Flavour {
                    name: "LongestButInaccurate".to_string(),
                    error: 2.0,
                    duration: 60.0,
                },
                Flavour {
                    name: "LowestError".to_string(),
                    error: 0.0,
                    duration: 1.0,
                },
            ],
            window_size: 5,
            carbon_forecast: flat_forecast(5, 40.0),
            pruning: "none".to_string(),
            pruning_k: 1000,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let requests = vec![
            SolveRequest {
                request_id: 1,
                arrival_slot: 0,
                deadline_slot: 0,
                assignment_deadline_slot: 0,
            },
            SolveRequest {
                request_id: 2,
                arrival_slot: 0,
                deadline_slot: 1,
                assignment_deadline_slot: 1,
            },
            SolveRequest {
                request_id: 3,
                arrival_slot: 0,
                deadline_slot: 2,
                assignment_deadline_slot: 2,
            },
        ];
        let tiers = no_tiers();
        let base = vec![0i64; 5];
        let result = solver.greedy_fallback(&requests, 0, &tiers, &base);
        assert_eq!(result.len(), 3);
        assert!(
            result
                .iter()
                .all(|assignment| assignment.flavour_name == "LowestError")
        );
    }

    #[test]
    fn greedy_fallback_accounts_for_each_earlier_capacity_position() {
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "LowestError".to_owned(),
                error: 0.0,
                duration: 1.0,
            }],
            window_size: 2,
            carbon_forecast: vec![1.0, 2.0],
            pruning: "none".to_owned(),
            pruning_k: 10,
            timeout: 1.0,
            carbon_cost_scale: 1.0,
        };
        let requests = vec![
            SolveRequest {
                request_id: 1,
                arrival_slot: 0,
                deadline_slot: 1,
                assignment_deadline_slot: 1,
            },
            SolveRequest {
                request_id: 2,
                arrival_slot: 0,
                deadline_slot: 1,
                assignment_deadline_slot: 1,
            },
        ];
        let tiers = vec![
            CapacityTier {
                max_requests: Some(1),
                multiplier: 1.0,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 5.0,
            },
        ];
        let base_counts = vec![0, 0];

        let assignments = solver.greedy_fallback(&requests, 0, &tiers, &base_counts);

        assert_eq!(assignments.len(), 2);
        assert_eq!(assignments[0].slot, 0);
        assert_eq!(assignments[1].slot, 1);
    }

    #[test]
    fn empty_batch_returns_empty() {
        let solver = make_solver(flat_forecast(24, 100.0));
        let tiers = no_tiers();
        let counts = HashMap::new();
        let result = solver.solve_batch(make_input(&[], 0, &tiers, &counts));
        assert!(result.is_empty());
    }

    #[test]
    fn current_slot_beyond_window_returns_empty() {
        let solver = DpSolver {
            flavours: vec![Flavour {
                name: "A".to_string(),
                error: 0.0,
                duration: 60.0,
            }],
            window_size: 5,
            carbon_forecast: flat_forecast(5, 100.0),
            pruning: "none".to_string(),
            pruning_k: 100,
            timeout: 5.0,
            carbon_cost_scale: 1.0 / 3600.0,
        };
        let tiers = no_tiers();
        let requests = vec![SolveRequest {
            request_id: 1,
            arrival_slot: 0,
            deadline_slot: 4,
            assignment_deadline_slot: 4,
        }];
        let counts = HashMap::new();
        let result = solver.solve_batch(SolveBatchInput {
            current_slot: 5, // == window_size → early return
            ..make_input_with_maps(&requests, 5, &tiers, &counts)
        });
        assert!(result.is_empty());
    }
}
