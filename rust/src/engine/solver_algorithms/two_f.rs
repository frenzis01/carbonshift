//! Three-stage flavour allocation after an EDF carbon-aware slot placement.
//!
//! 2F separates slot selection from flavour selection: the first pass commits
//! each request to its cheapest legal slot using only carbon intensity and
//! the next capacity-tier position. Online 2F then searches aggregate flavour
//! distributions and uses exact cost matching; offline 2F greedily colors
//! high-cost requests while reserving enough minimum-error capacity for the
//! global error limit.

use std::cmp::Ordering;
#[cfg(test)]
use std::collections::HashMap;
use std::collections::VecDeque;

use crate::engine::solver::{
    CommitReport, ProposedPlacement, SolveInput, SolverAlgorithm, SolverError, SolverProposal,
    SolverScope,
};
use crate::engine::types::{Flavour, get_capacity_multiplier};

use super::shared::{get_fallback_flav, request_slot_bounds, validate_solve_input};

const ONLINE_DISTRIBUTION_CACHE_CAPACITY: usize = 2_000;

#[cfg(test)]
use super::shared::get_slot_cost;

/// Selects the distinct flavour-allocation contract used after slots are fixed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TwoFMode {
    /// The live scheduler checks one batch-aggregate window and can use exact
    /// distribution dominance plus rearrangement matching.
    Online,
    /// Nshift applies the global error limit without per-slot window checks.
    Offline,
}

/// Implements the three-stage 2F strategy with separate online/offline
/// colouring backends and optional online dominance pruning.
///
/// The legal Rust type name is `TwoFAlgorithm`: Rust identifiers cannot start
/// with a digit. The solver is registered as `2f` online and `offline_2f`
/// when used by nshift's whole-scenario runner.
pub struct TwoFAlgorithm {
    mode: TwoFMode,
    dominance_pruning: bool,
}

impl TwoFAlgorithm {
    /// Create a 2F runtime. Online dominance pruning does not affect Offline mode.
    pub fn new(mode: TwoFMode, dominance_pruning: bool) -> Self {
        Self {
            mode,
            dominance_pruning,
        }
    }

    /// Stage 1: fix every request's slot in EDF order, pricing the next
    /// request at each candidate slot's current global capacity position.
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

    /// Online Stage 2: enumerate aggregate colour distributions that satisfy
    /// the global and current-window budgets. A cache hit reuses the complete
    /// weak-composition set for this size and flavour count, then reapplies
    /// the current QoS limits. Oversized sets are never cached.
    fn enumerate_online_distributions(
        &self,
        snapshot: &TwoFState,
        input: &SolveInput,
        placed: &[PlacedRequest],
    ) -> Result<
        (
            Vec<FlavourDistribution>,
            Option<(usize, usize, Vec<FlavourDistribution>)>,
        ),
        SolverError,
    > {
        let flavours = &input.qos.flavours;
        let request_count = placed.len();
        if flavours.is_empty() {
            return Err(SolverError::EmptyFlavours);
        }

        if let Some(all_distributions) = snapshot.distributions_for(request_count, flavours.len()) {
            let feasible = all_distributions
                .iter()
                .filter(|distribution| {
                    let error_sum = distribution
                        .counts
                        .iter()
                        .zip(flavours)
                        .map(|(count, flavour)| *count as f64 * flavour.error)
                        .sum::<f64>();
                    self.distribution_satisfies_global_error(input, request_count, error_sum)
                        && self.distribution_satisfies_current_window(
                            input,
                            request_count,
                            error_sum,
                        )
                })
                .cloned()
                .collect();
            return Ok((feasible, None));
        }

        let mut distributions = Vec::new();
        let mut complete_set = Vec::new();
        let mut cache_complete_set = true;
        enumerate_count_vectors(
            flavours.len(),
            request_count,
            &mut Vec::with_capacity(flavours.len()),
            &mut |counts| {
                if cache_complete_set {
                    complete_set.push(FlavourDistribution {
                        counts: counts.to_vec(),
                    });
                    if complete_set.len() > ONLINE_DISTRIBUTION_CACHE_CAPACITY {
                        complete_set.clear();
                        cache_complete_set = false;
                    }
                }
                let error_sum = counts
                    .iter()
                    .zip(flavours)
                    .map(|(count, flavour)| *count as f64 * flavour.error)
                    .sum::<f64>();
                if self.distribution_satisfies_global_error(input, request_count, error_sum)
                    && self.distribution_satisfies_current_window(input, request_count, error_sum)
                {
                    distributions.push(FlavourDistribution {
                        counts: counts.to_vec(),
                    });
                }
            },
        );

        // An empty result represents QoS infeasibility, not a broken solver.
        // `solve` converts it to explicitly marked best-effort placements.
        let cached_enumeration =
            cache_complete_set.then_some((request_count, flavours.len(), complete_set));
        Ok((distributions, cached_enumeration))
    }

