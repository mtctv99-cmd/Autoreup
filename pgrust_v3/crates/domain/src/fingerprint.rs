use serde::Serialize;
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

pub const FINGERPRINT_VERSION: u32 = 1;

fn canonicalize(val: &Value) -> Value {
    match val {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = Map::new();
            for k in keys {
                out.insert(k.clone(), canonicalize(&map[k]));
            }
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(arr.iter().map(canonicalize).collect()),
        other => other.clone(),
    }
}

#[derive(Serialize)]
struct FingerprintEnvelope<'a> {
    version: u32,
    stage: &'a str,
    access_scope: &'a str,
    impl_version: &'a str,
    inputs: Value,
    config: Value,
    file_digests: &'a [String],
}

/// Computes deterministic content fingerprint (`v1:<sha256-hex>`) covering
/// inputs, effective config, access scope, implementation version, and input file digests.
pub fn content_fingerprint(
    stage: &str,
    access_scope: &str,
    impl_version: &str,
    inputs: &Value,
    config: &Value,
    file_digests: &[String],
) -> String {
    let envelope = FingerprintEnvelope {
        version: FINGERPRINT_VERSION,
        stage,
        access_scope,
        impl_version,
        inputs: canonicalize(inputs),
        config: canonicalize(config),
        file_digests,
    };
    let encoded = serde_json::to_vec(&envelope).expect("canonical fingerprint json");
    let digest = Sha256::digest(&encoded);
    format!("v{FINGERPRINT_VERSION}:{}", hex::encode(digest))
}

pub fn fingerprint_matches(stored: Option<&str>, expected: &str) -> bool {
    let prefix = format!("v{FINGERPRINT_VERSION}:");
    matches!(stored, Some(s) if s.starts_with(&prefix) && s == expected)
}
