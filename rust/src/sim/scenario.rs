/// Scenario loader — deserialises a pre-generated scenario JSON file.
///
/// The JSON format is produced by the Python `scenario_io.py` helper.
/// A `Scenario` bundles the carbon-intensity forecast, the pre-generated
/// request list, and the metadata that describes the generation parameters.
/// Loading a scenario lets the Rust runtime reproduce exactly the same
/// workload as a Python benchmark run.
use std::collections::HashMap;

use serde::Deserialize;

use crate::types::{CapacityTier, Request};

// ─── ScenarioMetadata ────────────────────────────────────────────────────────

/// Parameters recorded at scenario-generation time.
///
/// Fields mirror the Python `config.py` / `scenario_io.py` variables.
/// All fields present in the JSON are deserialised; unknown keys are ignored.
#[derive(Debug, Clone, Deserialize)]
pub struct ScenarioMetadata {
    pub total_slots: i32,
    pub slot_duration_seconds: f64,
    pub requests_per_slot: f64,
    pub request_rate_std_factor: f64,
    pub deadline_min_slack: i32,
    pub deadline_max_slack: i32,
    pub max_error_threshold: f64,
    pub error_window_past: i32,
    pub error_window_future: i32,
    pub error_window_past_decay_slots: i32,
    pub carbon_intensity_cycle_slots: i32,
    pub carbon_random_noise_amplitude: f64,
    /// RNG seed used for deterministic scenario-derived runtime behavior.
    pub seed: u64,
    /// Capacity tiers recorded at generation time.  When present, these
    /// override the runtime config so that benchmark replays use exactly the
    /// tiers that were in effect when the scenario was created.
    #[serde(default)]
    pub capacity_tiers: Option<Vec<CapacityTier>>,
}

// ─── ScenarioRequest ─────────────────────────────────────────────────────────

/// A single pre-generated request as stored in the JSON.
#[derive(Debug, Clone, Deserialize)]
pub struct ScenarioRequest {
    pub request_id: u64,
    pub arrival_slot: i32,
    pub deadline_slot: i32,
    #[serde(default)]
    #[allow(dead_code)]
    pub arrival_time: f64,
}

impl ScenarioRequest {
    /// Convert to the runtime `Request` type.
    pub fn to_request(&self) -> Request {
        Request::new(self.request_id, self.arrival_slot, self.deadline_slot)
    }
}

// ─── Scenario ────────────────────────────────────────────────────────────────

/// A complete scenario: forecast + requests + generation parameters.
#[derive(Debug, Clone, Deserialize)]
pub struct Scenario {
    pub metadata: ScenarioMetadata,
    pub carbon_forecast: Vec<f64>,
    pub requests: Vec<ScenarioRequest>,
}

impl Scenario {
    /// Load a scenario from a JSON file on disk.
    pub fn from_file(path: &str) -> Result<Self, Box<dyn std::error::Error>> {
        let data = std::fs::read_to_string(path)?;
        let s: Self = serde_json::from_str(&data)?;
        s.validate()?;
        Ok(s)
    }

    /// Reject scenarios that would make `requests_by_slot` index out of range.
    ///
    /// Arrivals past the horizon are still clamped into the last slot (older
    /// scenarios rely on it), but an empty horizon or a negative arrival slot
    /// is a malformed file rather than something to repair silently.
    fn validate(&self) -> Result<(), String> {
        if self.metadata.total_slots <= 0 {
            return Err(format!(
                "scenario total_slots must be positive, got {}",
                self.metadata.total_slots
            ));
        }
        if let Some(request) = self.requests.iter().find(|r| r.arrival_slot < 0) {
            return Err(format!(
                "scenario request {} has a negative arrival_slot",
                request.request_id
            ));
        }
        Ok(())
    }

    /// Group requests by `arrival_slot` into a `Vec<Vec<Request>>` indexed by slot.
    ///
    /// The returned vector has length `metadata.total_slots`; slots with no
    /// arrivals hold an empty `Vec`.
    pub fn requests_by_slot(&self) -> Vec<Vec<Request>> {
        let n = self.metadata.total_slots as usize;
        let mut by_slot: Vec<Vec<Request>> = vec![Vec::new(); n];
        for sr in &self.requests {
            let idx = (sr.arrival_slot as usize).min(n - 1);
            by_slot[idx].push(sr.to_request());
        }
        by_slot
    }

    /// Summary of requests-per-slot (for diagnostics).
    pub fn arrival_distribution(&self) -> HashMap<i32, usize> {
        let mut counts: HashMap<i32, usize> = HashMap::new();
        for sr in &self.requests {
            *counts.entry(sr.arrival_slot).or_insert(0) += 1;
        }
        counts
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scenario(total_slots: i32, arrival_slot: i32) -> Scenario {
        let json = serde_json::json!({
            "metadata": {
                "total_slots": total_slots, "slot_duration_seconds": 60.0,
                "requests_per_slot": 1.0, "request_rate_std_factor": 0.0,
                "deadline_min_slack": 0, "deadline_max_slack": 1,
                "max_error_threshold": 4.0, "error_window_past": 0,
                "error_window_future": 0, "error_window_past_decay_slots": 0,
                "carbon_intensity_cycle_slots": 2,
                "carbon_random_noise_amplitude": 0.0, "seed": 1
            },
            "carbon_forecast": [1.0],
            "requests": [{"request_id": 7, "arrival_slot": arrival_slot,
                          "deadline_slot": arrival_slot + 1, "arrival_time": 0.0}]
        });
        serde_json::from_value(json).expect("test scenario JSON matches the schema")
    }

    #[test]
    fn malformed_scenarios_are_rejected_instead_of_panicking_later() {
        assert!(scenario(4, 1).validate().is_ok());
        assert!(scenario(0, 0).validate().is_err());
        assert!(scenario(4, -1).validate().is_err());
    }

    #[test]
    fn arrivals_past_the_horizon_are_clamped_into_the_last_slot() {
        let by_slot = scenario(4, 9).requests_by_slot();
        assert_eq!(by_slot.len(), 4);
        assert_eq!(by_slot[3].len(), 1);
    }
}
