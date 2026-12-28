use serde_json::{json, Value};
use sqlx::Row;
use uuid::Uuid;

use super::{map_err, PgStore};
use crate::StoreError;

fn validate_provider_url(raw: &str) -> Result<String, StoreError> {
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() {
        return Err(StoreError::InvalidInput("base_url is required".into()));
    }
    let parsed = reqwest::Url::parse(trimmed)
        .map_err(|e| StoreError::InvalidInput(format!("invalid base_url: {e}")))?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return Err(StoreError::InvalidInput(
            "base_url must use http or https".into(),
        ));
    }
    if let Some(host) = parsed.host_str() {
        if host == "169.254.169.254" || host == "metadata.google.internal" {
            return Err(StoreError::InvalidInput("blocked metadata host".into()));
        }
    }
    Ok(trimmed.to_string())
}

fn provider_json(row: &sqlx::postgres::PgRow) -> Result<Value, StoreError> {
    let provider_id: String = row.try_get("provider_id").map_err(map_err)?;
    let name: String = row.try_get("name").map_err(map_err)?;
    let provider_type: String = row.try_get("provider_type").map_err(map_err)?;
    let provider_type = {
        let lower = provider_type.to_ascii_lowercase();
        if lower.contains("tts") {
            "remote_tts".to_string()
        } else if lower == "llm" {
            "openai_compatible".to_string()
        } else {
            provider_type
        }
    };
    let role_tier: String = row.try_get("role_tier").map_err(map_err)?;
    let base_url: String = row.try_get("base_url").map_err(map_err)?;
    let model_id: String = row.try_get("model_id").map_err(map_err)?;
    let secret_ref: String = row.try_get("secret_ref").map_err(map_err)?;
    let timeout_ms: i32 = row.try_get("timeout_ms").map_err(map_err)?;
    let batch_size: i32 = row.try_get("batch_size").map_err(map_err)?;
    let rate_limit_rpm: i32 = row.try_get("rate_limit_rpm").map_err(map_err)?;
    let priority: i32 = row.try_get("priority").map_err(map_err)?;
    let enabled: bool = row.try_get("enabled").map_err(map_err)?;
    let cooldown_until: Option<String> = row.try_get("cooldown_until").map_err(map_err)?;
    let config: Value = row.try_get("config").map_err(map_err)?;
    let updated_at: String = row.try_get("updated_at").map_err(map_err)?;
    let cached_models = config
        .get("cached_models")
        .cloned()
        .unwrap_or_else(|| json!([]));
    Ok(json!({
        "id": provider_id,
        "provider_id": provider_id,
        "name": name,
        "provider_type": provider_type,
        "role_tier": role_tier,
        "base_url": base_url,
        "model_id": model_id,
        "has_secret": !secret_ref.trim().is_empty(),
        "timeout_ms": timeout_ms,
        "batch_size": batch_size,
        "rate_limit_rpm": rate_limit_rpm,
        "priority": priority,
        "enabled": enabled,
        "cooldown_until": cooldown_until,
        "cached_models": cached_models,
        "updated_at": updated_at,
    }))
}

fn non_empty(v: Option<&Value>) -> Option<String> {
    v.and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
}

