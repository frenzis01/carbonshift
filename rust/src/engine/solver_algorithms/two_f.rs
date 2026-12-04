//! Three-stage flavour allocation after an EDF carbon-aware slot placement.
//!
//! * **Stage 1** fixes every request's slot (cheapest legal slot given carbon
//!   intensity and the next capacity-tier position).
//! * **Stage 2** (online) chooses the flavour *mix*: how many requests use
//!   each flavour. It returns the cheapest mix whose total predicted error
//!   keeps the QoS averages within the threshold. Offline 2F instead uses a
//!   greedy pass that only honours the cumulative limit.
//! * **Stage 3** hands the flavours of the chosen mix out to the individual
//!   requests, cheapest slots first getting the longest flavours.
//!
//! Stage 2 never enumerates mixes: it scans the error-budget boundary, see
//! `TWO_F_FLAVOUR_MIX_SEARCH.md`.

use std::cmp::Ordering;
#[cfg(test)]
use std::collections::HashMap;

use crate::engine::solver::{
    CommitReport, ProposedPlacement, SolveInput, SolverAlgorithm, SolverError, SolverProposal,
    SolverScope,
};
use crate::engine::types::{Flavour, get_capacity_multiplier};

use super::shared::{get_fallback_flav, request_slot_bounds, validate_solve_input};

#[cfg(test)]
use super::shared::get_slot_cost;

/// Selects the distinct flavour-allocation contract used after slots are fixed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TwoFMode {
    /// The live scheduler checks one batch-aggregate window and searches for
    /// the cheapest flavour mix.
    Online,
    /// Nshift applies the global error limit without per-slot window checks.
    Offline,
}

/// Implements the three-stage 2F strategy with separate online/offline
/// flavour-allocation backends.
///
/// The legal Rust type name is `TwoFAlgorithm`: Rust identifiers cannot start
/// with a digit. The solver is registered as `2f` online and `offline_2f`
/// when used by nshift's whole-scenario runner.
pub struct TwoFAlgorithm {
    mode: TwoFMode,
}

impl TwoFAlgorithm {
    pub fn new(mode: TwoFMode) -> Self {
        Self { mode }
    }

    /// Stage 1: fix every request's slot in EDF order, pricing the next
    /// request at each candidate slot's current global capacity position.
    ///
    /// Optimal when every window starts at the current slot, which is always
    /// the case online (`request_slot_bounds` clamps arrivals to it): the
    /// earliest-deadline request can take the cheapest free position in its
    /// window without hurting anyone, because every other window contains its
    /// window. With interleaving windows it can be beaten (see the
    /// `edf_placement_can_be_beaten_when_windows_interleave` test).
    fn place_requests(
        &self,
        scope: &SolverScope,
        input: &SolveInput,
    ) -> Result<Vec<PlacedRequest>, SolverError> {
        let mut ordered = input
            .requests
            .iter()
            .map(|request| {
                let (earliest, latest) = request_slot_bounds(input, request, scope)?;
                Ok((request, earliest, latest))
            })
            .collect::<Result<Vec<_>, SolverError>>()?;
        ordered.sort_by_key(|(request, _, _)| {
            (
                request.deadline_slot,
                request.arrival_slot,
                request.request_id,
            )
        });

        let mut slot_counts = input.baseline_slot_counts.clone();
        let mut placed = Vec::with_capacity(ordered.len());
        for (request, earliest, latest) in ordered {
            let mut best: Option<(i32, f64)> = None;
            for slot in earliest..=latest {
                let intensity = input.carbon_forecast[slot as usize];
                let occupied = slot_counts.get(&slot).copied().unwrap_or(0);
                let position = occupied.checked_add(1).ok_or_else(|| {
                    SolverError::Algorithm(format!("capacity position overflowed for slot {slot}"))
                })?;
                let multiplier = get_capacity_multiplier(&input.capacity_tiers, position);
                let unit_cost = intensity * multiplier * input.carbon_cost_duration_scale;
                if !unit_cost.is_finite() || unit_cost < 0.0 {
                    return Err(SolverError::Algorithm(format!(
                        "2F slot cost for slot {slot} must be finite and non-negative"
                    )));
                }

                // Candidate slots are visited in ascending order. Explicitly
                // prefer the lower slot on equal costs, so tie-breaking does
                // not depend on map or flavour iteration order.
                let replace = best.is_none_or(|(best_slot, best_cost)| {
                    unit_cost.total_cmp(&best_cost).then(slot.cmp(&best_slot)) == Ordering::Less
                });
                if replace {
                    best = Some((slot, unit_cost));
                }
            }

            let (slot, unit_cost) = best.ok_or_else(|| {
                SolverError::Algorithm(format!(
                    "2F found no legal placement slot for request {}",
                    request.request_id
                ))
            })?;
            let next_position = slot_counts
                .get(&slot)
                .copied()
                .unwrap_or(0)
                .checked_add(1)
                .ok_or_else(|| {
                    SolverError::Algorithm(format!("capacity position overflowed for slot {slot}"))
                })?;
            slot_counts.insert(slot, next_position);
            placed.push(PlacedRequest {
                request_id: request.request_id,
                slot,
                late: input.current_slot > request.deadline_slot,
                unit_cost,
            });
        }
        Ok(placed)
    }

    /// Online Stages 2 and 3: pick the cheapest admissible flavour mix, then
    /// hand its flavours out to the requests.
    fn solve_online(
        &self,
        input: &SolveInput,
        placed: &[PlacedRequest],
    ) -> Result<Vec<ProposedPlacement>, SolverError> {
        let Some(mix) = cheapest_admissible_mix(input, placed)? else {
            // No mix satisfies QoS. This is infeasibility, not a solver bug:
            // answer with explicitly marked best-effort placements.
            return self.infeasibility_fallback_placements(input, placed);
        };
        let (flavour_indices, _) = minimum_cost_colouring(&mix, placed, &input.qos.flavours)?;
        Ok(proposed_placements(
            placed,
            &input.qos.flavours,
            flavour_indices,
        ))
    }

    /// Preserve Stage-1 slots and assign the profile's minimum-error flavour
    /// when no complete coloring can satisfy QoS.
    fn infeasibility_fallback_placements(
        &self,
        input: &SolveInput,
        placed: &[PlacedRequest],
    ) -> Result<Vec<ProposedPlacement>, SolverError> {
        let fallback_flavour = get_fallback_flav(&input.qos.flavours)?;
        Ok(placed
            .iter()
            .map(|request| {
                let flavour_name = fallback_flavour.name.clone();
                if request.late {
                    ProposedPlacement::late_infeasibility_fallback(
                        request.request_id,
                        request.slot,
                        flavour_name,
                    )
                } else {
                    ProposedPlacement::infeasibility_fallback(
                        request.request_id,
                        request.slot,
                        flavour_name,
                    )
                }
            })
            .collect())
    }

    fn solve_offline(
        &self,
        input: &SolveInput,
        placed: &[PlacedRequest],
    ) -> Result<Vec<ProposedPlacement>, SolverError> {
        match offline_greedy_colouring(input, placed)? {
            Some(placements) => Ok(placements),
            None => self.infeasibility_fallback_placements(input, placed),
        }
    }
}

