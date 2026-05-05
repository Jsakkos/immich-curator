//! AI Curator — calls the Anthropic Messages API to add compositional /
//! aesthetic judgments on top of the local AI's technical signals.
//! Two-stage flow: Stage 1 characterizes the shoot, Stage 2 evaluates
//! each phash cluster (and singletons in batches) with the Stage 1
//! summary cached as the system-prompt prefix.
//!
//! Sibling to `ai/`. The two subsystems run independently — an outage
//! in the Anthropic API never stalls local face detection.

pub mod api;
pub mod cost;
pub mod prompts;
pub mod types;
pub mod worker;

use serde::Serialize;

/// Operational status of the curator subsystem, reported back to the
/// frontend so the Library card can show "Idle / Running / Failed".
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum CuratorStatus {
    Idle,
    Running,
    Failed,
    Disabled,
}

/// The OS keychain entry that stores the user's Anthropic API key.
/// Service name is the app name; account is fixed.
pub const KEYRING_SERVICE: &str = "photosift";
pub const KEYRING_ACCOUNT: &str = "anthropic_api_key";

/// Default model string. Must match a key in `cost::prices_for_model`.
pub const DEFAULT_MODEL: &str = "claude-sonnet-4-6";

pub use worker::{spawn as spawn_worker, CuratorJob, ProgressCounters, WorkerHandle};
