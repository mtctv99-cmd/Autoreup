use std::net::IpAddr;

use thiserror::Error;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum SecurityError {
    #[error("invalid relative storage key: {0}")]
    InvalidStorageKey(String),
    #[error("unsafe or disallowed URL: {0}")]
    DisallowedUrl(String),
    #[error("control characters or shell injection sequence rejected")]
    UnsafeText,
}

const RESERVED_WINDOWS_STEMS: [&str; 22] = [
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8",
    "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
];

/// Validates a relative artifact/storage key (`a/b/c.ext`) against path traversal,
/// UNC/drive prefixes, NUL bytes, symlinks markers, and Windows reserved device names.
pub fn validate_relative_storage_key(key: &str) -> Result<(), SecurityError> {
    if key.is_empty()
        || key.len() > 512
        || key.starts_with('/')
        || key.starts_with('\\')
        || key.contains('\\')
        || key.contains(':')
        || key.bytes().any(|b| b < 0x20 || b == 0x7f)
    {
        return Err(SecurityError::InvalidStorageKey(key.to_string()));
    }
    for segment in key.split('/') {
        if segment.is_empty()
            || segment == "."
            || segment == ".."
            || segment.ends_with('.')
            || segment.ends_with(' ')
        {
            return Err(SecurityError::InvalidStorageKey(key.to_string()));
        }
        let stem = segment.split('.').next().unwrap_or("").to_ascii_uppercase();
        if RESERVED_WINDOWS_STEMS.contains(&stem.as_str()) {
            return Err(SecurityError::InvalidStorageKey(key.to_string()));
        }
        if !segment
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
        {
            return Err(SecurityError::InvalidStorageKey(key.to_string()));
        }
    }
    Ok(())
}

/// Validates public source/provider HTTP(S) URLs against SSRF (loopback, link-local, RFC1918,
/// ULA IPv6, embedded userinfo) unless `allow_loopback` is explicitly set for local lab adapters.
pub fn validate_outbound_url(raw: &str, allow_loopback: bool) -> Result<(), SecurityError> {
    if raw.is_empty() || raw.len() > 2048 || raw.bytes().any(|b| b < 0x20 || b == 0x7f) {
        return Err(SecurityError::DisallowedUrl(
            "control chars or length".into(),
        ));
    }
    let Some((scheme, rest)) = raw.split_once("://") else {
        return Err(SecurityError::DisallowedUrl("missing scheme".into()));
    };
    if !matches!(scheme.to_ascii_lowercase().as_str(), "http" | "https") {
        return Err(SecurityError::DisallowedUrl(
            "scheme must be http/https".into(),
        ));
    }
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err(SecurityError::DisallowedUrl(
            "userinfo/empty host forbidden".into(),
        ));
    }
    let host = if let Some(bracketed) = authority.strip_prefix('[') {
        bracketed
            .split(']')
            .next()
            .ok_or_else(|| SecurityError::DisallowedUrl("invalid ipv6 host".into()))?
    } else {
        authority.split(':').next().unwrap_or("")
    };
    if host.is_empty() {
        return Err(SecurityError::DisallowedUrl("empty host".into()));
    }
    let lower = host.to_ascii_lowercase();
    if lower == "localhost" || lower.ends_with(".local") || lower.ends_with(".internal") {
        if allow_loopback && lower == "localhost" {
            return Ok(());
        }
        return Err(SecurityError::DisallowedUrl(
            "local hostname disallowed".into(),
        ));
    }
    if let Ok(ip) = host.parse::<IpAddr>() {
        let forbidden = match ip {
            IpAddr::V4(v4) => {
                v4.is_loopback() && !allow_loopback
                    || v4.is_private()
                    || v4.is_link_local()
                    || v4.is_unspecified()
                    || v4.is_multicast()
                    || (v4.octets()[0] == 100 && (v4.octets()[1] & 0b1100_0000) == 64)
            }
            IpAddr::V6(v6) => {
                v6.is_loopback() && !allow_loopback
                    || v6.is_unspecified()
                    || v6.is_multicast()
                    || (v6.segments()[0] & 0xfe00) == 0xfc00
                    || (v6.segments()[0] & 0xffc0) == 0xfe80
            }
        };
        if forbidden {
            return Err(SecurityError::DisallowedUrl(
                "non-public IP disallowed".into(),
            ));
        }
    }
    Ok(())
}

/// Validates metadata strings (job titles, channel names, IDs) to prevent NUL/control injection.
pub fn validate_safe_metadata_text(text: &str, max_bytes: usize) -> Result<(), SecurityError> {
    if text.len() > max_bytes
        || text
            .bytes()
            .any(|b| b == 0 || (b < 0x20 && !matches!(b, b'\n' | b'\r' | b'\t')))
    {
        return Err(SecurityError::UnsafeText);
    }
    Ok(())
}

/// Redacts bearer tokens, `sk-...` keys, and common secret assignments in logs/errors.
pub fn redact_secrets(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for word in input.split_inclusive(char::is_whitespace) {
        let trimmed = word.trim_end();
        let ws = &word[trimmed.len()..];
        let lower = trimmed.to_ascii_lowercase();
        let masked = if trimmed.starts_with("sk-") && trimmed.len() >= 10 {
            Some("<REDACTED_KEY>")
        } else if lower.starts_with("bearer ") || lower == "bearer" {
            None
        } else if let Some((k, _)) = trimmed.split_once('=') {
            let lk = k.to_ascii_lowercase();
            if [
                "api_key",
                "apikey",
                "token",
                "secret",
                "password",
                "cookie",
                "authorization",
            ]
            .iter()
            .any(|s| lk.contains(s))
            {
                out.push_str(k);
                out.push_str("=<REDACTED>");
                out.push_str(ws);
                continue;
            }
            None
        } else {
            None
        };
        if let Some(m) = masked {
            out.push_str(m);
            out.push_str(ws);
        } else {
            out.push_str(word);
        }
    }
    // Redact token right after "Bearer "
    let mut final_out = String::with_capacity(out.len());
    let mut rest = out.as_str();
    while let Some(idx) = rest.to_ascii_lowercase().find("bearer ") {
        final_out.push_str(&rest[..idx + 7]);
        let after = &rest[idx + 7..];
        let end = after.find(char::is_whitespace).unwrap_or(after.len());
        if end > 0 {
            final_out.push_str("<REDACTED>");
        }
        rest = &after[end..];
    }
    final_out.push_str(rest);
    final_out
}