impl SolverAlgorithm for TwoFAlgorithm {
    // 2F learns nothing between batches, so it carries no state.
    type State = ();
    type Delta = ();

    fn initial_state(&self, _scope: &SolverScope) {}

    fn solve(
        &self,
        _snapshot: &(),
        scope: &SolverScope,
        input: &SolveInput,
    ) -> Result<(SolverProposal, ()), SolverError> {
        if input.requests.is_empty() {
            return Ok((SolverProposal::default(), ()));
        }
        validate_solve_input(input, scope)?;

        let placed = self.place_requests(scope, input)?;
        let placements = match self.mode {
            TwoFMode::Online => self.solve_online(input, &placed)?,
            TwoFMode::Offline => self.solve_offline(input, &placed)?,
        };
        Ok((SolverProposal { placements }, ()))
    }

    fn merge(&self, _state: &mut (), _delta: (), _committed: &CommitReport) {}
}

/// Turn one flavour index per placed request into solver placements.
fn proposed_placements(
    placed: &[PlacedRequest],
    flavours: &[Flavour],
    flavour_indices: Vec<usize>,
) -> Vec<ProposedPlacement> {
    placed
        .iter()
        .zip(flavour_indices)
        .map(|(request, flavour_index)| {
            let flavour_name = flavours[flavour_index].name.clone();
            if request.late {
                ProposedPlacement::late(request.request_id, request.slot, flavour_name)
            } else {
                ProposedPlacement::new(request.request_id, request.slot, flavour_name)
            }
        })
        .collect()
}

/// A request whose carbon-aware slot is already fixed by Stage 1.
#[derive(Debug, Clone)]
struct PlacedRequest {
    request_id: u64,
    slot: i32,
    late: bool,
    /// Cost multiplier for this request's exact occupancy rank, excluding
    /// flavour duration; used to compare distribution lower costs.
    unit_cost: f64,
}

/// A flavour mix: `counts[i]` requests use `flavours[i]` (profile order).
#[derive(Debug, Clone)]
struct FlavourDistribution {
    counts: Vec<usize>,
}

/// Would a batch whose requests add `added_error` in total (the sum of their
/// predicted errors) keep the QoS averages within the threshold?
///
/// Two averages are checked. The cumulative one applies only when the
/// profile's hard cumulative limit is on. The window one is deliberately
/// aggregate and centred on the current slot: it compares the profile's
/// existing window snapshot plus the whole batch, independent of the batch's
/// Stage-1 slots.
///
/// Both averages grow with `added_error`, so the answer flips from `true` to
/// `false` at most once as the batch error grows. The search relies on that.
fn batch_error_is_admissible(input: &SolveInput, request_count: usize, added_error: f64) -> bool {
    let qos = &input.qos;
    if qos.cumulative_error_hard_limit {
        let count = qos.cumulative_err.count + request_count as f64;
        let within =
            count > 0.0 && (qos.cumulative_err.sum + added_error) / count <= qos.max_average_error;
        if !within {
            return false;
        }
    }
    let baseline = &qos.error_window.baseline_err;
    let count = baseline.count + request_count as f64;
    count > 0.0 && (baseline.sum + added_error) / count <= qos.max_average_error
}

/// The flavours that can ever be worth choosing, most accurate first.
///
/// A flavour with at least the error *and* at least the duration of another
/// one is never useful: swapping its requests to the other flavour lowers (or
/// keeps) both error and cost. Dropping those leaves a list where error
/// strictly rises and duration strictly falls, which the search needs.
struct FlavourFrontier {
    /// Index of each kept flavour in the profile's flavour list.
    original_index: Vec<usize>,
    error: Vec<f64>,
    duration: Vec<f64>,
}

impl FlavourFrontier {
    fn new(flavours: &[Flavour]) -> Self {
        let mut order: Vec<usize> = (0..flavours.len()).collect();
        order.sort_by(|left, right| {
            flavours[*left]
                .error
                .total_cmp(&flavours[*right].error)
                .then_with(|| {
                    flavours[*left]
                        .duration
                        .total_cmp(&flavours[*right].duration)
                })
                .then_with(|| left.cmp(right))
        });
        let mut frontier = Self {
            original_index: Vec::new(),
            error: Vec::new(),
            duration: Vec::new(),
        };
        for index in order {
            let flavour = &flavours[index];
            // Sorted by error, so a flavour is useful only if it is strictly
            // faster than every more accurate flavour kept so far.
            if frontier
                .duration
                .last()
                .is_none_or(|last| flavour.duration < *last)
            {
                frontier.original_index.push(index);
                frontier.error.push(flavour.error);
                frontier.duration.push(flavour.duration);
            }
        }
        frontier
    }

    fn len(&self) -> usize {
        self.error.len()
    }
}

/// Request prices (Stage-1 unit costs) in ascending order with running sums,
/// so the exact cost of any flavour mix is a handful of subtractions.
struct PriceProfile {
    /// `ascending_prefix[k]` is the sum of the `k` cheapest unit costs.
    ascending_prefix: Vec<f64>,
}

impl PriceProfile {
    fn new(placed: &[PlacedRequest]) -> Self {
        // Stage 1 guarantees finite, non-negative unit costs.
        let mut prices: Vec<f64> = placed.iter().map(|request| request.unit_cost).collect();
        prices.sort_by(f64::total_cmp);
        let mut ascending_prefix = Vec::with_capacity(prices.len() + 1);
        ascending_prefix.push(0.0);
        for price in prices {
            let previous = ascending_prefix.last().copied().unwrap_or_default();
            ascending_prefix.push(previous + price);
        }
        Self { ascending_prefix }
    }

    /// Exact carbon cost of a mix given as counts in frontier order (longest
    /// duration first, which is also most accurate first).
    ///
    /// Stage 3 gives the cheapest requests to the longest flavour, the next
    /// cheapest to the next flavour, and so on, so each flavour pays for one
    /// consecutive block of the sorted prices. `counts` must sum to the number
    /// of priced requests.
    fn cost(&self, counts: &[usize], durations: &[f64]) -> f64 {
        let mut start = 0;
        let mut total = 0.0;
        for (count, duration) in counts.iter().zip(durations) {
            let end = start + count;
            total += (self.ascending_prefix[end] - self.ascending_prefix[start]) * duration;
            start = end;
        }
        total
    }
}

/// Searches for the cheapest admissible flavour mix. See
/// `TWO_F_FLAVOUR_MIX_SEARCH.md` for the reasoning in plain language.
struct MixSearch<'a> {
    input: &'a SolveInput,
    frontier: &'a FlavourFrontier,
    prices: &'a PriceProfile,
    request_count: usize,
    /// Counts being built, in frontier order.
    counts: Vec<usize>,
    /// Cheapest admissible mix found so far, with its cost.
    best: Option<(f64, Vec<usize>)>,
}

