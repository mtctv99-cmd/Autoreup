use domain::security::{validate_outbound_url, validate_relative_storage_key};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use thiserror::Error;
use url::Url;

#[derive(Debug, Error)]
pub enum SourceError {
    #[error("invalid source input: {0}")]
    Invalid(String),
    #[error("forbidden or protected source policy: {0}")]
    PolicyDenied(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SourceProvider {
    Local,
    Bilibili,
    Iqiyi,
    Youtube,
    Other,
}

impl SourceProvider {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Local => "local",
            Self::Bilibili => "bilibili",
            Self::Iqiyi => "iqiyi",
            Self::Youtube => "youtube",
            Self::Other => "other",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AccessScope {
    AuthorizedLocal,
    PublicMetadata,
    PublicMedia,
}

impl AccessScope {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::AuthorizedLocal => "authorized_local",
            Self::PublicMetadata => "public_metadata",
            Self::PublicMedia => "public_media",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SourceDescriptor {
    pub source_id: String,
    pub provider: SourceProvider,
    pub canonical_url: String,
    pub external_id: String,
    pub part_number: Option<u32>,
    pub access_scope: AccessScope,
}

fn stable_source_id(provider: SourceProvider, canonical: &str) -> String {
    let mut h = Sha256::new();
    h.update(provider.as_str().as_bytes());
    h.update(b":");
    h.update(canonical.as_bytes());
    let hex_str = hex::encode(h.finalize());
    format!("src_{}_{}", provider.as_str(), &hex_str[..24])
}

fn extract_bv(text: &str) -> Option<String> {
    let bytes = text.as_bytes();
    for i in 0..bytes.len() {
        if i + 12 <= bytes.len() && &bytes[i..i + 2] == b"BV" {
            let candidate = &text[i..i + 12];
            if candidate[2..].chars().all(|c| c.is_ascii_alphanumeric()) {
                return Some(candidate.to_string());
            }
        }
    }
    None
}

/// Classifies and validates an intake URL or authorized local relative MP4 path.
/// Enforces SSRF guards on URLs and DRM/paywall policy on protected providers (e.g. iQIYI).
pub fn classify_source(input: &str) -> Result<SourceDescriptor, SourceError> {
    let trimmed = input.trim();
    if trimmed.is_empty() || trimmed.len() > 1024 {
        return Err(SourceError::Invalid(
            "source input must be 1..=1024 chars".into(),
        ));
    }

    // Direct BV ID shorthand (e.g. BV1xx411c7mD)
    if trimmed.starts_with("BV")
        && trimmed.len() == 12
        && trimmed[2..].chars().all(|c| c.is_ascii_alphanumeric())
    {
        let canonical = format!("https://www.bilibili.com/video/{trimmed}");
        return Ok(SourceDescriptor {
            source_id: stable_source_id(SourceProvider::Bilibili, &canonical),
            provider: SourceProvider::Bilibili,
            canonical_url: canonical,
            external_id: trimmed.to_string(),
            part_number: None,
            access_scope: AccessScope::PublicMedia,
        });
    }

    if trimmed.contains("://") {
        validate_outbound_url(trimmed, false).map_err(|e| SourceError::Invalid(e.to_string()))?;
        let parsed = Url::parse(trimmed).map_err(|e| SourceError::Invalid(e.to_string()))?;
        let host = parsed.host_str().unwrap_or("").to_ascii_lowercase();

        if host.ends_with("bilibili.com") || host == "b23.tv" {
            let bv = extract_bv(trimmed)
                .ok_or_else(|| SourceError::Invalid("missing Bilibili BV id".into()))?;
            let part = parsed
                .query_pairs()
                .find(|(k, _)| k == "p")
                .and_then(|(_, v)| v.parse::<u32>().ok())
                .filter(|&p| p > 0);
            let canonical = match part {
                Some(p) if p > 1 => format!("https://www.bilibili.com/video/{bv}?p={p}"),
                _ => format!("https://www.bilibili.com/video/{bv}"),
            };
            return Ok(SourceDescriptor {
                source_id: stable_source_id(SourceProvider::Bilibili, &canonical),
                provider: SourceProvider::Bilibili,
                canonical_url: canonical,
                external_id: bv,
                part_number: part,
                access_scope: AccessScope::PublicMedia,
            });
        }

        if host.ends_with("iqiyi.com") || host.ends_with("iq.com") {
            let canonical = format!("{}://{}{}", parsed.scheme(), host, parsed.path());
            return Ok(SourceDescriptor {
                source_id: stable_source_id(SourceProvider::Iqiyi, &canonical),
                provider: SourceProvider::Iqiyi,
                canonical_url: canonical,
                external_id: parsed.path().trim_matches('/').to_string(),
                part_number: None,
                access_scope: AccessScope::PublicMetadata,
            });
        }

        if host.ends_with("hongguoduanju.com") {
            return Err(SourceError::PolicyDenied(
                "DRM-protected source unsupported for automated media download".into(),
            ));
        }

        let provider = if host.ends_with("youtube.com") || host == "youtu.be" {
            SourceProvider::Youtube
        } else {
            SourceProvider::Other
        };
        return Ok(SourceDescriptor {
            source_id: stable_source_id(provider, parsed.as_str()),
            provider,
            canonical_url: parsed.to_string(),
            external_id: parsed.path().trim_matches('/').to_string(),
            part_number: None,
            access_scope: AccessScope::PublicMedia,
        });
    }

    // Portable relative local path (e.g., episode_01.mp4 or dramas/ep1.mp4)
    validate_relative_storage_key(trimmed).map_err(|e| SourceError::Invalid(e.to_string()))?;
    if !trimmed.rsplit_once('.').is_some_and(|(_, ext)| {
        matches!(
            ext.to_ascii_lowercase().as_str(),
            "mp4" | "mkv" | "mov" | "webm"
        )
    }) {
        return Err(SourceError::Invalid(
            "local source must be a supported video file (.mp4/.mkv/.mov/.webm)".into(),
        ));
    }
    Ok(SourceDescriptor {
        source_id: stable_source_id(SourceProvider::Local, trimmed),
        provider: SourceProvider::Local,
        canonical_url: trimmed.to_string(),
        external_id: trimmed.to_string(),
        part_number: None,
        access_scope: AccessScope::AuthorizedLocal,
    })
}
