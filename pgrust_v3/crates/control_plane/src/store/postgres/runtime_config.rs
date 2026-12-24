use serde_json::{json, Value};
use sqlx::Row;

use super::{map_err, PgStore};
use crate::{settings, StoreError};

impl PgStore {
    pub(super) async fn runtime_config_pg(&self) -> Result<Value, StoreError> {
        let cfg = self.active_config_pg().await?;
        let settings_value = serde_json::to_value(&cfg.settings)
            .map_err(|e| StoreError::Unavailable(format!("serialize settings: {e}")))?;

        let provider_rows = sqlx::query(
            "SELECT provider_id, name, provider_type, base_url, model_id, secret_ref, \
                    timeout_ms, batch_size, enabled \
             FROM provider_configs ORDER BY priority ASC, provider_id ASC",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut providers = Vec::with_capacity(provider_rows.len());
        for row in provider_rows {
            providers.push(json!({
                "provider_id": row.try_get::<String, _>("provider_id").map_err(map_err)?,
                "name": row.try_get::<String, _>("name").map_err(map_err)?,
                "provider_type": row.try_get::<String, _>("provider_type").map_err(map_err)?,
                "base_url": row.try_get::<String, _>("base_url").map_err(map_err)?,
                "model_id": row.try_get::<String, _>("model_id").map_err(map_err)?,
                "secret_ref": row.try_get::<String, _>("secret_ref").map_err(map_err)?,
                "timeout_ms": row.try_get::<i32, _>("timeout_ms").map_err(map_err)?,
                "batch_size": row.try_get::<i32, _>("batch_size").map_err(map_err)?,
                "enabled": row.try_get::<bool, _>("enabled").map_err(map_err)?,
            }));
        }

        let voice_rows = sqlx::query(
            "SELECT voice_id, provider_id, engine, name, language, enabled \
             FROM tts_voices ORDER BY voice_id ASC",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut voices = Vec::with_capacity(voice_rows.len());
        for row in voice_rows {
            voices.push(json!({
                "voice_id": row.try_get::<String, _>("voice_id").map_err(map_err)?,
                "provider_id": row.try_get::<Option<String>, _>("provider_id").map_err(map_err)?,
                "engine": row.try_get::<String, _>("engine").map_err(map_err)?,
                "name": row.try_get::<String, _>("name").map_err(map_err)?,
                "language": row.try_get::<String, _>("language").map_err(map_err)?,
                "enabled": row.try_get::<bool, _>("enabled").map_err(map_err)?,
            }));
        }

        let tier_specs = settings::translate_tier_source(&settings_value);
        let mut tiers = Vec::new();
        for spec in &tier_specs {
            if !spec.is_object() || !settings::setting_enabled(spec) {
                continue;
            }
            let tier_provider_id = settings::setting_provider_id(spec);
            let provider = match tier_provider_id.as_deref() {
                Some(id) => providers
                    .iter()
                    .find(|p| p.get("provider_id").and_then(Value::as_str) == Some(id)),
                None => settings::setting_base_url(spec)
                    .map(|base| base.trim_end_matches('/').to_ascii_lowercase())
                    .and_then(|target| {
                        providers.iter().find(|p| {
                            p.get("base_url")
                                .and_then(Value::as_str)
                                .map(|base| base.trim_end_matches('/').to_ascii_lowercase())
                                == Some(target.clone())
                        })
                    }),
            };
            if provider
                .and_then(|p| p.get("enabled").and_then(Value::as_bool))
                == Some(false)
            {
                continue;
            }
            let provider_base = provider
                .and_then(|p| p.get("base_url").and_then(Value::as_str))
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let Some(raw_base) = provider_base
                .map(str::to_string)
                .or_else(|| settings::setting_base_url(spec))
            else {
                continue;
            };
            let Some(base_url) = settings::validate_base_url(&raw_base) else {
                continue;
            };
            let model = settings::setting_model(spec).or_else(|| {
                provider
                    .and_then(|p| p.get("model_id").and_then(Value::as_str))
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
            });
            let Some(model) = model else {
                continue;
            };
            let provider_secret = provider
                .and_then(|p| p.get("secret_ref").and_then(Value::as_str))
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let tier_secret = spec
                .get("secret_env")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let secret_ref = provider_secret.or(tier_secret).unwrap_or("");
            let secret_env = settings::effective_secret_env_with(
                secret_ref,
                "PGRUST_TRANSLATE_SECRET_ENV",
                "PGRUST_PROVIDER_KEY",
                settings::env_lookup,
            );
            let spec_timeout = settings::setting_timeout_ms(spec, 90_000);
            let timeout_ms = match provider {
                Some(p) => p
                    .get("timeout_ms")
                    .and_then(Value::as_i64)
                    .map(settings::clamp_timeout_ms)
                    .map(|provider_timeout| provider_timeout.max(spec_timeout))
                    .unwrap_or(spec_timeout),
                None => spec_timeout,
            };
            let provider_id = provider
                .and_then(|p| p.get("provider_id").and_then(Value::as_str))
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .or(tier_provider_id)
                .unwrap_or_else(|| "p".to_string());
            let idx = tiers.len();
            tiers.push(json!({
                "tier_id": format!("{provider_id}:{model}:{idx}"),
                "base_url": base_url,
                "model_id": model,
                "secret_env": secret_env,
                "timeout_ms": timeout_ms,
                "priority": idx + 1,
                "enabled": true,
            }));
        }

        let tts_provider = providers.iter().find(|p| {
            let provider_type = p
                .get("provider_type")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_ascii_lowercase();
            provider_type.contains("tts")
                && p.get("enabled").and_then(Value::as_bool).unwrap_or(false)
        });
        let tts_base_url = tts_provider
            .and_then(|p| p.get("base_url").and_then(Value::as_str))
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .or_else(|| settings::env_lookup("PGRUST_TTS_URL"))
            .unwrap_or_default();
        let tts_secret_ref = tts_provider
            .and_then(|p| p.get("secret_ref").and_then(Value::as_str))
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("");
        let tts_secret_env = settings::effective_secret_env_with(
            tts_secret_ref,
            "PGRUST_TTS_SECRET_ENV",
            "PGRUST_TTS_KEY",
            settings::env_lookup,
        );
        let tts_timeout_ms = tts_provider
            .and_then(|p| p.get("timeout_ms").and_then(Value::as_i64))
            .map(settings::clamp_timeout_ms)
            .unwrap_or(45_000);

        let default_voice = settings_value
            .get("defaults")
            .and_then(|defaults| defaults.get("voice_id"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let voice_map = settings_value
            .get("tts_voice_map")
            .and_then(Value::as_object)
            .or_else(|| settings_value.get("voice_map").and_then(Value::as_object))
            .map(|map| {
                let mut out = serde_json::Map::new();
                for (language, voice) in map {
                    let language = language.trim();
                    let Some(voice) = voice
                        .as_str()
                        .map(str::trim)
                        .filter(|v| !v.is_empty())
                    else {
                        continue;
                    };
                    if !language.is_empty() {
                        out.insert(language.to_string(), json!(voice));
                    }
                }
                Value::Object(out)
            });

        Ok(json!({
            "config_version_id": cfg.version_id,
            "translate": { "tiers": tiers },
            "tts": {
                "base_url": tts_base_url,
                "secret_env": tts_secret_env,
                "timeout_ms": tts_timeout_ms,
                "default_voice": default_voice,
                "voice_map": voice_map,
                "voices": voices,
            },
        }))
    }
}