impl MixSearch<'_> {
    /// Try every split of the `remaining` requests over the first
    /// `frontier.len() - 2` flavours (up to the point where the budget stops
    /// being the limit, see the `break` below); the last two flavours are
    /// decided directly. `error_so_far` is the error of the counts already fixed.
    fn visit(&mut self, depth: usize, remaining: usize, error_so_far: f64) {
        let frontier = self.frontier;
        if depth + 2 == frontier.len() {
            self.finish_with_last_two(depth, remaining, error_so_far);
            return;
        }
        let fastest_error = frontier.error[frontier.len() - 1];
        for count in 0..=remaining {
            self.counts[depth] = count;
            let error_with_count = error_so_far + frontier.error[depth] * count as f64;
            self.visit(depth + 1, remaining - count, error_with_count);

            // Stop once giving every remaining request to the fastest flavour
            // is admissible. Any larger `count` can be turned into that mix by
            // moving requests to faster flavours, which never raises the cost,
            // so it cannot beat the mix already evaluated for this `count`.
            let all_fastest = error_with_count + fastest_error * (remaining - count) as f64;
            if batch_error_is_admissible(self.input, self.request_count, all_fastest) {
                break;
            }
        }
    }

    /// Split `remaining` requests between the two flavours left, `slow` (more
    /// accurate, longer) and `fast`. Turning a `slow` request into a `fast`
    /// one never raises the cost, so the best split gives `fast` as many
    /// requests as the error budget admits. Admissibility only flips once as
    /// `fast` grows, so a binary search finds that largest count.
    fn finish_with_last_two(&mut self, slow: usize, remaining: usize, error_so_far: f64) {
        let fast = slow + 1;
        let (slow_error, fast_error) = (self.frontier.error[slow], self.frontier.error[fast]);
        let admits = |fast_count: usize| {
            let added = error_so_far
                + slow_error * (remaining - fast_count) as f64
                + fast_error * fast_count as f64;
            batch_error_is_admissible(self.input, self.request_count, added)
        };
        // Even the most accurate split fails: this prefix cannot be admitted.
        if !admits(0) {
            return;
        }
        // Invariant: `admits(low)` holds.
        let (mut low, mut high) = (0, remaining);
        while low < high {
            let middle = low + (high - low).div_ceil(2);
            if admits(middle) {
                low = middle;
            } else {
                high = middle - 1;
            }
        }
        self.counts[slow] = remaining - low;
        self.counts[fast] = low;
        let cost = self.prices.cost(&self.counts, &self.frontier.duration);
        // Strict `<` keeps the first of equal-cost mixes, so ties resolve
        // deterministically to the mix with the fewest most-accurate requests.
        if self
            .best
            .as_ref()
            .is_none_or(|(best_cost, _)| cost < *best_cost)
        {
            self.best = Some((cost, self.counts.clone()));
        }
    }
}

/// Stage 2: the cheapest flavour mix whose total predicted error keeps the QoS
/// averages within the threshold, or `None` when no mix does.
///
/// The cost is exact for the Stage-1 prices: it is what Stage 3 will pay when
/// it hands the mix out. The result is therefore optimal for the fixed slots.
fn cheapest_admissible_mix(
    input: &SolveInput,
    placed: &[PlacedRequest],
) -> Result<Option<FlavourDistribution>, SolverError> {
    let flavours = &input.qos.flavours;
    if flavours.is_empty() {
        return Err(SolverError::EmptyFlavours);
    }
    let request_count = placed.len();
    let frontier = FlavourFrontier::new(flavours);

    let best_counts = if frontier.len() == 1 {
        // One useful flavour: everything uses it, if that is admissible.
        batch_error_is_admissible(
            input,
            request_count,
            frontier.error[0] * request_count as f64,
        )
        .then(|| vec![request_count])
    } else {
        let prices = PriceProfile::new(placed);
        let mut search = MixSearch {
            input,
            frontier: &frontier,
            prices: &prices,
            request_count,
            counts: vec![0; frontier.len()],
            best: None,
        };
        search.visit(0, request_count, 0.0);
        search.best.map(|(_, counts)| counts)
    };

    // Map frontier order back to the profile's flavour order; flavours that
    // were never useful get no requests.
    Ok(best_counts.map(|counts| {
        let mut original = vec![0; flavours.len()];
        for (count, index) in counts.iter().zip(&frontier.original_index) {
            original[*index] = *count;
        }
        FlavourDistribution { counts: original }
    }))
}

/// Test-only reference: every way to split `request_count` requests over
/// `flavour_count` flavours. Used to check the boundary search against brute
/// force; production code never enumerates mixes.
#[cfg(test)]
fn enumerate_count_vectors(
    flavour_count: usize,
    request_count: usize,
    current: &mut Vec<usize>,
    visit: &mut impl FnMut(&[usize]),
) {
    if flavour_count == 1 {
        current.push(request_count);
        visit(current);
        current.pop();
        return;
    }
    for count in 0..=request_count {
        current.push(count);
        enumerate_count_vectors(flavour_count - 1, request_count - count, current, visit);
        current.pop();
    }
}

