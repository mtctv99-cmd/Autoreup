use serde_json::{json, Map, Value};

const SECRET_KEYS: &[&str] = &[
    "api_key",
    "apiKey",
    "password",
    "secret",
    "token",
    "access_token",
    "refresh_token",
];

const DERIVED_SETTINGS_KEYS: &[&str] = &[
    "translation_tiers",
    "translate_tier_configs",
    "metadata_tier_configs",
    "ai_providers",
    "providers",
];

const DERIVED_WORKER_KEYS: &[&str] = &[
    "SHARED_TIER_CONFIGS",
    "TRANSLATE_TIER_CONFIGS",
    "METADATA_TIER_CONFIGS",
];

/// Drop view-only aliases injected by `hydrate_settings_view` so `config_versions`
/// stores only canonical keys (`shared_tier_configs`, `defaults`, etc.).
pub(crate) fn strip_derived_settings_keys(value: &mut Value) {
    let Some(obj) = value.as_object_mut() else {
        return;
    };
    for key in DERIVED_SETTINGS_KEYS {
        obj.remove(*key);
    }
    let remove_workers = match obj.get_mut("workers").and_then(Value::as_object_mut) {
        Some(workers) => {
            for key in DERIVED_WORKER_KEYS {
                workers.remove(*key);
            }
            workers.is_empty()
        }
        None => false,
    };
    if remove_workers {
        obj.remove("workers");
    }
}

