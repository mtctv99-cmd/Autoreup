use crate::ProviderErrorClass;
use std::time::SystemTime;

#[derive(Debug, thiserror::Error)]
#[error("{class:?}: {message}")]
pub struct ProviderFailure {
    pub class: ProviderErrorClass,
    pub message: String,
    pub retry_after_ms: Option<u64>,
}

impl From<(ProviderErrorClass, String)> for ProviderFailure {
    fn from((class, message): (ProviderErrorClass, String)) -> Self {
        Self {
            class,
            message,
            retry_after_ms: None,
        }
    }
}

impl ProviderFailure {
    pub(crate) fn rate_limit(resp: &reqwest::Response, prefix: &str) -> Option<Self> {
        let status = resp.status().as_u16();
        if !matches!(status, 402 | 429 | 503) {
            return None;
        }
        let retry_after_ms = resp
            .headers()
            .get(reqwest::header::RETRY_AFTER)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| parse(v.trim(), SystemTime::now()));
        if status == 503 && retry_after_ms.is_none() {
            return None;
        }
        Some(Self {
            class: ProviderErrorClass::Quota,
            message: format!("{prefix}HTTP {status}"),
            retry_after_ms,
        })
    }

    #[cfg(test)]
    pub(crate) fn contains(&self, text: &str) -> bool {
        self.message.contains(text)
    }
}

fn parse(value: &str, now: SystemTime) -> Option<u64> {
    let digits = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    let (whole, fraction) = value.split_once('.').unwrap_or((value, "0"));
    let ms = if digits(whole) && digits(fraction) {
        let seconds = whole.parse::<u64>().ok()?;
        let mut ms = seconds.saturating_mul(1000);
        for (b, weight) in fraction.bytes().zip([100, 10, 1]) {
            ms = ms.saturating_add(u64::from(b - b'0') * weight);
        }
        ms.saturating_add(u64::from(fraction.bytes().skip(3).any(|b| b != b'0')))
    } else {
        httpdate::parse_http_date(value)
            .ok()?
            .duration_since(now)
            .unwrap_or_default()
            .as_nanos()
            .div_ceil(1_000_000)
            .min(300_000) as u64
    };
    Some(ms.clamp(1000, 300_000))
}

#[test]
fn retry_after_formats() {
    let now = SystemTime::UNIX_EPOCH;
    for (raw, expected) in [
        ("0", 1000),
        ("1.2341", 1235),
        ("12.5", 12500),
        ("18446744073709551615", 300000),
        ("Thu, 01 Jan 1970 00:01:00 GMT", 60000),
    ] {
        assert_eq!(parse(raw, now), Some(expected));
    }
    for raw in [
        "",
        "-1",
        "1.",
        "NaN",
        "1e2",
        "18446744073709551616",
        "invalid",
    ] {
        assert_eq!(parse(raw, now), None);
    }
}