/// Test-only exhaustive reference enumerator used to validate optimized
/// coloring costs on small examples.
///
/// The recursion assigns exactly one flavour to `placed[request_index]` at
/// each level. It decrements `remaining` before descending, which guarantees
/// that each flavor is used exactly as often as the distribution specifies
/// and avoids generating duplicate permutations for repeated flavors. The
/// slot occupancy map is updated around the recursive call so
/// `get_slot_cost` charges the request at the correct next global tier
/// position, then restored before the sibling flavor choice is examined.
///
/// No list of permutations is built: `visit` is called immediately at each
/// leaf, once all requests have a flavor. The number of leaves is the
/// multiset permutation count `N! / product(n_i!)`. Production offline 2F
/// uses a greedy coloring pass instead.
///
/// # Arguments
///
/// * `request_index` — index of the next fixed placement to color. It starts
///   at zero and increases by one per recursive level.
/// * `placed` — EDF-ordered requests with immutable Stage-1 slots.
/// * `flavours` — the profile's ordered flavor definitions; indices in
///   `remaining` and `selected` refer to this slice.
/// * `input` — forecast, capacity tiers, and duration scale used to price
///   each request at its fixed slot.
/// * `remaining` — mutable counts for the current distribution. Each branch
///   consumes one count and restores it when returning.
/// * `slot_counts` — mutable global occupancy, initialized to baseline
///   assignments. Each request's count is added while its descendants are
///   priced, then rolled back before trying another flavor.
/// * `selected` — mutable flavor-index prefix, aligned with the first
///   `request_index` entries of `placed`.
/// * `total_cost` — carbon cost accumulated for that prefix.
/// * `visit` — fallible callback invoked for each complete, distinct coloring
///   with its selected flavor indices and total cost. Returning `Err` aborts
///   the enumeration and propagates the solver error.
#[cfg(test)]
fn enumerate_colourings(
    request_index: usize,
    placed: &[PlacedRequest],
    flavours: &[Flavour],
    input: &SolveInput,
    remaining: &mut [usize],
    slot_counts: &mut HashMap<i32, i64>,
    selected: &mut Vec<usize>,
    total_cost: f64,
    visit: &mut impl FnMut(&[usize], f64) -> Result<(), SolverError>,
) -> Result<(), SolverError> {
    if request_index == placed.len() {
        // A leaf is a complete distinct permutation because every count was
        // consumed exactly once along this recursion path.
        return visit(selected, total_cost);
    }

    for flavour_index in 0..remaining.len() {
        if remaining[flavour_index] == 0 {
            continue;
        }
        // Select this flavor for the next EDF placement. Consuming the count
        // makes repeated flavors indistinguishable and prevents duplicate
        // permutations.
        remaining[flavour_index] -= 1;
        selected.push(flavour_index);

        let request = &placed[request_index];
        // Price before incrementing occupancy: the helper uses the current
        // count to calculate this request's 1-indexed capacity-tier position.
        let cost = get_slot_cost(
            request.slot,
            &flavours[flavour_index],
            &input.carbon_forecast,
            &input.capacity_tiers,
            slot_counts,
            input.carbon_cost_duration_scale,
        );
        if !cost.is_finite() || cost < 0.0 {
            selected.pop();
            remaining[flavour_index] += 1;
            return Err(SolverError::Algorithm(format!(
                "2F colouring cost for request {} must be finite and non-negative",
                request.request_id
            )));
        }
        let previous_count = slot_counts.get(&request.slot).copied().unwrap_or(0);
        let Some(next_count) = previous_count.checked_add(1) else {
            selected.pop();
            remaining[flavour_index] += 1;
            return Err(SolverError::Algorithm(format!(
                "capacity position overflowed for slot {}",
                request.slot
            )));
        };
        slot_counts.insert(request.slot, next_count);
        let branch_result = enumerate_colourings(
            request_index + 1,
            placed,
            flavours,
            input,
            remaining,
            slot_counts,
            selected,
            total_cost + cost,
            visit,
        );
        if previous_count == 0 {
            slot_counts.remove(&request.slot);
        } else {
            slot_counts.insert(request.slot, previous_count);
        }
        // Restore the branch-local assignment state before either propagating
        // an error or trying the next available flavor.
        selected.pop();
        remaining[flavour_index] += 1;
        branch_result?;
    }
    Ok(())
}

/// Offline coloring is a greedy approximation constrained only by global
/// cumulative error.
fn offline_greedy_colouring(
    input: &SolveInput,
    placed: &[PlacedRequest],
) -> Result<Option<Vec<ProposedPlacement>>, SolverError> {
    let flavours = &input.qos.flavours;
    let minimum_error = get_fallback_flav(flavours)?.error;

    let cumulative = &input.qos.cumulative_err;
    let cumulative_count = cumulative.count + placed.len() as f64;
    let check_cumulative = input.qos.cumulative_error_hard_limit && cumulative_count > 0.0;
    if check_cumulative
        && (cumulative.sum + minimum_error * placed.len() as f64) / cumulative_count
            > input.qos.max_average_error
    {
        return Ok(None);
    }

    let mut request_order: Vec<usize> = (0..placed.len()).collect();
    request_order.sort_by(|left, right| {
        placed[*right]
            .unit_cost
            .total_cmp(&placed[*left].unit_cost)
            .then_with(|| placed[*left].slot.cmp(&placed[*right].slot))
            .then_with(|| placed[*left].request_id.cmp(&placed[*right].request_id))
    });
    let mut flavour_order: Vec<usize> = (0..flavours.len()).collect();
    flavour_order.sort_by(|left, right| {
        flavours[*left]
            .duration
            .total_cmp(&flavours[*right].duration)
            .then_with(|| flavours[*left].error.total_cmp(&flavours[*right].error))
            .then_with(|| left.cmp(right))
    });

    let mut flavour_indices = vec![0; placed.len()];
    let mut assigned_error = 0.0;
    let mut remaining = placed.len();
    for request_index in request_order {
        let remaining_after = remaining - 1;
        let flavour_index = flavour_order
            .iter()
            .copied()
            .find(|index| {
                !check_cumulative
                    || (cumulative.sum
                        + assigned_error
                        + flavours[*index].error
                        + minimum_error * remaining_after as f64)
                        / cumulative_count
                        <= input.qos.max_average_error
            })
            .ok_or_else(|| {
                SolverError::Algorithm(
                    "offline 2F could not preserve the global error budget".to_owned(),
                )
            })?;
        flavour_indices[request_index] = flavour_index;
        assigned_error += flavours[flavour_index].error;
        remaining -= 1;
    }

    if check_cumulative
        && (cumulative.sum + assigned_error) / cumulative_count > input.qos.max_average_error
    {
        return Err(SolverError::Algorithm(
            "offline 2F coloring violated the global error limit".to_owned(),
        ));
    }

    Ok(Some(proposed_placements(placed, flavours, flavour_indices)))
}