pub(crate) fn env_lookup(name: &str) -> Option<String> {
    std::env::var(name)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

/// Remove secret-like keys recursively before persisting or returning settings.
pub(crate) fn scrub_secrets(value: &mut Value) {
    match value {
        Value::Object(map) => {
            map.retain(|key, _| !SECRET_KEYS.contains(&key.as_str()));
            for nested in map.values_mut() {
                scrub_secrets(nested);
            }
        }
        Value::Array(items) => {
            for item in items {
                scrub_secrets(item);
            }
        }
        _ => {}
    }
}

fn env_value_with<F>(env: &F, name: &str) -> Option<String>
where
    F: Fn(&str) -> Option<String>,
{
    env(name)
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

/// Resolve the env-var *name* the worker should read, never the secret value itself.
pub(crate) fn effective_secret_env_with<F>(
    secret_ref: &str,
    selector_env: &str,
    direct_env: &str,
    env: F,
) -> String
where
    F: Fn(&str) -> Option<String>,
{
    let secret_ref = secret_ref.trim();
    if !secret_ref.is_empty() && env_value_with(&env, secret_ref).is_some() {
        return secret_ref.to_string();
    }
    if let Some(selector) = env_value_with(&env, selector_env) {
        let target = selector.trim();
        if !target.is_empty() && env_value_with(&env, target).is_some() {
            return target.to_string();
        }
    }
    if env_value_with(&env, direct_env).is_some() {
        return direct_env.to_string();
    }
    secret_ref.to_string()
}

pub(crate) fn value_to_id(value: &Value) -> Option<String> {
    match value {
        Value::String(s) => {
            let trimmed = s.trim();
            (!trimmed.is_empty()).then(|| trimmed.to_string())
        }
        Value::Number(n) => Some(n.to_string()),
        _ => None,
    }
}

pub(crate) fn setting_provider_id(item: &Value) -> Option<String> {
    item.get("provider_id").and_then(value_to_id)
}

fn setting_str(item: &Value, keys: &[&str]) -> Option<String> {
    keys.iter().find_map(|key| {
        item.get(*key)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map(str::to_string)
    })
}

pub(crate) fn setting_base_url(item: &Value) -> Option<String> {
    setting_str(item, &["base_url", "url"])
}

pub(crate) fn setting_model(item: &Value) -> Option<String> {
    setting_str(item, &["model", "model_id"])
}

pub(crate) fn setting_enabled(item: &Value) -> bool {
    item.get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
}

pub(crate) fn clamp_timeout_ms(ms: i64) -> u64 {
    ms.clamp(1_000, 300_000) as u64
}

pub(crate) fn setting_timeout_ms(item: &Value, default: u64) -> u64 {
    item.get("timeout_ms")
        .and_then(|v| {
            v.as_i64()
                .or_else(|| v.as_u64().and_then(|u| i64::try_from(u).ok()))
        })
        .map(clamp_timeout_ms)
        .unwrap_or(default)
}

pub(crate) fn validate_base_url(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let parsed = reqwest::Url::parse(trimmed).ok()?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return None;
    }
    if let Some(host) = parsed.host_str() {
        if host == "169.254.169.254" || host == "metadata.google.internal" {
            return None;
        }
    }
    Some(trimmed.to_string())
}

pub(crate) fn parse_translate_tiers_json(raw: &str) -> Vec<Value> {
    serde_json::from_str::<Value>(raw)
        .ok()
        .and_then(|value| value.as_array().cloned())
        .map(|items| items.into_iter().filter(Value::is_object).collect())
        .unwrap_or_default()
}

pub(crate) fn env_translate_tiers() -> Vec<Value> {
    env_lookup("PGRUST_TRANSLATE_TIERS")
        .map(|raw| parse_translate_tiers_json(&raw))
        .unwrap_or_default()
}

pub(crate) fn translate_tier_source(settings: &Value) -> Vec<Value> {
    match settings.get("shared_tier_configs").and_then(Value::as_array) {
        Some(items) if !items.is_empty() => items.clone(),
        _ => env_translate_tiers(),
    }
}

fn provider_id_of(provider: &Value) -> Option<String> {
    provider
        .get("provider_id")
        .and_then(value_to_id)
        .or_else(|| provider.get("id").and_then(value_to_id))
}

fn normalized_url(raw: &str) -> String {
    raw.trim().trim_end_matches('/').to_ascii_lowercase()
}

fn hydrate_tier(
    raw: &Value,
    providers: &[Value],
    idx: usize,
    bootstrap: bool,
) -> Option<Value> {
    if !raw.is_object() {
        return None;
    }
    let mut item = raw.clone();
    scrub_secrets(&mut item);
    let raw_id = setting_provider_id(&item);
    let raw_base = setting_base_url(&item);
    let provider = match raw_id.as_deref() {
        Some(id) => providers
            .iter()
            .find(|p| provider_id_of(p).as_deref() == Some(id)),
        None => {
            let target = raw_base.as_deref().map(normalized_url).unwrap_or_default();
            if target.is_empty() {
                None
            } else {
                providers.iter().find(|p| {
                    setting_str(p, &["base_url"])
                        .map(|base| normalized_url(&base) == target)
                        .unwrap_or(false)
                })
            }
        }
    };

    let item_enabled = setting_enabled(&item);
    let provider_enabled = provider
        .and_then(|p| p.get("enabled").and_then(Value::as_bool))
        .unwrap_or(true);
    let provider_id = provider.and_then(provider_id_of).or(raw_id);
    let provider_name = provider
        .and_then(|p| setting_str(p, &["name"]))
        .or_else(|| setting_str(&item, &["provider_name"]));
    let provider_type = provider
        .and_then(|p| setting_str(p, &["provider_type"]))
        .or_else(|| setting_str(&item, &["provider_type"]));
    let provider_label = setting_str(&item, &["provider"])
        .or_else(|| provider_type.clone())
        .unwrap_or_default();
    let base_url = provider
        .and_then(|p| setting_str(p, &["base_url"]))
        .or(raw_base)
        .unwrap_or_default();
    let model = setting_model(&item)
        .or_else(|| provider.and_then(|p| setting_str(p, &["model_id"])))
        .unwrap_or_default();
    let batch_size = provider
        .and_then(|p| p.get("batch_size").and_then(Value::as_i64))
        .or_else(|| item.get("batch_size").and_then(Value::as_i64));

    let obj = item.as_object_mut()?;
    if let Some(id) = provider_id {
        obj.insert("provider_id".into(), json!(id));
    }
    if let Some(name) = provider_name {
        obj.insert("provider_name".into(), json!(name));
    }
    if let Some(ptype) = provider_type {
        obj.insert("provider_type".into(), json!(ptype));
    }
    obj.insert("provider".into(), json!(provider_label));
    obj.insert("base_url".into(), json!(base_url));
    obj.insert("model".into(), json!(model));
    obj.insert("enabled".into(), json!(item_enabled && provider_enabled));
    if let Some(batch_size) = batch_size {
        obj.insert("batch_size".into(), json!(batch_size));
    }
    if bootstrap {
        if !obj.contains_key("timeout_ms") {
            obj.insert("timeout_ms".into(), json!(90_000));
        }
        if !obj.contains_key("priority") {
            obj.insert("priority".into(), json!(idx + 1));
        }
        if !obj.contains_key("secret_env") {
            obj.insert("secret_env".into(), json!(""));
        }
    }
    Some(item)
}

pub(crate) fn hydrate_settings_view_with_env(
    mut settings: Value,
    providers: &[Value],
    env_tiers: Vec<Value>,
) -> Value {
    let using_bootstrap = !matches!(
        settings.get("shared_tier_configs").and_then(Value::as_array),
        Some(items) if !items.is_empty()
    );
    let source = if using_bootstrap {
        env_tiers
    } else {
        settings
            .get("shared_tier_configs")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
    };
    let tiers: Vec<Value> = source
        .iter()
        .enumerate()
        .filter_map(|(idx, item)| hydrate_tier(item, providers, idx, using_bootstrap))
        .collect();
    let tiers_value = Value::Array(tiers);
    let providers_value = Value::Array(providers.to_vec());

    if let Some(obj) = settings.as_object_mut() {
        obj.insert("shared_tier_configs".into(), tiers_value.clone());
        obj.insert("translation_tiers".into(), tiers_value.clone());
        obj.insert("translate_tier_configs".into(), tiers_value.clone());
        obj.insert("metadata_tier_configs".into(), tiers_value.clone());
        let mut workers = match obj.get("workers").cloned() {
            Some(Value::Object(map)) => map,
            _ => Map::new(),
        };
        workers.insert("SHARED_TIER_CONFIGS".into(), tiers_value.clone());
        workers.insert("TRANSLATE_TIER_CONFIGS".into(), tiers_value.clone());
        workers.insert("METADATA_TIER_CONFIGS".into(), tiers_value);
        obj.insert("workers".into(), Value::Object(workers));
        obj.insert("ai_providers".into(), providers_value.clone());
        obj.insert("providers".into(), providers_value);
    }
    scrub_secrets(&mut settings);
    settings
}

pub(crate) fn hydrate_settings_view(settings: Value, providers: &[Value]) -> Value {
    hydrate_settings_view_with_env(settings, providers, env_translate_tiers())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn env_from(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect();
        move |name: &str| map.get(name).cloned()
    }

    #[test]
    fn scrub_removes_secret_values_recursively() {
        let mut value = json!({
            "api_key": "sk-live",
            "apiKey": "sk-camel",
            "password": "pw",
            "secret": "shh",
            "token": "tok",
            "access_token": "at",
            "refresh_token": "rt",
            "secret_env": "KEEP_ENV",
            "secret_ref": "KEEP_REF",
            "nested": {"api_key": "sk-nested", "keep": 1},
            "list": [{"token": "t2", "x": 2}]
        });
        scrub_secrets(&mut value);
        for key in SECRET_KEYS {
            assert!(value.get(*key).is_none(), "{key} should be scrubbed");
        }
        assert_eq!(value["secret_env"], "KEEP_ENV");
        assert_eq!(value["secret_ref"], "KEEP_REF");
        assert_eq!(value["nested"]["keep"], 1);
        assert!(value["nested"].get("api_key").is_none());
        assert_eq!(value["list"][0]["x"], 2);
        assert!(value["list"][0].get("token").is_none());
        assert!(!value.to_string().contains("sk-"));
    }

    #[test]
    fn effective_secret_env_prefers_set_names_and_never_returns_values() {
        let env = env_from(&[
            ("PROV_KEY", "raw-secret"),
            ("PGRUST_TRANSLATE_SECRET_ENV", "ALT_KEY"),
            ("ALT_KEY", "raw-alt"),
            ("PGRUST_PROVIDER_KEY", "raw-direct"),
        ]);
        let resolved = effective_secret_env_with(
            "PROV_KEY",
            "PGRUST_TRANSLATE_SECRET_ENV",
            "PGRUST_PROVIDER_KEY",
            &env,
        );
        assert_eq!(resolved, "PROV_KEY");
        assert_ne!(resolved, "raw-secret");

        let resolved = effective_secret_env_with(
            "MISSING_ENV",
            "PGRUST_TRANSLATE_SECRET_ENV",
            "PGRUST_PROVIDER_KEY",
            &env,
        );
        assert_eq!(resolved, "ALT_KEY");

        let direct_only = env_from(&[("PGRUST_PROVIDER_KEY", "raw-direct")]);
        let resolved = effective_secret_env_with(
            "MISSING_ENV",
            "PGRUST_TRANSLATE_SECRET_ENV",
            "PGRUST_PROVIDER_KEY",
            &direct_only,
        );
        assert_eq!(resolved, "PGRUST_PROVIDER_KEY");

        let empty = env_from(&[]);
        assert_eq!(
            effective_secret_env_with("", "PGRUST_TTS_SECRET_ENV", "PGRUST_TTS_KEY", &empty),
            ""
        );
        assert_eq!(
            effective_secret_env_with(
                "UNSET_REF",
                "PGRUST_TRANSLATE_SECRET_ENV",
                "PGRUST_PROVIDER_KEY",
                &empty
            ),
            "UNSET_REF"
        );
    }

    #[test]
    fn parse_translate_tiers_accepts_worker_format_only() {
        let parsed = parse_translate_tiers_json(
            r#"[{"base_url":"http://127.0.0.1:18080/v1","model_id":"m","secret_env":"K","timeout_ms":90000,"priority":1,"enabled":true}]"#,
        );
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0]["base_url"], "http://127.0.0.1:18080/v1");
        assert!(parse_translate_tiers_json("not-json").is_empty());
        assert!(parse_translate_tiers_json(r#"[1, "x"]"#).is_empty());
        assert!(parse_translate_tiers_json(r#"{"base_url":"x"}"#).is_empty());
    }

    #[test]
    fn hydrate_settings_view_preserves_extras_and_attaches_provider_info() {
        let providers = vec![json!({
            "id": "7",
            "provider_id": "7",
            "name": "Proxy API",
            "provider_type": "proxyapi",
            "base_url": "https://api.example/v1",
            "model_id": "provider-model",
            "batch_size": 64,
            "enabled": true
        })];
        let settings = json!({
            "stt_profile": "funasr_local",
            "render_threads": 2,
            "defaults": {"voice_id": "v1", "render_config": {"zoom": 1.0}},
            "shared_tier_configs": [{
                "provider_id": 7,
                "provider": "proxyapi",
                "model": "gemini-3.5-flash-lite",
                "enabled": true,
                "api_key": "sk-secret",
                "secret_env": "PROV_KEY"
            }]
        });
        let view = hydrate_settings_view_with_env(settings, &providers, vec![]);
        assert_eq!(view["stt_profile"], "funasr_local");
        assert_eq!(view["render_threads"], 2);
        assert_eq!(view["defaults"]["voice_id"], "v1");
        assert_eq!(view["defaults"]["render_config"]["zoom"], 1.0);
        let tier = &view["shared_tier_configs"][0];
        assert_eq!(tier["provider_id"], "7");
        assert_eq!(tier["provider_name"], "Proxy API");
        assert_eq!(tier["provider_type"], "proxyapi");
        assert_eq!(tier["base_url"], "https://api.example/v1");
        assert_eq!(tier["model"], "gemini-3.5-flash-lite");
        assert_eq!(tier["enabled"], true);
        assert_eq!(tier["batch_size"], 64);
        assert_eq!(tier["secret_env"], "PROV_KEY");
        assert!(tier.get("api_key").is_none());
        assert_eq!(view["translation_tiers"], view["shared_tier_configs"]);
        assert_eq!(view["translate_tier_configs"], view["shared_tier_configs"]);
        assert_eq!(view["metadata_tier_configs"], view["shared_tier_configs"]);
        assert_eq!(
            view["workers"]["SHARED_TIER_CONFIGS"],
            view["shared_tier_configs"]
        );
        assert_eq!(
            view["workers"]["TRANSLATE_TIER_CONFIGS"],
            view["shared_tier_configs"]
        );
        assert_eq!(
            view["workers"]["METADATA_TIER_CONFIGS"],
            view["shared_tier_configs"]
        );
        assert_eq!(view["ai_providers"], json!(providers));
        assert_eq!(view["providers"], json!(providers));
        assert!(!view.to_string().contains("sk-secret"));
    }

    #[test]
    fn hydrate_settings_view_bootstraps_tiers_from_env_and_matches_base_url() {
        let providers = vec![json!({
            "id": "7",
            "provider_id": "7",
            "name": "Proxy API",
            "provider_type": "proxyapi",
            "base_url": "https://api.example/v1",
            "model_id": "provider-model",
            "batch_size": 50,
            "enabled": true
        })];
        let settings = json!({"stt_profile": "mock", "render_threads": 2});
        let env_tiers = vec![
            json!({
                "base_url": "https://api.example/v1/",
                "model_id": "env-model",
                "secret_env": "ENV_KEY",
                "timeout_ms": 5000,
                "priority": 1,
                "enabled": true
            }),
            json!({
                "base_url": "https://other.example/v1",
                "model_id": "other-model",
                "enabled": false
            }),
        ];
        let view = hydrate_settings_view_with_env(settings, &providers, env_tiers);
        let tiers = view["shared_tier_configs"].as_array().unwrap();
        assert_eq!(tiers.len(), 2);
        assert_eq!(tiers[0]["provider_id"], "7");
        assert_eq!(tiers[0]["provider_name"], "Proxy API");
        assert_eq!(tiers[0]["model"], "env-model");
        assert_eq!(tiers[0]["batch_size"], 50);
        assert_eq!(tiers[0]["enabled"], true);
        assert_eq!(tiers[0]["timeout_ms"], 5000);
        assert_eq!(tiers[1]["model"], "other-model");
        assert_eq!(tiers[1]["enabled"], false);
        assert!(tiers[1].get("provider_id").is_none());
        assert_eq!(view["workers"]["SHARED_TIER_CONFIGS"], json!(tiers));
    }

    #[test]
    fn strip_derived_settings_keys_drops_aliases_and_keeps_custom_workers() {
        let mut only_derived = json!({
            "stt_profile": "funasr_local",
            "shared_tier_configs": [{"model": "m1"}],
            "translation_tiers": [{"model": "dup"}],
            "translate_tier_configs": [{"model": "dup"}],
            "metadata_tier_configs": [{"model": "dup"}],
            "ai_providers": [{"id": "1"}],
            "providers": [{"id": "1"}],
            "workers": {
                "SHARED_TIER_CONFIGS": [{"model": "dup"}],
                "TRANSLATE_TIER_CONFIGS": [{"model": "dup"}],
                "METADATA_TIER_CONFIGS": [{"model": "dup"}]
            }
        });
        strip_derived_settings_keys(&mut only_derived);
        assert_eq!(only_derived["shared_tier_configs"][0]["model"], "m1");
        assert!(only_derived.get("translation_tiers").is_none());
        assert!(only_derived.get("translate_tier_configs").is_none());
        assert!(only_derived.get("metadata_tier_configs").is_none());
        assert!(only_derived.get("ai_providers").is_none());
        assert!(only_derived.get("providers").is_none());
        assert!(only_derived.get("workers").is_none());

        let mut with_custom = json!({
            "workers": {
                "SHARED_TIER_CONFIGS": [{"model": "dup"}],
                "custom_flag": true
            }
        });
        strip_derived_settings_keys(&mut with_custom);
        assert_eq!(with_custom["workers"], json!({"custom_flag": true}));
    }
}