    fn distribution_satisfies_global_error(
        &self,
        input: &SolveInput,
        request_count: usize,
        added_error: f64,
    ) -> bool {
        if !input.qos.cumulative_error_constraint_active {
            return true;
        }
        let totals = &input.qos.cumulative_err;
        let count = totals.count + request_count as f64;
        count > 0.0 && (totals.sum + added_error) / count <= input.qos.max_average_error
    }

    fn distribution_satisfies_current_window(
        &self,
        input: &SolveInput,
        request_count: usize,
        added_error: f64,
    ) -> bool {
        // The online policy is deliberately aggregate and current-slot
        // centered: compare the existing profile snapshot for that window
        // plus the whole batch distribution. Slot-to-flavour placement is
        // independent in 2F and the contract supplies no per-request
        // reassignment of distribution counts to this window.
        let baseline = &input.qos.error_window.baseline_err;
        let count = baseline.count + request_count as f64;
        count > 0.0 && (baseline.sum + added_error) / count <= input.qos.max_average_error
    }

    /// Online Stage 3: use rearrangement matching to find the cheapest
    /// request-to-flavour mapping for each aggregate distribution.
    fn colour_online_distributions(
        &self,
        input: &SolveInput,
        placed: &[PlacedRequest],
        distributions: &[FlavourDistribution],
    ) -> Result<Option<Vec<ProposedPlacement>>, SolverError> {
        let flavours = &input.qos.flavours;
        let costs = DistributionCostProfile::new(placed, flavours)?;
        let mut scored = Vec::with_capacity(distributions.len());
        for (index, distribution) in distributions.iter().enumerate() {
            let cost = costs.cost_for_distribution(distribution, flavours)?;
            scored.push((cost, index));
        }
        scored.sort_by(|(left_cost, left_index), (right_cost, right_index)| {
            left_cost.total_cmp(right_cost).then_with(|| {
                distributions[*left_index]
                    .counts
                    .cmp(&distributions[*right_index].counts)
            })
        });
        if scored.is_empty() {
            return Ok(None);
        }
        let selected_distribution = &distributions[scored[0].1];
        let (flavour_indices, _) = minimum_cost_colouring(selected_distribution, placed, flavours)?;

        Ok(Some(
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
                .collect(),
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

    fn solve_online(
        &self,
        snapshot: &TwoFState,
        input: &SolveInput,
        placed: &[PlacedRequest],
    ) -> Result<
        (
            Vec<ProposedPlacement>,
            Option<(usize, usize, Vec<FlavourDistribution>)>,
        ),
        SolverError,
    > {
        let (mut distributions, enumerated_distributions) =
            self.enumerate_online_distributions(snapshot, input, placed)?;
        if distributions.is_empty() {
            return Ok((
                self.infeasibility_fallback_placements(input, placed)?,
                enumerated_distributions,
            ));
        }

        // Online dominance is exact for aggregate feasibility: each
        // distribution's minimum carbon cost is obtained by rearrangement.
        if self.dominance_pruning {
            distributions =
                prune_online_dominated_distributions(distributions, placed, &input.qos.flavours)?;
        }
        match self.colour_online_distributions(input, placed, &distributions)? {
            Some(placements) => Ok((placements, enumerated_distributions)),
            None => Ok((
                self.infeasibility_fallback_placements(input, placed)?,
                enumerated_distributions,
            )),
        }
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
    type State = TwoFState;
    type Delta = TwoFDelta;

    fn initial_state(&self, _scope: &SolverScope) -> Self::State {
        TwoFState::default()
    }

    fn solve(
        &self,
        snapshot: &Self::State,
        scope: &SolverScope,
        input: &SolveInput,
    ) -> Result<(SolverProposal, Self::Delta), SolverError> {
        if input.requests.is_empty() {
            return Ok((
                SolverProposal::default(),
                TwoFDelta {
                    enumerated_distributions: None,
                },
            ));
        }
        validate_solve_input(input, scope)?;

        let placed = self.place_requests(scope, input)?;
        let (placements, enumerated_distributions) = match self.mode {
            TwoFMode::Online => self.solve_online(snapshot, input, &placed)?,
            TwoFMode::Offline => (self.solve_offline(input, &placed)?, None),
        };
        Ok((
            SolverProposal { placements },
            TwoFDelta {
                enumerated_distributions,
            },
        ))
    }

    fn merge(&self, state: &mut Self::State, delta: Self::Delta, committed: &CommitReport) {
        // Keep only complete enumerations from proposals that actually committed.
        if !committed.assignments.is_empty()
            && let Some((batch_size, flavour_count, distributions)) = delta.enumerated_distributions
        {
            state.remember_enumeration(batch_size, flavour_count, distributions);
        };
    }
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

/// One online weak composition of the batch size over the profile's flavours.
#[derive(Debug, Clone)]
struct FlavourDistribution {
    counts: Vec<usize>,
}

/// Cache complete count-vector sets for small `(batch size, flavour count)`
/// pairs. Every cached set is exhaustive; larger sets are recomputed instead.
#[derive(Debug, Clone, Default)]
pub struct TwoFState {
    cached_distributions: VecDeque<(usize, usize, Vec<FlavourDistribution>)>,
    cached_distribution_count: usize,
}

impl TwoFState {
    fn remember_enumeration(
        &mut self,
        batch_size: usize,
        flavour_count: usize,
        distributions: Vec<FlavourDistribution>,
    ) {
        let count = distributions.len();
        if count > ONLINE_DISTRIBUTION_CACHE_CAPACITY {
            return;
        }
        self.remove_cached_size(batch_size, flavour_count);
        while self.cached_distribution_count + count > ONLINE_DISTRIBUTION_CACHE_CAPACITY {
            let Some((_, _, evicted)) = self.cached_distributions.pop_front() else {
                break;
            };
            self.cached_distribution_count -= evicted.len();
        }
        self.cached_distribution_count += count;
        self.cached_distributions
            .push_back((batch_size, flavour_count, distributions));
    }

    fn remove_cached_size(&mut self, batch_size: usize, flavour_count: usize) {
        if let Some(index) = self
            .cached_distributions
            .iter()
            .position(|(size, flavours, _)| *size == batch_size && *flavours == flavour_count)
        {
            if let Some((_, _, removed)) = self.cached_distributions.remove(index) {
                self.cached_distribution_count -= removed.len();
            }
        }
    }

    fn distributions_for(
        &self,
        batch_size: usize,
        flavour_count: usize,
    ) -> Option<&[FlavourDistribution]> {
        self.cached_distributions
            .iter()
            .find(|(size, flavours, _)| *size == batch_size && *flavours == flavour_count)
            .map(|(_, _, distributions)| distributions.as_slice())
    }
}

/// Deferred cache update applied only when its proposal commits.
pub struct TwoFDelta {
    enumerated_distributions: Option<(usize, usize, Vec<FlavourDistribution>)>,
}

/// Prefix costs let each complete distribution be scored in O(flavour count)
/// rather than repeatedly sorting and matching every request.
struct DistributionCostProfile {
    ascending_cost_prefix: Vec<f64>,
    descending_duration_order: Vec<usize>,
}

impl DistributionCostProfile {
    fn new(placed: &[PlacedRequest], flavours: &[Flavour]) -> Result<Self, SolverError> {
        let mut costs = Vec::with_capacity(placed.len());
        for request in placed {
            if !request.unit_cost.is_finite() || request.unit_cost < 0.0 {
                return Err(SolverError::Algorithm(format!(
                    "2F slot cost for request {} must be finite and non-negative",
                    request.request_id
                )));
            }
            costs.push(request.unit_cost);
        }
        costs.sort_by(f64::total_cmp);

        let mut ascending_cost_prefix = Vec::with_capacity(costs.len() + 1);
        ascending_cost_prefix.push(0.0);
        for cost in costs {
            let next = ascending_cost_prefix.last().copied().unwrap_or_default() + cost;
            if !next.is_finite() {
                return Err(SolverError::Algorithm(
                    "2F total slot cost overflowed".to_owned(),
                ));
            }
            ascending_cost_prefix.push(next);
        }

        let mut descending_duration_order: Vec<usize> = (0..flavours.len()).collect();
        descending_duration_order.sort_by(|left, right| {
            flavours[*right]
                .duration
                .total_cmp(&flavours[*left].duration)
                .then_with(|| left.cmp(right))
        });
        Ok(Self {
            ascending_cost_prefix,
            descending_duration_order,
        })
    }

    fn cost_for_distribution(
        &self,
        distribution: &FlavourDistribution,
        flavours: &[Flavour],
    ) -> Result<f64, SolverError> {
        if distribution.counts.len() != flavours.len() {
            return Err(SolverError::Algorithm(
                "2F distribution has the wrong number of flavour counts".to_owned(),
            ));
        }

        let mut request_offset = 0usize;
        let mut total_cost = 0.0;
        for flavour_index in &self.descending_duration_order {
            let count = distribution.counts[*flavour_index];
            let end = request_offset.checked_add(count).ok_or_else(|| {
                SolverError::Algorithm("2F distribution size overflowed".to_owned())
            })?;
            let Some(cost_sum) = self.ascending_cost_prefix.get(end) else {
                return Err(SolverError::Algorithm(
                    "2F distribution cost profile does not cover its request count".to_owned(),
                ));
            };
            let start_cost = self.ascending_cost_prefix[request_offset];
            total_cost += (cost_sum - start_cost) * flavours[*flavour_index].duration;
            request_offset = end;
        }

        if request_offset + 1 != self.ascending_cost_prefix.len()
            || !total_cost.is_finite()
            || total_cost < 0.0
        {
            return Err(SolverError::Algorithm(
                "2F distribution cost is invalid".to_owned(),
            ));
        }
        Ok(total_cost)
    }
}

/// Enumerate every count vector of length `flavour_count` whose entries are
/// non-negative and sum to `request_count`.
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
            &slot_counts,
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
    let check_cumulative = input.qos.cumulative_error_constraint_active && cumulative_count > 0.0;
    if check_cumulative {
        if (cumulative.sum + minimum_error * placed.len() as f64) / cumulative_count
            > input.qos.max_average_error
        {
            return Ok(None);
        }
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

    Ok(Some(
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
            .collect(),
    ))
}

/// Find the exact least-cost coloring for one online distribution.
///
/// Stage 1 fixes both each request's slot and its capacity-tier position, so
/// its cost is `unit_cost * flavour.duration`. Stage 2 has already checked
/// aggregate online QoS for this distribution; assigning those flavours to
/// requests cannot change feasibility. By the rearrangement inequality, the
/// minimum is therefore obtained by pairing ascending unit costs with
/// descending durations, without enumerating the multiset permutations.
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

/// Keep only a deterministic least-cost admissible online distribution.
///
/// Since every retained distribution has the same feasible-placement set and
/// online QoS checks depend only on the aggregate distribution, a strictly
/// cheaper distribution dominates every dearer one. Equal-cost ties keep the
/// lexicographically first count vector, avoiding deletion of the whole tie.
fn prune_online_dominated_distributions(
    distributions: Vec<FlavourDistribution>,
    placed: &[PlacedRequest],
    flavours: &[Flavour],
) -> Result<Vec<FlavourDistribution>, SolverError> {
    let cost_profile = DistributionCostProfile::new(placed, flavours)?;
    let candidate_costs: Vec<_> = distributions
        .iter()
        .map(|distribution| cost_profile.cost_for_distribution(distribution, flavours))
        .collect::<Result<_, _>>()?;
    let Some(best_index) = (0..distributions.len()).min_by(|left, right| {
        candidate_costs[*left]
            .total_cmp(&candidate_costs[*right])
            .then_with(|| {
                distributions[*left]
                    .counts
                    .cmp(&distributions[*right].counts)
            })
    }) else {
        return Ok(distributions);
    };
    Ok(vec![distributions[best_index].clone()])
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use crate::engine::qos::QosProfileId;
    use crate::engine::solver::{
        CommitReport, ErrorTotals, ErrorWindowInput, QoSProfileInput, SolveInput, SolveRequest,
        SolverAlgorithm, SolverScope,
    };
    use crate::types::{Assignment, CapacityTier, Flavour};

    use super::{
        FlavourDistribution, TwoFAlgorithm, TwoFDelta, TwoFMode, TwoFState, enumerate_colourings,
        minimum_cost_colouring, offline_greedy_colouring, prune_online_dominated_distributions,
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
        dominance_pruning: bool,
    ) -> Result<crate::engine::solver::SolverProposal, crate::engine::solver::SolverError> {
        let algorithm = TwoFAlgorithm::new(mode, dominance_pruning);
        let solver_scope = scope(input.carbon_forecast.len());
        let state = algorithm.initial_state(&solver_scope);
        let (proposal, _) = algorithm.solve(&state, &solver_scope, input)?;
        Ok(proposal)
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

        let proposal = solve(TwoFMode::Online, &solve_input, false).unwrap();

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
        let tie_proposal = solve(TwoFMode::Online, &tie_input, false).unwrap();
        assert_eq!(tie_proposal.placements[0].scheduled_slot, 0);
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

        let proposal = solve(TwoFMode::Online, &solve_input, false).unwrap();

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

        let proposal = solve(TwoFMode::Online, &solve_input, false).unwrap();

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
        solve_input.qos.cumulative_error_constraint_active = true;
        solve_input.qos.cumulative_err = ErrorTotals {
            sum: 399.5,
            count: 100.0,
        };
        solve_input.qos.error_window.baseline_err = ErrorTotals {
            sum: 0.0,
            count: 1.0,
        };

        let proposal = solve(TwoFMode::Online, &solve_input, false).unwrap();

        assert_eq!(proposal.placements[0].flavour_name, "Balanced");
    }

    #[test]
    fn exhaustive_distributions_are_cached_by_batch_size_and_rechecked() {
        let algorithm = TwoFAlgorithm::new(TwoFMode::Online, false);
        let flavours = vec![
            flavour("Accurate", 0.0, 60.0),
            flavour("Balanced", 2.5, 30.0),
            flavour("Fast", 5.0, 10.0),
        ];
        let make_input = |count| {
            input(
                (0..count).map(|id| request(id as u64 + 1, 0, 0)).collect(),
                vec![1.0],
                flavours.clone(),
            )
        };
        let make_placed = |count| {
            (0..count)
                .map(|id| super::PlacedRequest {
                    request_id: id as u64 + 1,
                    slot: 0,
                    late: false,
                    unit_cost: 1.0,
                })
                .collect::<Vec<_>>()
        };

        let input_26 = make_input(26);
        let placed_26 = make_placed(26);
        let mut state = TwoFState::default();
        let (distributions_26, cached_26) = algorithm
            .enumerate_online_distributions(&state, &input_26, &placed_26)
            .unwrap();
        assert_eq!(distributions_26.len(), 378);
        let (size, flavour_count, complete_set) = cached_26.unwrap();
        assert_eq!((size, flavour_count), (26, 3));
        assert_eq!(complete_set.len(), 378);
        state.remember_enumeration(size, flavour_count, complete_set);

        let cached_26 = state.distributions_for(26, 3).unwrap();
        assert_eq!(cached_26.len(), 378);

        let mut stricter_input_26 = make_input(26);
        stricter_input_26.qos.max_average_error = 0.0;
        let (stricter_distributions, no_update) = algorithm
            .enumerate_online_distributions(&state, &stricter_input_26, &placed_26)
            .unwrap();
        assert_eq!(
            stricter_distributions
                .iter()
                .map(|distribution| distribution.counts.as_slice())
                .collect::<Vec<_>>(),
            vec![&[26, 0, 0][..]]
        );
        assert!(no_update.is_none());

        let input_36 = make_input(36);
        let placed_36 = make_placed(36);
        let (distributions_36, cached_36) = algorithm
            .enumerate_online_distributions(&state, &input_36, &placed_36)
            .unwrap();
        assert_eq!(distributions_36.len(), 703);
        let (size, flavour_count, complete_set) = cached_36.unwrap();
        state.remember_enumeration(size, flavour_count, complete_set);
        assert_eq!(state.distributions_for(26, 3).unwrap().len(), 378);
        assert_eq!(state.distributions_for(36, 3).unwrap().len(), 703);
    }

    #[test]
    fn distribution_cache_evicts_complete_sets_within_its_memory_cap() {
        let mut state = TwoFState::default();
        state.remember_enumeration(
            26,
            3,
            vec![
                FlavourDistribution {
                    counts: vec![26, 0, 0]
                };
                378
            ],
        );
        state.remember_enumeration(
            36,
            3,
            vec![
                FlavourDistribution {
                    counts: vec![36, 0, 0]
                };
                703
            ],
        );
        assert_eq!(state.cached_distribution_count, 1_081);

        state.remember_enumeration(
            40,
            3,
            vec![
                FlavourDistribution {
                    counts: vec![40, 0, 0]
                };
                1_000
            ],
        );

        assert!(state.distributions_for(26, 3).is_none());
        assert_eq!(state.distributions_for(36, 3).unwrap().len(), 703);
        assert_eq!(state.distributions_for(40, 3).unwrap().len(), 1_000);
        assert_eq!(state.cached_distribution_count, 1_703);
    }

    #[test]
    fn distribution_cache_is_updated_only_for_committed_proposals() {
        let algorithm = TwoFAlgorithm::new(TwoFMode::Online, false);
        let mut state = algorithm.initial_state(&scope(1));
        let enumerated = vec![
            FlavourDistribution { counts: vec![1, 0] },
            FlavourDistribution { counts: vec![0, 1] },
        ];
        let delta = TwoFDelta {
            enumerated_distributions: Some((1, 2, enumerated.clone())),
        };

        algorithm.merge(&mut state, delta, &CommitReport::default());
        assert!(state.distributions_for(1, 2).is_none());

        algorithm.merge(
            &mut state,
            TwoFDelta {
                enumerated_distributions: Some((1, 2, enumerated.clone())),
            },
            &CommitReport {
                assignments: vec![Assignment::new(
                    1,
                    0,
                    "Fast".to_owned(),
                    1.0,
                    5.0,
                    1.0,
                    Some(0),
                    Some(0),
                )],
            },
        );
        assert_eq!(state.distributions_for(1, 2).unwrap().len(), 2);
    }

    #[test]
    fn dominance_pruning_does_not_collapse_the_complete_enumeration_cache() {
        let algorithm = TwoFAlgorithm::new(TwoFMode::Online, true);
        let solve_input = input(
            (0..26).map(|id| request(id + 1, 0, 0)).collect(),
            vec![1.0],
            vec![
                flavour("Accurate", 0.0, 60.0),
                flavour("Balanced", 2.5, 30.0),
                flavour("Fast", 5.0, 10.0),
            ],
        );
        let placed: Vec<_> = (0..26)
            .map(|id| super::PlacedRequest {
                request_id: id + 1,
                slot: 0,
                late: false,
                unit_cost: 1.0,
            })
            .collect();

        let (_, cached) = algorithm
            .solve_online(&TwoFState::default(), &solve_input, &placed)
            .unwrap();

        assert_eq!(
            cached.as_ref().map(|(size, count, _)| (*size, *count)),
            Some((26, 3))
        );
        assert_eq!(cached.unwrap().2.len(), 378);
    }

    #[test]
    fn dominance_pruning_does_not_change_the_selected_distribution() {
        let solve_input = input(
            (0..26).map(|id| request(id + 1, 0, 0)).collect(),
            vec![1.0],
            vec![
                flavour("Accurate", 0.0, 60.0),
                flavour("Balanced", 2.5, 30.0),
                flavour("Fast", 5.0, 10.0),
            ],
        );

        let with_pruning = solve(TwoFMode::Online, &solve_input, true).unwrap();
        let without_pruning = solve(TwoFMode::Online, &solve_input, false).unwrap();

        let selected = |proposal: &crate::engine::solver::SolverProposal| {
            proposal
                .placements
                .iter()
                .map(|placement| {
                    (
                        placement.req_id,
                        placement.scheduled_slot,
                        placement.flavour_name.clone(),
                    )
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(selected(&with_pruning), selected(&without_pruning));
    }

    #[test]
    fn coloring_matches_the_shortest_flavour_to_the_highest_cost_placement() {
        let mut solve_input = input(
            vec![request(2, 1, 1), request(1, 0, 0)],
            vec![10.0, 1.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 2.5;

        let proposal = solve(TwoFMode::Online, &solve_input, false).unwrap();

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
        solve_input.qos.cumulative_error_constraint_active = true;

        let proposal = solve(TwoFMode::Offline, &solve_input, false).unwrap();

        assert_eq!(proposal.placements[0].flavour_name, "Fast");
    }

    #[test]
    fn online_dominance_keeps_the_least_cost_admissible_distribution() {
        let distributions = vec![
            FlavourDistribution { counts: vec![1, 0] },
            FlavourDistribution { counts: vec![0, 1] },
        ];
        let placed = vec![super::PlacedRequest {
            request_id: 1,
            slot: 0,
            late: false,
            unit_cost: 2.0,
        }];
        let flavours = vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)];

        let kept = prune_online_dominated_distributions(distributions, &placed, &flavours).unwrap();

        assert_eq!(kept.len(), 1);
        assert_eq!(kept[0].counts, vec![0, 1]);
    }

    #[test]
    fn offline_greedy_uses_error_budget_on_the_highest_cost_request() {
        let mut solve_input = input(
            vec![request(1, 0, 0), request(2, 1, 1)],
            vec![1.0, 10.0],
            vec![flavour("Accurate", 0.0, 10.0), flavour("Fast", 5.0, 1.0)],
        );
        solve_input.qos.max_average_error = 2.5;
        solve_input.qos.cumulative_error_constraint_active = true;
        let algorithm = TwoFAlgorithm::new(TwoFMode::Offline, false);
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
        solve_input.qos.cumulative_error_constraint_active = true;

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
        solve_input.qos.cumulative_error_constraint_active = true;

        let proposal = solve(TwoFMode::Online, &solve_input, false).unwrap();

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
        solve_input.qos.cumulative_error_constraint_active = true;
        solve_input.qos.cumulative_err = ErrorTotals {
            sum: 10.0,
            count: 1.0,
        };

        let proposal = solve(TwoFMode::Offline, &solve_input, false).unwrap();

        assert_eq!(proposal.placements.len(), 1);
        assert_eq!(proposal.placements[0].flavour_name, "Accurate");
        assert_eq!(
            proposal.placements[0].origin,
            crate::engine::solver::PlacementOrigin::InfeasibilityFallback
        );
    }
}