/// Stage 3: hand the chosen flavour mix out to the individual requests.
///
/// Stage 1 fixes both each request's slot and its capacity-tier position, so
/// a request's cost is `unit_cost * flavour.duration`. Stage 2 has already
/// checked QoS for the mix; which request gets which flavour cannot change
/// feasibility. By the rearrangement inequality the cheapest hand-out pairs
/// ascending unit costs with descending durations: the cheapest slots get the
/// longest (most accurate) flavours. No permutation is ever enumerated.
fn minimum_cost_colouring(
    distribution: &FlavourDistribution,
    placed: &[PlacedRequest],
    flavours: &[Flavour],
) -> Result<(Vec<usize>, f64), SolverError> {
    let distribution_size = distribution
        .counts
        .iter()
        .try_fold(0usize, |total, count| total.checked_add(*count))
        .ok_or_else(|| {
            SolverError::Algorithm("2F flavour distribution size overflowed".to_owned())
        })?;
    if distribution.counts.len() != flavours.len() || distribution_size != placed.len() {
        return Err(SolverError::Algorithm(
            "2F online distribution does not match the placed requests and flavours".to_owned(),
        ));
    }

    let mut request_order: Vec<usize> = (0..placed.len()).collect();
    request_order.sort_by(|left, right| {
        placed[*left]
            .unit_cost
            .total_cmp(&placed[*right].unit_cost)
            .then_with(|| left.cmp(right))
    });

    let mut flavour_order = Vec::with_capacity(distribution_size);
    for (flavour_index, count) in distribution.counts.iter().enumerate() {
        flavour_order.extend(std::iter::repeat_n(flavour_index, *count));
    }
    flavour_order.sort_by(|left, right| {
        flavours[*right]
            .duration
            .total_cmp(&flavours[*left].duration)
            .then_with(|| left.cmp(right))
    });

    let mut flavour_indices = vec![0; placed.len()];
    let mut total_cost = 0.0;
    for (request_index, flavour_index) in request_order.into_iter().zip(flavour_order) {
        flavour_indices[request_index] = flavour_index;
        total_cost += placed[request_index].unit_cost * flavours[flavour_index].duration;
    }
    if !total_cost.is_finite() || total_cost < 0.0 {
        return Err(SolverError::Algorithm(
            "2F online coloring cost must be finite and non-negative".to_owned(),
        ));
    }
    Ok((flavour_indices, total_cost))
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use crate::engine::qos::QosProfileId;
    use crate::engine::solver::{
        ErrorTotals, ErrorWindowInput, QoSProfileInput, SolveInput, SolveRequest, SolverAlgorithm,
        SolverScope,
    };
    use crate::types::{CapacityTier, Flavour};

    use super::{
        FlavourDistribution, PlacedRequest, TwoFAlgorithm, TwoFMode, cheapest_admissible_mix,
        enumerate_colourings, enumerate_count_vectors, minimum_cost_colouring,
        offline_greedy_colouring,
    };

    fn request(id: u64, arrival_slot: i32, deadline_slot: i32) -> SolveRequest {
        SolveRequest {
            request_id: id,
            arrival_slot,
            deadline_slot,
            assignment_deadline_slot: deadline_slot,
        }
    }

    fn flavour(name: &str, error: f64, duration: f64) -> Flavour {
        Flavour {
            name: name.to_owned(),
            error,
            duration,
        }
    }

    fn input(
        requests: Vec<SolveRequest>,
        forecast: Vec<f64>,
        flavours: Vec<Flavour>,
    ) -> SolveInput {
        let total_slots = forecast.len();
        SolveInput {
            current_slot: 0,
            requests,
            carbon_forecast: forecast,
            capacity_tiers: vec![CapacityTier {
                max_requests: None,
                multiplier: 1.0,
            }],
            baseline_slot_counts: HashMap::new(),
            carbon_cost_duration_scale: 1.0,
            forecast_max_slot: Some(total_slots as i32 - 1),
            qos: QoSProfileInput {
                profile_id: QosProfileId::default_profile(),
                flavours,
                cumulative_error_constraint_active: false,
                cumulative_error_hard_limit: false,
                cumulative_err: ErrorTotals::default(),
                err_by_slot: HashMap::new(),
                max_average_error: 100.0,
                error_window: ErrorWindowInput {
                    baseline_err: ErrorTotals::default(),
                    past_slots: 0,
                    future_slots: total_slots as i32 - 1,
                },
            },
        }
    }

    fn scope(total_slots: usize) -> SolverScope {
        SolverScope {
            profile_id: QosProfileId::default_profile(),
            total_slots,
        }
    }

    fn solve(
        mode: TwoFMode,
        input: &SolveInput,
    ) -> Result<crate::engine::solver::SolverProposal, crate::engine::solver::SolverError> {
        let algorithm = TwoFAlgorithm::new(mode);
        let solver_scope = scope(input.carbon_forecast.len());
        algorithm.initial_state(&solver_scope);
        let (proposal, _) = algorithm.solve(&(), &solver_scope, input)?;
        Ok(proposal)
    }

    /// Placed requests with the given Stage-1 unit costs, all in slot 0.
    fn placed_with_prices(prices: &[f64]) -> Vec<PlacedRequest> {
        prices
            .iter()
            .enumerate()
            .map(|(index, unit_cost)| PlacedRequest {
                request_id: index as u64 + 1,
                slot: 0,
                late: false,
                unit_cost: *unit_cost,
            })
            .collect()
    }

    /// Input whose current window may add `window_budget` more error in total
    /// to a batch of `request_count` requests (cumulative limit off).
    fn input_with_window_budget(
        flavours: Vec<Flavour>,
        request_count: usize,
        window_budget: f64,
    ) -> SolveInput {
        let mut solve_input = input(
            (0..request_count)
                .map(|id| request(id as u64 + 1, 0, 0))
                .collect(),
            vec![1.0],
            flavours,
        );
        // threshold 1.0, empty history: allowed total error == count * 1.0,
        // so shift the threshold to get exactly `window_budget`.
        solve_input.qos.max_average_error = window_budget / request_count as f64;
        solve_input
    }

    /// Cost of a mix in profile order, as Stage 3 would pay for it.
    fn stage_three_cost(
        mix: &FlavourDistribution,
        placed: &[PlacedRequest],
        flavours: &[Flavour],
    ) -> f64 {
        minimum_cost_colouring(mix, placed, flavours).unwrap().1
    }

    /// The README's worked example: five requests, error budget 15.
    #[test]
    fn worked_example_from_the_documentation() {
        let flavours = vec![
            flavour("Accurate", 0.0, 60.0),
            flavour("Balanced", 2.5, 30.0),
            flavour("Fast", 5.0, 10.0),
        ];
        let placed = placed_with_prices(&[1.0, 1.0, 2.0, 4.0, 6.0]);
        let solve_input = input_with_window_budget(flavours.clone(), 5, 15.0);

        let mix = cheapest_admissible_mix(&solve_input, &placed)
            .unwrap()
            .unwrap();

        assert_eq!(mix.counts, vec![2, 0, 3]);
        assert_eq!(stage_three_cost(&mix, &placed, &flavours), 240.0);
    }

    /// The boundary search must match a brute-force scan of every mix, across
    /// random flavour sets (including dominated and equal-error flavours),
    /// prices, histories and both budget types.
    #[test]
    fn boundary_search_matches_brute_force_enumeration() {
        use rand::{Rng, SeedableRng, rngs::SmallRng};

        let mut rng = SmallRng::seed_from_u64(2024);
        for case in 0..600 {
            let flavour_count = rng.gen_range(1..=4);
            let flavours: Vec<Flavour> = (0..flavour_count)
                .map(|index| {
                    flavour(
                        &format!("F{index}"),
                        // Coarse grids create ties and dominated flavours.
                        rng.gen_range(0..=6) as f64 * 0.75,
                        rng.gen_range(1..=8) as f64 * 5.0,
                    )
                })
                .collect();
            let request_count = rng.gen_range(1..=10);
            let prices: Vec<f64> = (0..request_count)
                .map(|_| rng.gen_range(1..=8) as f64 * 0.5)
                .collect();
            let placed = placed_with_prices(&prices);

            let mut solve_input = input(
                (0..request_count)
                    .map(|id| request(id as u64 + 1, 0, 0))
                    .collect(),
                vec![1.0],
                flavours.clone(),
            );
            solve_input.qos.max_average_error = rng.gen_range(0.0..5.0);
            solve_input.qos.error_window.baseline_err = ErrorTotals {
                sum: rng.gen_range(0.0..20.0),
                count: rng.gen_range(0..8) as f64,
            };
            if rng.gen_bool(0.5) {
                solve_input.qos.cumulative_error_hard_limit = true;
                solve_input.qos.cumulative_err = ErrorTotals {
                    sum: rng.gen_range(0.0..60.0),
                    count: rng.gen_range(0..20) as f64,
                };
            }

            let mut brute_force_best: Option<f64> = None;
            enumerate_count_vectors(
                flavour_count,
                request_count,
                &mut Vec::new(),
                &mut |counts| {
                    let added: f64 = counts
                        .iter()
                        .zip(&flavours)
                        .map(|(count, flavour)| *count as f64 * flavour.error)
                        .sum();
                    if super::batch_error_is_admissible(&solve_input, request_count, added) {
                        let mix = FlavourDistribution {
                            counts: counts.to_vec(),
                        };
                        let cost = stage_three_cost(&mix, &placed, &flavours);
                        brute_force_best = Some(brute_force_best.map_or(cost, |b| b.min(cost)));
                    }
                },
            );

            let found = cheapest_admissible_mix(&solve_input, &placed).unwrap();
            match (found, brute_force_best) {
                (None, None) => {}
                (Some(mix), Some(best)) => {
                    let added: f64 = mix
                        .counts
                        .iter()
                        .zip(&flavours)
                        .map(|(count, flavour)| *count as f64 * flavour.error)
                        .sum();
                    assert!(
                        super::batch_error_is_admissible(&solve_input, request_count, added),
                        "case {case}: returned mix is not admissible"
                    );
                    assert_eq!(mix.counts.iter().sum::<usize>(), request_count);
                    let cost = stage_three_cost(&mix, &placed, &flavours);
                    assert!(
                        (cost - best).abs() <= 1e-9 * best.max(1.0),
                        "case {case}: search cost {cost} != brute force {best}"
                    );
                }
                (found, best) => panic!("case {case}: found {found:?} but brute force {best:?}"),
            }
        }
    }

    #[test]
    fn mix_search_reports_infeasibility_when_even_the_most_accurate_mix_fails() {
        let flavours = vec![flavour("Accurate", 1.0, 60.0), flavour("Fast", 5.0, 10.0)];
        let placed = placed_with_prices(&[1.0, 1.0, 1.0]);
        // Budget 2 < 3 requests * minimum error 1.
        let solve_input = input_with_window_budget(flavours, 3, 2.0);

        assert!(
            cheapest_admissible_mix(&solve_input, &placed)
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn dominated_flavours_never_receive_requests() {
        let flavours = vec![
            flavour("Slow-and-sloppy", 4.0, 50.0), // dominated by Balanced
            flavour("Accurate", 0.0, 60.0),
            flavour("Balanced", 2.0, 30.0),
            flavour("Fast", 5.0, 10.0),
        ];
        let placed = placed_with_prices(&[1.0; 8]);
        let solve_input = input_with_window_budget(flavours, 8, 20.0);

        let mix = cheapest_admissible_mix(&solve_input, &placed)
            .unwrap()
            .unwrap();

        assert_eq!(mix.counts[0], 0);
        assert_eq!(mix.counts.iter().sum::<usize>(), 8);
    }

    /// Batches of thousands of requests must be solved without enumerating
    /// the millions of possible mixes, and must respect the budget.
    #[test]
    fn mix_search_handles_five_thousand_requests() {
        use rand::{Rng, SeedableRng, rngs::SmallRng};

        let flavours = vec![
            flavour("Accurate", 0.0, 60.0),
            flavour("Balanced", 2.5, 30.0),
            flavour("Fast", 5.0, 10.0),
        ];
        let mut rng = SmallRng::seed_from_u64(5000);
        let prices: Vec<f64> = (0..5_000)
            .map(|_| rng.gen_range(0.5..1.5) * [1.0, 1.5, 5.0][rng.gen_range(0..3)])
            .collect();
        let placed = placed_with_prices(&prices);
        let solve_input = input_with_window_budget(flavours.clone(), 5_000, 4.0 * 5_000.0);

        let started = std::time::Instant::now();
        let mix = cheapest_admissible_mix(&solve_input, &placed)
            .unwrap()
            .unwrap();

        assert!(started.elapsed() < std::time::Duration::from_secs(1));
        assert_eq!(mix.counts.iter().sum::<usize>(), 5_000);
        let added: f64 = mix
            .counts
            .iter()
            .zip(&flavours)
            .map(|(count, flavour)| *count as f64 * flavour.error)
            .sum();
        assert!(added <= 4.0 * 5_000.0 + 1e-6);
    }

    #[test]
    fn hard_cumulative_limit_binds_even_when_the_window_is_loose() {
        let flavours = vec![flavour("Accurate", 0.0, 60.0), flavour("Fast", 5.0, 10.0)];
        let placed = placed_with_prices(&[1.0; 10]);
        let mut solve_input = input_with_window_budget(flavours, 10, 50.0);
        // History already sits exactly at the 4.0 threshold, so the batch may
        // add at most 4.0 per request: 8 Fast would overshoot, 8 is the cap.
        solve_input.qos.max_average_error = 4.0;
        solve_input.qos.error_window.baseline_err = ErrorTotals::default();
        solve_input.qos.cumulative_error_hard_limit = true;
        solve_input.qos.cumulative_err = ErrorTotals {
            sum: 400.0,
            count: 100.0,
        };

        let mix = cheapest_admissible_mix(&solve_input, &placed)
            .unwrap()
            .unwrap();

        // 10 requests * 4.0 = 40 total error allowed => at most 8 Fast.
        assert_eq!(mix.counts, vec![2, 8]);
    }

    #[test]
    fn edf_placement_updates_capacity_tiers_between_requests() {
        let mut solve_input = input(
            vec![request(2, 0, 1), request(1, 0, 0)],
            vec![1.0, 1.0],
            vec![flavour("Only", 0.0, 1.0)],
        );
        solve_input.capacity_tiers = vec![
            CapacityTier {
                max_requests: Some(1),
                multiplier: 1.0,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 10.0,
            },
        ];
        solve_input.qos.error_window.future_slots = 1;

        let proposal = solve(TwoFMode::Online, &solve_input).unwrap();

        assert_eq!(
            proposal
                .placements
                .iter()
                .map(|placement| (placement.req_id, placement.scheduled_slot))
                .collect::<Vec<_>>(),
            vec![(1, 0), (2, 1)]
        );

        let tie_input = input(
            vec![request(3, 0, 1)],
            vec![1.0, 1.0],
            vec![flavour("Only", 0.0, 1.0)],
        );
        let tie_proposal = solve(TwoFMode::Online, &tie_input).unwrap();
        assert_eq!(tie_proposal.placements[0].scheduled_slot, 0);
    }

    /// Exact minimum of the total unit price over every way to put each request
    /// in a slot of its window, with live capacity-tier pricing.
    fn brute_force_minimum_price(
        windows: &[(i32, i32)],
        forecast: &[f64],
        tiers: &[CapacityTier],
        baseline: &HashMap<i32, i64>,
    ) -> f64 {
        let slots = forecast.len();
        let mut best = f64::INFINITY;
        let mut choice: Vec<i32> = windows.iter().map(|(earliest, _)| *earliest).collect();
        loop {
            let mut counts = vec![0i64; slots];
            for slot in &choice {
                counts[*slot as usize] += 1;
            }
            let mut price = 0.0;
            for (slot, added) in counts.iter().enumerate() {
                let before = baseline.get(&(slot as i32)).copied().unwrap_or(0);
                for position in 1..=*added {
                    price +=
                        forecast[slot] * super::get_capacity_multiplier(tiers, before + position);
                }
            }
            best = best.min(price);
            // Advance the mixed-radix counter over the windows.
            let mut index = 0;
            loop {
                if index == windows.len() {
                    return best;
                }
                if choice[index] < windows[index].1 {
                    choice[index] += 1;
                    break;
                }
                choice[index] = windows[index].0;
                index += 1;
            }
        }
    }

    fn random_tiers(rng: &mut rand::rngs::SmallRng) -> Vec<CapacityTier> {
        use rand::Rng;
        let first = rng.gen_range(1..=3);
        vec![
            CapacityTier {
                max_requests: Some(first),
                multiplier: 1.0,
            },
            CapacityTier {
                max_requests: Some(first + rng.gen_range(1..=3)),
                multiplier: 1.5,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 5.0,
            },
        ]
    }

    /// Online batches are solved at the current slot, so every window starts
    /// there (`arrival.max(current)`) and the windows are nested. In that case
    /// the one-at-a-time EDF placement reaches the true minimum total price.
    #[test]
    fn edf_placement_is_optimal_when_every_window_starts_at_the_current_slot() {
        use rand::{Rng, SeedableRng, rngs::SmallRng};

        let mut rng = SmallRng::seed_from_u64(7);
        for case in 0..300 {
            let slots = rng.gen_range(2..=5usize);
            let request_count = rng.gen_range(1..=7usize);
            let forecast: Vec<f64> = (0..slots).map(|_| rng.gen_range(1.0..9.0)).collect();
            let deadlines: Vec<i32> = (0..request_count)
                .map(|_| rng.gen_range(0..slots as i32))
                .collect();
            let mut solve_input = input(
                deadlines
                    .iter()
                    .enumerate()
                    // Arrival slots before the current slot (0) are clamped to it.
                    .map(|(id, deadline)| request(id as u64 + 1, 0, *deadline))
                    .collect(),
                forecast.clone(),
                vec![flavour("Only", 0.0, 1.0)],
            );
            solve_input.capacity_tiers = random_tiers(&mut rng);
            solve_input.baseline_slot_counts = (0..slots as i32)
                .map(|slot| (slot, rng.gen_range(0..=3i64)))
                .collect();

            let placed = TwoFAlgorithm::new(TwoFMode::Online)
                .place_requests(&scope(slots), &solve_input)
                .unwrap();
            let edf_price: f64 = placed.iter().map(|request| request.unit_cost).sum();
            let windows: Vec<(i32, i32)> = deadlines.iter().map(|d| (0, *d)).collect();
            let optimum = brute_force_minimum_price(
                &windows,
                &forecast,
                &solve_input.capacity_tiers,
                &solve_input.baseline_slot_counts,
            );

            assert!(
                (edf_price - optimum).abs() < 1e-9,
                "case {case}: EDF {edf_price} vs optimum {optimum}"
            );
        }
    }

    /// The limit of the previous guarantee: when a request only becomes
    /// available later than another one starts, the windows interleave and the
    /// one-at-a-time placement can be beaten. Slot prices 1.2, 1.0, 2.0; the
    /// second position of a slot is three times dearer. EDF puts r1 in slot 1
    /// (1.0) and is then pushed to slot 2 for r2 (2.0): total 3.0, while r1 in
    /// slot 0 (1.2) and r2 in slot 1 (1.0) would cost 2.2.
    #[test]
    fn edf_placement_can_be_beaten_when_windows_interleave() {
        let mut solve_input = input(
            vec![request(1, 0, 1), request(2, 1, 2)],
            vec![1.2, 1.0, 2.0],
            vec![flavour("Only", 0.0, 1.0)],
        );
        solve_input.capacity_tiers = vec![
            CapacityTier {
                max_requests: Some(1),
                multiplier: 1.0,
            },
            CapacityTier {
                max_requests: None,
                multiplier: 3.0,
            },
        ];

        let placed = TwoFAlgorithm::new(TwoFMode::Online)
            .place_requests(&scope(3), &solve_input)
            .unwrap();
        let slots: Vec<(u64, i32)> = placed.iter().map(|p| (p.request_id, p.slot)).collect();
        let price: f64 = placed.iter().map(|p| p.unit_cost).sum();

        assert_eq!(slots, vec![(1, 1), (2, 2)]);
        assert!((price - 3.0).abs() < 1e-9);
        let optimum = brute_force_minimum_price(
            &[(0, 1), (1, 2)],
            &[1.2, 1.0, 2.0],
            &solve_input.capacity_tiers,
            &HashMap::new(),
        );
        assert!((optimum - 2.2).abs() < 1e-9);
    }

    #[test]
    fn stage_two_supports_any_profile_flavour_count_and_zero_distribution_counts() {
        let solve_input = input(
            vec![request(1, 0, 0)],
            vec![1.0],
            vec![
                flavour("Quick", 5.0, 1.0),
                flavour("Precise", 0.0, 5.0),
                flavour("Balanced", 2.0, 3.0),
                flavour("Other", 3.0, 2.0),
            ],
        );

        let proposal = solve(TwoFMode::Online, &solve_input).unwrap();

        assert_eq!(proposal.placements[0].flavour_name, "Quick");
    }

    #[test]
    fn online_distribution_uses_current_window_aggregate() {
        let mut solve_input = input(
            vec![request(1, 0, 0)],
            vec![1.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 3.9;
        solve_input.qos.error_window.baseline_err = ErrorTotals {
            sum: 3.0,
            count: 1.0,
        };

        let proposal = solve(TwoFMode::Online, &solve_input).unwrap();

        assert_eq!(proposal.placements[0].flavour_name, "Accurate");
    }

    #[test]
    fn online_distribution_respects_hard_global_budget_before_it_is_exceeded() {
        let mut solve_input = input(
            vec![request(1, 0, 0)],
            vec![1.0],
            vec![
                flavour("Accurate", 0.0, 60.0),
                flavour("Balanced", 2.5, 30.0),
                flavour("Fast", 5.0, 10.0),
            ],
        );
        solve_input.qos.max_average_error = 4.0;
        solve_input.qos.cumulative_error_hard_limit = true;
        solve_input.qos.cumulative_err = ErrorTotals {
            sum: 399.5,
            count: 100.0,
        };
        solve_input.qos.error_window.baseline_err = ErrorTotals {
            sum: 0.0,
            count: 1.0,
        };

        let proposal = solve(TwoFMode::Online, &solve_input).unwrap();

        assert_eq!(proposal.placements[0].flavour_name, "Balanced");
    }

    #[test]
    fn coloring_matches_the_shortest_flavour_to_the_highest_cost_placement() {
        let mut solve_input = input(
            vec![request(2, 1, 1), request(1, 0, 0)],
            vec![10.0, 1.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 2.5;

        let proposal = solve(TwoFMode::Online, &solve_input).unwrap();

        assert_eq!(
            proposal
                .placements
                .iter()
                .map(|placement| (
                    placement.req_id,
                    placement.scheduled_slot,
                    placement.flavour_name.as_str()
                ))
                .collect::<Vec<_>>(),
            vec![(1, 0, "Fast"), (2, 1, "Accurate")]
        );
    }

    #[test]
    fn online_minimum_coloring_matches_exhaustive_multiset_permutations() {
        let solve_input = input(
            (0..4)
                .map(|id| request(id + 1, id as i32, id as i32))
                .collect(),
            vec![9.0, 4.0, 4.0, 1.0],
            vec![
                flavour("Long", 0.0, 10.0),
                flavour("Medium", 1.0, 4.0),
                flavour("Short", 2.0, 1.0),
            ],
        );
        let placed = vec![
            super::PlacedRequest {
                request_id: 1,
                slot: 0,
                late: false,
                unit_cost: 9.0,
            },
            super::PlacedRequest {
                request_id: 2,
                slot: 1,
                late: false,
                unit_cost: 4.0,
            },
            super::PlacedRequest {
                request_id: 3,
                slot: 2,
                late: false,
                unit_cost: 4.0,
            },
            super::PlacedRequest {
                request_id: 4,
                slot: 3,
                late: false,
                unit_cost: 1.0,
            },
        ];
        let distribution = FlavourDistribution {
            counts: vec![1, 1, 2],
        };

        let (flavour_indices, matched_cost) =
            minimum_cost_colouring(&distribution, &placed, &solve_input.qos.flavours).unwrap();
        let mut brute_force_cost = f64::INFINITY;
        enumerate_colourings(
            0,
            &placed,
            &solve_input.qos.flavours,
            &solve_input,
            &mut distribution.counts.clone(),
            &mut HashMap::new(),
            &mut Vec::with_capacity(placed.len()),
            0.0,
            &mut |_, cost| {
                brute_force_cost = brute_force_cost.min(cost);
                Ok(())
            },
        )
        .unwrap();

        assert_eq!(matched_cost, brute_force_cost);
        assert_eq!(matched_cost, 39.0);
        assert_eq!(
            flavour_indices
                .iter()
                .map(|index| solve_input.qos.flavours[*index].duration)
                .collect::<Vec<_>>(),
            vec![1.0, 4.0, 1.0, 10.0]
        );
    }

    #[test]
    fn offline_greedy_uses_global_limit_and_ignores_window_history() {
        let mut solve_input = input(
            vec![request(1, 0, 0)],
            vec![1.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 5.0;
        solve_input.qos.error_window.future_slots = 0;
        solve_input.qos.error_window.baseline_err = ErrorTotals {
            sum: 100.0,
            count: 1.0,
        };
        solve_input.qos.cumulative_error_hard_limit = true;

        let proposal = solve(TwoFMode::Offline, &solve_input).unwrap();

        assert_eq!(proposal.placements[0].flavour_name, "Fast");
    }

    #[test]
    fn offline_greedy_uses_error_budget_on_the_highest_cost_request() {
        let mut solve_input = input(
            vec![request(1, 0, 0), request(2, 1, 1)],
            vec![1.0, 10.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 2.5;
        solve_input.qos.cumulative_error_hard_limit = true;
        let algorithm = TwoFAlgorithm::new(TwoFMode::Offline);
        let placed = algorithm.place_requests(&scope(2), &solve_input).unwrap();

        let placements = offline_greedy_colouring(&solve_input, &placed)
            .unwrap()
            .unwrap();

        assert_eq!(
            placements
                .iter()
                .map(|placement| (placement.scheduled_slot, placement.flavour_name.as_str()))
                .collect::<Vec<_>>(),
            vec![(0, "Accurate"), (1, "Fast")]
        );
        let total_cost = placements
            .iter()
            .map(|placement| {
                let duration = match placement.flavour_name.as_str() {
                    "Accurate" => 10.0,
                    "Fast" => 1.0,
                    other => panic!("unexpected flavour {other}"),
                };
                solve_input.carbon_forecast[placement.scheduled_slot as usize] * duration
            })
            .sum::<f64>();
        assert_eq!(total_cost, 20.0);
    }

    #[test]
    fn offline_greedy_scales_with_thousands_of_requests_per_slot() {
        let total_slots = 72;
        let requests_per_slot = 2_000;
        let flavours = vec![
            flavour("Accurate", 0.0, 60.0),
            flavour("Balanced", 2.5, 30.0),
            flavour("Fast", 5.0, 10.0),
        ];
        let mut solve_input = input(
            (0..total_slots)
                .map(|slot| request(slot as u64, slot as i32, slot as i32))
                .collect(),
            vec![1.0; total_slots],
            flavours,
        );
        solve_input.qos.max_average_error = 4.0;
        solve_input.qos.cumulative_error_hard_limit = true;

        let placed: Vec<_> = (0..total_slots)
            .flat_map(|slot| {
                (0..requests_per_slot).map(move |position| super::PlacedRequest {
                    request_id: (slot * requests_per_slot + position + 1) as u64,
                    slot: slot as i32,
                    late: false,
                    unit_cost: match position {
                        0..=499 => 1.0,
                        500..=999 => 1.5,
                        1000..=1499 => 2.0,
                        _ => 5.0,
                    },
                })
            })
            .collect();

        let placements = offline_greedy_colouring(&solve_input, &placed)
            .unwrap()
            .unwrap();

        assert_eq!(placements.len(), total_slots * requests_per_slot);
        let total_error = placements
            .iter()
            .map(|placement| {
                solve_input
                    .qos
                    .flavours
                    .iter()
                    .find(|flavour| flavour.name == placement.flavour_name)
                    .unwrap()
                    .error
            })
            .sum::<f64>();
        assert!(total_error / placements.len() as f64 <= solve_input.qos.max_average_error);
    }

    #[test]
    fn no_admissible_flavour_distribution_uses_marked_minimum_error_fallback() {
        let mut solve_input = input(
            vec![request(1, 0, 0)],
            vec![1.0, 1.0],
            vec![flavour("Fast", 5.0, 1.0), flavour("Accurate", 8.0, 2.0)],
        );
        solve_input.current_slot = 1;
        solve_input.qos.max_average_error = 1.0;
        solve_input.qos.cumulative_error_hard_limit = true;

        let proposal = solve(TwoFMode::Online, &solve_input).unwrap();

        assert_eq!(proposal.placements.len(), 1);
        assert_eq!(proposal.placements[0].flavour_name, "Fast");
        assert_eq!(proposal.placements[0].scheduled_slot, 1);
        assert!(proposal.placements[0].late);
        assert_eq!(
            proposal.placements[0].origin,
            crate::engine::solver::PlacementOrigin::InfeasibilityFallback
        );
    }

    #[test]
    fn offline_global_infeasibility_uses_marked_minimum_error_fallback() {
        let mut solve_input = input(
            vec![request(1, 0, 0)],
            vec![1.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 3.0;
        solve_input.qos.cumulative_error_hard_limit = true;
        solve_input.qos.cumulative_err = ErrorTotals {
            sum: 10.0,
            count: 1.0,
        };

        let proposal = solve(TwoFMode::Offline, &solve_input).unwrap();

        assert_eq!(proposal.placements.len(), 1);
        assert_eq!(proposal.placements[0].flavour_name, "Accurate");
        assert_eq!(
            proposal.placements[0].origin,
            crate::engine::solver::PlacementOrigin::InfeasibilityFallback
        );
    }
}
