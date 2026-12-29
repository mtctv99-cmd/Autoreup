use super::{ApiError, AppState, StoreError};
use crate::models::SttProfile;
use axum::{
    extract::{Query, State},
    Json,
};
use serde::Deserialize;
use serde_json::{json, Value};

const PREFIX: &str = "specialized-24/";
const POOLS: &[(&str, i32, i32)] = &[
    ("job_init", 1, 2),
    ("download", 2, 4),
    ("watermark", 2, 4),
    ("audio_chunk", 2, 4),
    ("stt", 2, 4),
    ("translate", 6, 12),
    ("tts", 3, 6),
    ("clean_chunk", 1, 1),
    ("separate_audio", 1, 1),
    ("overlay_chunk", 2, 4),
    ("final_concat", 1, 2),
    ("thumbnail", 1, 2),
];

fn profile_node() -> Result<Option<String>, StoreError> {
    let read = |key| std::env::var_os(key).unwrap_or_default();
    let profile = read("PGRUST_POOL_PROFILE");
    if profile.is_empty() {
        return Ok(None);
    }
    let node = read("PGRUST_NODE_ID").into_string().unwrap_or_default();
    let auto = read("PGRUST_AUTOSCALE");
    if profile != "specialized-24"
        || !read("PGRUST_POOLS").is_empty()
        || (!auto.is_empty() && auto != "0")
        || node.is_empty()
        || node.len() > 60
        || !node
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
    {
        return Err(StoreError::InvalidInput(
            "invalid single-host pool configuration".into(),
        ));
    }
    Ok(Some(node))
}

fn visible(rows: &mut Vec<Value>, host: Option<&str>) {
    rows.retain_mut(|row| {
        let Some(stage) = row["stage"].as_str() else {
            return false;
        };
        let Some(role) = stage.strip_prefix(PREFIX) else {
            return host.is_none();
        };
        let Some(node) = host else {
            return false;
        };
        if (row["node_id"] != "*" && row["node_id"] != node) || !POOLS.iter().any(|p| p.0 == role) {
            return false;
        }
        let name = Value::String(role.to_owned());
        row["stage"] = name;
        true
    });
}

#[derive(Deserialize)]
pub(super) struct StatusQuery {
    #[serde(default)]
    node_id: String,
    #[serde(default)]
    stt_profile: SttProfile,
}
pub(super) async fn status(
    State(state): State<AppState>,
    Query(q): Query<StatusQuery>,
) -> Result<Json<Value>, ApiError> {
    let host = profile_node()?;
    let mut data = state
        .store
        .scheduler_status(&q.node_id, q.stt_profile.as_str())
        .await?;
    data["discovery"] = discovery::health::status();
    if let Some(rows) = data["scale"].as_array_mut() {
        visible(rows, host.as_deref());
    }
    if let Some(node) = host {
        data["pool_node_id"] = json!(node);
        data["pool_profile"] = json!("specialized-24");
        data["autoscale"] = json!(false);
        data["controllable_roles"] = json!(POOLS.iter().map(|p| p.0).collect::<Vec<_>>());
        for &(role, initial, max) in POOLS {
            data["pool_bounds"][role] = json!([0, initial, max]);
            data["pool_stages"][role] = if role == "job_init" {
                json!([role, "metadata"])
            } else {
                json!([role])
            };
        }
    }
    Ok(Json(data))
}
pub(super) async fn scale(State(state): State<AppState>) -> Result<Json<Vec<Value>>, ApiError> {
    let mut rows = state.store.scheduler_scale().await?;
    visible(&mut rows, profile_node()?.as_deref());
    Ok(Json(rows))
}
#[derive(Deserialize)]
pub(super) struct Scale {
    node_id: Option<String>,
    stage: String,
    #[serde(alias = "desired_scale")]
    desired: i32,
}
pub(super) async fn set_scale(
    State(state): State<AppState>,
    Json(q): Json<Scale>,
) -> Result<Json<Value>, ApiError> {
    let node = q.node_id.as_deref().unwrap_or("*");
    let stage = q.stage.as_str();
    if !(node == "*"
        || (!node.is_empty()
            && node.len() <= 100
            && node
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))))
        || !(-1..=64).contains(&q.desired)
        || !(matches!(stage, "mixed" | "cpu" | "gpu" | "render" | "upload")
            || (stage != "publish" && domain::PIPELINE_STAGES.iter().any(|s| s.as_str() == stage)))
    {
        return Err(StoreError::InvalidInput(
            "invalid node, stage or desired worker count (-1..64)".into(),
        )
        .into());
    }
    let key = if let Some(host) = profile_node()? {
        if (node != "*" && node != host.as_str())
            || !POOLS.iter().any(|p| p.0 == stage && q.desired <= p.2)
        {
            return Err(StoreError::InvalidInput(
                "invalid specialized-24 node, role or count (use job_init for metadata)".into(),
            )
            .into());
        }
        format!("{PREFIX}{stage}")
    } else {
        stage.to_owned()
    };
    let mut row = state
        .store
        .set_scheduler_scale(node, &key, q.desired)
        .await?;
    if key != stage {
        row["stage"] = json!(stage);
    }
    Ok(Json(row))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn isolate_legacy_overrides() {
        let mut rows = vec![
            json!({"node_id":"*","stage":"translate","desired":1}),
            json!({"node_id":"*","stage":"specialized-24/translate","desired":8}),
        ];
        let mut legacy = rows.clone();
        visible(&mut legacy, None);
        assert_eq!(legacy, vec![rows[0].clone()]);
        visible(&mut rows, Some("local"));
        assert_eq!(
            rows,
            vec![json!({"node_id":"*","stage":"translate","desired":8})]
        );
    }
}
