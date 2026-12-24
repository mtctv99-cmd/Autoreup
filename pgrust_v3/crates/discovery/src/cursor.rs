use std::collections::HashSet;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DiscoveredEpisode {
    pub external_episode_id: String,
    pub episode_number: Option<i32>,
    pub title: String,
    pub episode_url: String,
    pub subtitle_policy: String,
    #[serde(default)]
    pub duration_ms: Option<u64>,
}

/// Parses episode selection syntax like `"1-3,5,8-10"` into sorted unique episode numbers.
/// Returns `None` for `"all"` or empty filter.
pub fn parse_episode_range(spec: &str) -> Option<Vec<i32>> {
    let trimmed = spec.trim();
    if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("all") {
        return None;
    }
    let mut set = std::collections::BTreeSet::new();
    for part in trimmed.split(',') {
        let p = part.trim();
        if p.is_empty() {
            continue;
        }
        if let Some((a, b)) = p.split_once('-') {
            if let (Ok(lo), Ok(hi)) = (a.trim().parse::<i32>(), b.trim().parse::<i32>()) {
                if lo > 0 && hi >= lo && (hi - lo) <= 500 {
                    for n in lo..=hi {
                        set.insert(n);
                    }
                }
            }
        } else if let Ok(n) = p.parse::<i32>() {
            if n > 0 {
                set.insert(n);
            }
        }
    }
    Some(set.into_iter().collect())
}

/// Filters unseen episodes against previously recorded `(external_episode_id, subtitle_policy)` keys,
/// enforcing episode range if provided (`T13`).
pub fn filter_unseen_episodes(
    candidates: &[DiscoveredEpisode],
    seen_keys: &HashSet<(String, String)>,
    allowed_episodes: Option<&[i32]>,
) -> Vec<DiscoveredEpisode> {
    let mut batch_seen = HashSet::new();
    let mut out = Vec::new();
    for ep in candidates {
        if let Some(allowed) = allowed_episodes {
            let Some(num) = ep.episode_number else {
                continue;
            };
            if !allowed.contains(&num) {
                continue;
            }
        }
        let key = (ep.external_episode_id.clone(), ep.subtitle_policy.clone());
        if seen_keys.contains(&key) || !batch_seen.insert(key) {
            continue;
        }
        out.push(ep.clone());
    }
    out
}

pub fn compute_drip_due_epoch_secs(last_scanned_secs: i64, drip_interval_secs: i32) -> i64 {
    last_scanned_secs.saturating_add(i64::from(drip_interval_secs.max(10)))
}