impl PgStore {
    pub(super) async fn compat_providers_list_pg(&self) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT provider_id, name, provider_type, role_tier, base_url, model_id, secret_ref, \
                    timeout_ms, batch_size, rate_limit_rpm, priority, enabled, \
                    cooldown_until::text AS cooldown_until, config, updated_at::text AS updated_at \
             FROM provider_configs \
             ORDER BY priority ASC, provider_id ASC",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        rows.iter().map(provider_json).collect()
    }

    pub(super) async fn compat_provider_upsert_pg(
        &self,
        id_override: Option<&str>,
        req: &Value,
    ) -> Result<Value, StoreError> {
        let provider_id = id_override
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .or_else(|| non_empty(req.get("provider_id")))
            .or_else(|| non_empty(req.get("id")))
            .unwrap_or_else(|| format!("prov-{}", &Uuid::new_v4().simple().to_string()[..8]));

        let existing = sqlx::query(
            "SELECT name, provider_type, role_tier, base_url, model_id, secret_ref, \
                    timeout_ms, batch_size, rate_limit_rpm, priority, enabled, config \
             FROM provider_configs WHERE provider_id = $1",
        )
        .bind(&provider_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_err)?;

        let name = non_empty(req.get("name"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("name").ok()))
            .ok_or_else(|| StoreError::InvalidInput("provider name is required".into()))?;
        let provider_type = non_empty(req.get("provider_type"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("provider_type").ok()))
            .unwrap_or_else(|| "llm".into());
        let role_tier = non_empty(req.get("role_tier"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("role_tier").ok()))
            .unwrap_or_else(|| if provider_type.contains("tts") { "speech" } else { "balanced" }.into());
        let base_url_raw = non_empty(req.get("base_url"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("base_url").ok()))
            .unwrap_or_default();
        let base_url = validate_provider_url(&base_url_raw)?;
        let model_id = req
            .get("model_id")
            .or_else(|| req.get("model"))
            .and_then(Value::as_str)
            .map(|s| s.trim().to_string())
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("model_id").ok()))
            .unwrap_or_default();
        // ponytail: UI secret_ref stores an env var name or opaque marker only; raw API keys are never persisted in JSON or returned over HTTP.
        let secret_ref = non_empty(req.get("secret_ref"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("secret_ref").ok()))
            .unwrap_or_default();
        let timeout_ms = req
            .get("timeout_ms")
            .and_then(Value::as_i64)
            .map(|v| v.clamp(1_000, 300_000) as i32)
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("timeout_ms").ok()))
            .unwrap_or(30_000);
        let batch_size = req
            .get("batch_size")
            .and_then(Value::as_i64)
            .map(|v| v.clamp(1, 500) as i32)
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("batch_size").ok()))
            .unwrap_or(50);
        let rate_limit_rpm = req
            .get("rate_limit_rpm")
            .and_then(Value::as_i64)
            .map(|v| v.clamp(1, 10_000) as i32)
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("rate_limit_rpm").ok()))
            .unwrap_or(60);
        let priority = req
            .get("priority")
            .and_then(Value::as_i64)
            .map(|v| v.clamp(0, 10_000) as i32)
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("priority").ok()))
            .unwrap_or(100);
        let enabled = req
            .get("enabled")
            .and_then(Value::as_bool)
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("enabled").ok()))
            .unwrap_or(true);
        let mut config: Value = existing
            .as_ref()
            .and_then(|r| r.try_get("config").ok())
            .unwrap_or_else(|| json!({}));
        if !config.is_object() {
            config = json!({});
        }
        if let Some(models) = req.get("cached_models") {
            if models.is_array() {
                config["cached_models"] = models.clone();
            }
        }

        let row = sqlx::query(
            "INSERT INTO provider_configs \
             (provider_id, name, provider_type, role_tier, base_url, model_id, secret_ref, \
              timeout_ms, batch_size, rate_limit_rpm, priority, enabled, config, updated_at) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,now()) \
             ON CONFLICT (provider_id) DO UPDATE SET \
              name = EXCLUDED.name, provider_type = EXCLUDED.provider_type, role_tier = EXCLUDED.role_tier, \
              base_url = EXCLUDED.base_url, model_id = EXCLUDED.model_id, secret_ref = EXCLUDED.secret_ref, \
              timeout_ms = EXCLUDED.timeout_ms, batch_size = EXCLUDED.batch_size, \
              rate_limit_rpm = EXCLUDED.rate_limit_rpm, priority = EXCLUDED.priority, \
              enabled = EXCLUDED.enabled, config = EXCLUDED.config, updated_at = now() \
             RETURNING provider_id, name, provider_type, role_tier, base_url, model_id, secret_ref, \
                       timeout_ms, batch_size, rate_limit_rpm, priority, enabled, \
                       cooldown_until::text AS cooldown_until, config, updated_at::text AS updated_at",
        )
        .bind(&provider_id)
        .bind(&name)
        .bind(&provider_type)
        .bind(&role_tier)
        .bind(&base_url)
        .bind(&model_id)
        .bind(&secret_ref)
        .bind(timeout_ms)
        .bind(batch_size)
        .bind(rate_limit_rpm)
        .bind(priority)
        .bind(enabled)
        .bind(sqlx::types::Json(config))
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        provider_json(&row)
    }

    pub(super) async fn compat_provider_delete_pg(&self, provider_id: &str) -> Result<bool, StoreError> {
        let res = sqlx::query("DELETE FROM provider_configs WHERE provider_id = $1")
            .bind(provider_id)
            .execute(&self.pool)
            .await
            .map_err(map_err)?;
        Ok(res.rows_affected() > 0)
    }

    pub(super) async fn compat_provider_connect_pg(
        &self,
        provider_id: &str,
    ) -> Result<Value, StoreError> {
        let row = sqlx::query(
            "SELECT provider_id, name, provider_type, base_url, secret_ref, config \
             FROM provider_configs WHERE provider_id = $1",
        )
        .bind(provider_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_err)?
        .ok_or_else(|| StoreError::NotFound(format!("provider {provider_id}")))?;
        let base_url: String = row.try_get("base_url").map_err(map_err)?;
        let provider_type: String = row.try_get("provider_type").map_err(map_err)?;
        let secret_ref: String = row.try_get("secret_ref").map_err(map_err)?;
        let mut config: Value = row.try_get("config").map_err(map_err)?;
        let base = validate_provider_url(&base_url)?;
        let probe_url = if base.ends_with("/v1") {
            format!("{base}/models")
        } else {
            format!("{base}/v1/models")
        };
        let is_tts = provider_type.contains("tts");
        let client = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(8))
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|e| StoreError::Unavailable(e.to_string()))?;
        let mut req = client.get(&probe_url);
        if let Some(key) = (!secret_ref.is_empty())
            .then(|| std::env::var(&secret_ref).ok())
            .flatten()
            .filter(|s| !s.is_empty())
        {
            req = req.bearer_auth(key);
        }
        let resp = req
            .send()
            .await
            .map_err(|e| StoreError::Unavailable(format!("connect failed: {e}")))?;
        let status = resp.status();
        if !status.is_success() {
            return Err(StoreError::Unavailable(format!(
                "provider returned HTTP {status}"
            )));
        }
        let body: Value = resp.json().await.unwrap_or_else(|_| json!({}));
        let mut models: Vec<String> = Vec::new();
        if let Some(arr) = body
            .get("data")
            .or_else(|| body.get("models"))
            .or_else(|| body.get("voices"))
            .and_then(Value::as_array)
        {
            for item in arr {
                if let Some(id) = item
                    .as_str()
                    .or_else(|| item.get("id").and_then(Value::as_str))
                    .or_else(|| item.get("voice_id").and_then(Value::as_str))
                {
                    if is_tts {
                        let low = id.to_ascii_lowercase();
                        if low.starts_with("piper:")
                            || low.starts_with("tiktok:")
                            || low.contains("tts")
                            || low.contains("voice")
                        {
                            models.push(id.to_string());
                        }
                    } else {
                        models.push(id.to_string());
                    }
                }
            }
        }
        if !config.is_object() {
            config = json!({});
        }
        config["cached_models"] = json!(models);
        sqlx::query("UPDATE provider_configs SET config = $2, updated_at = now() WHERE provider_id = $1")
            .bind(provider_id)
            .bind(sqlx::types::Json(config))
            .execute(&self.pool)
            .await
            .map_err(map_err)?;
        Ok(json!({
            "provider_id": provider_id,
            "count": models.len(),
            "models": models,
            "probed_url": probe_url,
        }))
    }

    pub(super) async fn compat_voices_list_pg(
        &self,
        engine: Option<&str>,
        language: Option<&str>,
    ) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT voice_id, provider_id, engine, name, language, gender, enabled \
             FROM tts_voices \
             WHERE ($1::text IS NULL OR engine = $1) \
               AND ($2::text IS NULL OR language = $2) \
             ORDER BY language ASC, name ASC",
        )
        .bind(engine)
        .bind(language)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            let vid: String = r.try_get("voice_id").map_err(map_err)?;
            out.push(json!({
                "id": vid,
                "voice_id": vid,
                "provider_id": r.try_get::<Option<String>, _>("provider_id").map_err(map_err)?,
                "engine": r.try_get::<String, _>("engine").map_err(map_err)?,
                "provider": r.try_get::<String, _>("engine").map_err(map_err)?,
                "name": r.try_get::<String, _>("name").map_err(map_err)?,
                "language": r.try_get::<String, _>("language").map_err(map_err)?,
                "gender": r.try_get::<String, _>("gender").map_err(map_err)?,
                "enabled": r.try_get::<bool, _>("enabled").map_err(map_err)?,
            }));
        }
        Ok(out)
    }

    pub(super) async fn compat_voice_upsert_pg(&self, req: &Value) -> Result<Value, StoreError> {
        let voice_id = non_empty(req.get("voice_id"))
            .or_else(|| non_empty(req.get("id")))
            .ok_or_else(|| StoreError::InvalidInput("voice_id is required".into()))?;
        let name = non_empty(req.get("name")).unwrap_or_else(|| voice_id.clone());
        let engine = non_empty(req.get("engine"))
            .or_else(|| non_empty(req.get("provider")))
            .unwrap_or_else(|| "remote_tts".into());
        let language = non_empty(req.get("language")).unwrap_or_else(|| "vi".into());
        let gender = non_empty(req.get("gender")).unwrap_or_default();
        let provider_id = non_empty(req.get("provider_id"));
        let enabled = req.get("enabled").and_then(Value::as_bool).unwrap_or(true);
        sqlx::query(
            "INSERT INTO tts_voices (voice_id, provider_id, engine, name, language, gender, enabled, updated_at) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,now()) \
             ON CONFLICT (voice_id) DO UPDATE SET \
              provider_id = EXCLUDED.provider_id, engine = EXCLUDED.engine, name = EXCLUDED.name, \
              language = EXCLUDED.language, gender = EXCLUDED.gender, enabled = EXCLUDED.enabled, updated_at = now()",
        )
        .bind(&voice_id)
        .bind(&provider_id)
        .bind(&engine)
        .bind(&name)
        .bind(&language)
        .bind(&gender)
        .bind(enabled)
        .execute(&self.pool)
        .await
        .map_err(map_err)?;
        Ok(json!({
            "id": voice_id, "voice_id": voice_id, "provider_id": provider_id,
            "engine": engine, "name": name, "language": language, "gender": gender, "enabled": enabled,
        }))
    }

    pub(super) async fn compat_voice_delete_pg(&self, voice_id: &str) -> Result<bool, StoreError> {
        let res = sqlx::query("DELETE FROM tts_voices WHERE voice_id = $1")
            .bind(voice_id)
            .execute(&self.pool)
            .await
            .map_err(map_err)?;
        Ok(res.rows_affected() > 0)
    }

    pub(super) async fn compat_browser_profile_upsert_pg(
        &self,
        id_override: Option<&str>,
        req: &Value,
    ) -> Result<Value, StoreError> {
        let profile_id = id_override
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .or_else(|| non_empty(req.get("profile_id")))
            .or_else(|| non_empty(req.get("id")))
            .unwrap_or_else(|| format!("bp-{}", &Uuid::new_v4().simple().to_string()[..8]));

        let existing = sqlx::query(
            "SELECT name, platform, profile_type, business_asset_id, session_status, cookies_valid, config \
             FROM browser_profiles WHERE profile_id = $1",
        )
        .bind(&profile_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_err)?;

        let name = non_empty(req.get("name"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("name").ok()))
            .ok_or_else(|| StoreError::InvalidInput("profile name is required".into()))?;
        let platform = non_empty(req.get("platform"))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("platform").ok()))
            .unwrap_or_else(|| "youtube".into());
        let profile_type = non_empty(req.get("profile_type"))
            .or_else(|| non_empty(req.get("type")))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("profile_type").ok()))
            .unwrap_or_else(|| "upload".into());
        let business_asset_id = req
            .get("business_asset_id")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_string())
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("business_asset_id").ok()))
            .unwrap_or_default();
        let session_status: String = non_empty(req.get("session_status"))
            .or_else(|| non_empty(req.get("health")))
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("session_status").ok()))
            .unwrap_or_else(|| "unknown".into());
        let cookies_valid: bool = req
            .get("cookies_valid")
            .and_then(Value::as_bool)
            .or_else(|| existing.as_ref().and_then(|r| r.try_get("cookies_valid").ok()))
            .unwrap_or(false);
        let mut config: Value = existing
            .as_ref()
            .and_then(|r| r.try_get("config").ok())
            .unwrap_or_else(|| json!({}));
        if !config.is_object() {
            config = json!({});
        }
        if let Some(obj) = config.as_object_mut() {
            for key in [
                "channel_name",
                "page_target",
                "page_name",
                "page_url",
                "page_id",
                "facebook_role",
                "parent_profile_id",
                "profile_path",
                "fanpage_ready",
                "has_cookies",
                "cookies_valid",
                "schedule",
                "language",
                "voice_id",
                "final_speed_reference",
                "final_speed",
                "zoom",
                "separate_vocals",
                "remove_sub",
                "remove_watermark",
                "inpaint_engine",
                "inpaint_regions",
                "flip",
                "tags",
                "notes",
            ] {
                if let Some(val) = req.get(key) {
                    obj.insert(key.to_string(), val.clone());
                }
            }
        }

        sqlx::query(
            "INSERT INTO browser_profiles \
             (profile_id, name, platform, profile_type, business_asset_id, session_status, cookies_valid, config, updated_at) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,now()) \
             ON CONFLICT (profile_id) DO UPDATE SET \
              name = EXCLUDED.name, platform = EXCLUDED.platform, profile_type = EXCLUDED.profile_type, \
              business_asset_id = EXCLUDED.business_asset_id, session_status = EXCLUDED.session_status, \
              cookies_valid = EXCLUDED.cookies_valid, config = EXCLUDED.config, updated_at = now()",
        )
        .bind(&profile_id)
        .bind(&name)
        .bind(&platform)
        .bind(&profile_type)
        .bind(&business_asset_id)
        .bind(&session_status)
        .bind(cookies_valid)
        .bind(sqlx::types::Json(&config))
        .execute(&self.pool)
        .await
        .map_err(map_err)?;

        Ok(json!({
            "id": profile_id,
            "profile_id": profile_id,
            "name": name,
            "platform": platform,
            "type": profile_type,
            "profile_type": profile_type,
            "business_asset_id": business_asset_id,
            "session_status": session_status,
            "health": session_status,
            "cookies_valid": cookies_valid,
            "config": config,
        }))
    }

    pub(super) async fn compat_browser_profile_delete_pg(
        &self,
        profile_id: &str,
    ) -> Result<bool, StoreError> {
        let res = sqlx::query("DELETE FROM browser_profiles WHERE profile_id = $1")
            .bind(profile_id)
            .execute(&self.pool)
            .await
            .map_err(map_err)?;
        Ok(res.rows_affected() > 0)
    }

    pub(super) async fn compat_tool_summary_pg(&self) -> Result<Value, StoreError> {
        let discovery_row = sqlx::query(
            "SELECT count(*)::bigint AS total, \
                    count(*) FILTER (WHERE enabled)::bigint AS enabled, \
                    count(*) FILTER (WHERE enabled AND last_scanned_at IS NOT NULL)::bigint AS scanned, \
                    count(*) FILTER (WHERE config->>'last_scan_error' IS NOT NULL)::bigint AS with_error, \
                    max(last_scanned_at)::text AS last_scanned_at, \
                    min(next_scan_at) FILTER (WHERE enabled)::text AS next_scan_at \
             FROM discovery_cursors",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        let discovery = json!({
            "sources_total": discovery_row.try_get::<i64, _>("total").map_err(map_err)?,
            "sources_enabled": discovery_row.try_get::<i64, _>("enabled").map_err(map_err)?,
            "sources_scanned": discovery_row.try_get::<i64, _>("scanned").map_err(map_err)?,
            "sources_with_error": discovery_row.try_get::<i64, _>("with_error").map_err(map_err)?,
            "last_scanned_at": discovery_row.try_get::<Option<String>, _>("last_scanned_at").map_err(map_err)?,
            "next_scan_at": discovery_row.try_get::<Option<String>, _>("next_scan_at").map_err(map_err)?,
        });

        let item_row = sqlx::query(
            "SELECT count(*)::bigint AS total, \
                    count(*) FILTER (WHERE status = 'skipped')::bigint AS skipped, \
                    count(*) FILTER (WHERE status = 'discovered')::bigint AS discovered \
             FROM discovery_items",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        let discovery_items = json!({
            "total": item_row.try_get::<i64, _>("total").map_err(map_err)?,
            "skipped": item_row.try_get::<i64, _>("skipped").map_err(map_err)?,
            "discovered": item_row.try_get::<i64, _>("discovered").map_err(map_err)?,
        });

        let job_row = sqlx::query(
            "SELECT count(*)::bigint AS total, \
                    count(*) FILTER (WHERE status = 'ready_local')::bigint AS ready_local, \
                    count(*) FILTER (WHERE status = 'uploaded')::bigint AS uploaded, \
                    count(*) FILTER (WHERE status NOT IN ('completed','uploaded','ready_local','cancelled','failed'))::bigint AS active \
             FROM jobs",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        let jobs = json!({
            "total": job_row.try_get::<i64, _>("total").map_err(map_err)?,
            "ready_local": job_row.try_get::<i64, _>("ready_local").map_err(map_err)?,
            "uploaded": job_row.try_get::<i64, _>("uploaded").map_err(map_err)?,
            "active": job_row.try_get::<i64, _>("active").map_err(map_err)?,
        });

        let bp_row = sqlx::query(
            "SELECT count(*)::bigint AS total, \
                    count(*) FILTER (WHERE cookies_valid)::bigint AS cookies_valid \
             FROM browser_profiles",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        let browser_profiles = json!({
            "total": bp_row.try_get::<i64, _>("total").map_err(map_err)?,
            "cookies_valid": bp_row.try_get::<i64, _>("cookies_valid").map_err(map_err)?,
        });

        Ok(json!({
            "discovery": discovery,
            "discovery_items": discovery_items,
            "jobs": jobs,
            "browser_profiles": browser_profiles,
        }))
    }
}
