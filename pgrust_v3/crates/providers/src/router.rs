use std::collections::HashMap;
use std::time::{Duration, Instant};

use domain::security::{redact_secrets, validate_outbound_url};
use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RoleTier {
    Economical,
    Balanced,
    HighReasoning,
    Reviewer,
    Speech,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderErrorClass {
    Quota,
    Authentication,
    Configuration,
    Transient,
    InvalidResponse,
}

impl ProviderErrorClass {
    pub fn cooldown(self) -> Duration {
        match self {
            Self::Quota => Duration::from_secs(1800),
            Self::Authentication | Self::Configuration => Duration::from_secs(3600),
            Self::Transient => Duration::from_secs(45),
            Self::InvalidResponse => Duration::from_secs(10),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TierConfig {
    pub tier_id: String,
    pub role_tier: RoleTier,
    pub base_url: String,
    pub model_id: String,
    /// Name of env var holding API key (never serialized or logged in plaintext).
    #[serde(default)]
    pub secret_env: String,
    /// Direct test-only token (redacted from Debug/errors).
    #[serde(skip_serializing, default)]
    pub inline_secret: Option<String>,
    pub timeout_ms: u64,
    pub priority: i32,
    pub enabled: bool,
    pub allow_loopback: bool,
}

impl TierConfig {
    pub fn validate(&self) -> Result<(), RouterError> {
        validate_outbound_url(&self.base_url, self.allow_loopback)
            .map_err(|e| RouterError::InvalidConfig(e.to_string()))?;
        if self.model_id.trim().is_empty() {
            return Err(RouterError::InvalidConfig(
                "model_id cannot be empty".into(),
            ));
        }
        Ok(())
    }

    pub fn resolve_secret(&self) -> Option<String> {
        if let Some(ref s) = self.inline_secret {
            if !s.is_empty() {
                return Some(s.clone());
            }
        }
        if !self.secret_env.is_empty() {
            if let Ok(val) = std::env::var(&self.secret_env) {
                if !val.is_empty() {
                    return Some(val);
                }
            }
        }
        None
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TierAttempt {
    pub tier_id: String,
    pub role_tier: RoleTier,
    pub model_id: String,
    pub succeeded: bool,
    pub error_class: Option<ProviderErrorClass>,
    pub detail: Option<String>,
}

#[derive(Debug, Error)]
pub enum RouterError {
    #[error("invalid tier configuration: {0}")]
    InvalidConfig(String),
    #[error("no eligible tier available for {0:?}")]
    NoEligibleTier(RoleTier),
    #[error("provider request failed: {0}")]
    ProviderFailed(String),
}

pub struct TierRouter {
    tiers: Vec<TierConfig>,
    cooldowns: HashMap<String, Instant>,
}

impl TierRouter {
    pub fn new(mut tiers: Vec<TierConfig>) -> Result<Self, RouterError> {
        for t in &tiers {
            if t.enabled {
                t.validate()?;
            }
        }
        tiers.sort_by_key(|t| t.priority);
        Ok(Self {
            tiers,
            cooldowns: HashMap::new(),
        })
    }

    /// Selects ordered eligible tiers for `requested_role`. If `allow_failover` is false,
    /// strictly only tiers matching `requested_role` are returned (no silent downgrade).
    pub fn candidates(
        &mut self,
        requested_role: RoleTier,
        allow_failover: bool,
    ) -> Vec<TierConfig> {
        let now = Instant::now();
        self.cooldowns.retain(|_, until| *until > now);

        let mut matching: Vec<TierConfig> = self
            .tiers
            .iter()
            .filter(|t| {
                t.enabled
                    && t.role_tier == requested_role
                    && !self.cooldowns.contains_key(&t.tier_id)
            })
            .cloned()
            .collect();

        if allow_failover {
            for t in &self.tiers {
                if t.enabled
                    && t.role_tier != requested_role
                    && !self.cooldowns.contains_key(&t.tier_id)
                {
                    matching.push(t.clone());
                }
            }
        }
        matching
    }

    pub fn mark_cooldown(&mut self, tier_id: &str, class: ProviderErrorClass) {
        self.cooldowns
            .insert(tier_id.to_string(), Instant::now() + class.cooldown());
    }

    pub fn redact_error(&self, msg: &str) -> String {
        let mut out = redact_secrets(msg);
        for t in &self.tiers {
            if let Some(secret) = t.resolve_secret() {
                if !secret.is_empty() {
                    out = out.replace(&secret, "[REDACTED]");
                }
            }
        }
        out
    }
}
