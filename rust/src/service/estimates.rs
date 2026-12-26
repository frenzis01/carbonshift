//! Online learning of flavour duration and error estimates.
//!
//! A profile's registered estimates come from a calibration run that may not
//! match the deployment (other hardware, load or inputs). When learning is
//! enabled, every executor measurement pulls the estimate towards reality:
//!
//! `estimate = (prior × n0 + Σ measurements) / (n0 + k)`
//!
//! where `n0` is the number of calibration samples behind the registered prior
//! and `k` the number of measurements seen since. Registered profiles stay
//! immutable; learned values are only used to plan and price later batches.
//! The error threshold is not recomputed.

use std::collections::{BTreeMap, HashMap};
use std::sync::Mutex;

use serde::Serialize;

use crate::engine::qos::{QosProfile, QosProfileId};
use crate::engine::types::Flavour;

/// Prior weight for flavours registered without a calibration sample count.
const DEFAULT_PRIOR_SAMPLES: u64 = 100;

#[derive(Debug, Default, Clone, Copy)]
struct Measurements {
    sum: f64,
    count: u64,
}

impl Measurements {
    fn add(&mut self, value: Option<f64>) {
        if let Some(value) = value.filter(|value| value.is_finite() && *value >= 0.0) {
            self.sum += value;
            self.count += 1;
        }
    }

    fn blend(&self, prior: f64, prior_samples: u64) -> f64 {
        let weight = prior_samples.max(1) as f64;
        (prior * weight + self.sum) / (weight + self.count as f64)
    }
}

#[derive(Debug, Default)]
struct ProfileState {
    prior_samples: HashMap<String, u64>,
    duration: HashMap<String, Measurements>,
    error: HashMap<String, Measurements>,
    learned: Vec<LearnedFlavour>,
}

/// Current estimate of one flavour and the number of measurements behind it.
#[derive(Debug, Clone, Serialize)]
pub struct LearnedFlavour {
    pub name: String,
    pub error: f64,
    pub duration_sec: f64,
    pub error_samples: u64,
    pub duration_samples: u64,
}

#[derive(Debug, Default)]
pub struct EstimateLearner {
    profiles: Mutex<HashMap<QosProfileId, ProfileState>>,
}

impl EstimateLearner {
    /// Record how many calibration samples back each registered estimate.
    pub fn set_prior_samples(&self, profile_id: QosProfileId, samples: HashMap<String, u64>) {
        let mut profiles = self.profiles.lock().unwrap();
        profiles.entry(profile_id).or_default().prior_samples = samples;
    }

    /// Add one execution of `flavour` and return the profile's updated set.
    ///
    /// `baseline_duration_sec` is the executor's shadow run of the most
    /// accurate flavour. It keeps that estimate current even when the solver
    /// rarely selects it, so the flavours are not compared on unequal footing.
    pub fn observe(
        &self,
        profile: &QosProfile,
        flavour: &str,
        duration_sec: Option<f64>,
        error: Option<f64>,
        baseline_duration_sec: Option<f64>,
    ) -> Vec<Flavour> {
        let mut profiles = self.profiles.lock().unwrap();
        let state = profiles.entry(profile.profile_id.clone()).or_default();
        state
            .duration
            .entry(flavour.to_string())
            .or_default()
            .add(duration_sec);
        state
            .error
            .entry(flavour.to_string())
            .or_default()
            .add(error);
        let accurate = profile
            .flavours
            .iter()
            .min_by(|a, b| a.error.total_cmp(&b.error));
        if let Some(accurate) = accurate.filter(|accurate| accurate.name != flavour) {
            state
                .duration
                .entry(accurate.name.clone())
                .or_default()
                .add(baseline_duration_sec);
        }

        state.learned = profile
            .flavours
            .iter()
            .map(|prior| {
                let samples = state
                    .prior_samples
                    .get(&prior.name)
                    .copied()
                    .unwrap_or(DEFAULT_PRIOR_SAMPLES);
                let duration = state.duration.get(&prior.name).copied().unwrap_or_default();
                let error = state.error.get(&prior.name).copied().unwrap_or_default();
                LearnedFlavour {
                    name: prior.name.clone(),
                    error: error.blend(prior.error, samples),
                    duration_sec: duration.blend(prior.duration, samples),
                    error_samples: error.count,
                    duration_samples: duration.count,
                }
            })
            .collect();
        state
            .learned
            .iter()
            .map(|learned| Flavour {
                name: learned.name.clone(),
                error: learned.error,
                duration: learned.duration_sec,
            })
            .collect()
    }

    /// Learned values of every profile that has at least one measurement.
    pub fn snapshot(&self) -> BTreeMap<String, Vec<LearnedFlavour>> {
        self.profiles
            .lock()
            .unwrap()
            .iter()
            .filter(|(_, state)| !state.learned.is_empty())
            .map(|(profile_id, state)| (profile_id.to_string(), state.learned.clone()))
            .collect()
    }
}
