//! Validate the selected STT engine before advertising a worker profile.
use super::MediaWorkerConfig;
use std::time::Duration;

impl MediaWorkerConfig {
    pub async fn validate_stt_profile(&self, profile: &str) -> Result<(), String> {
        if profile != "funasr_local" {
            return Err(format!(
                "this worker startup supports funasr_local STT, received {profile}"
            ));
        }
        if self.stt_bin.is_some() {
            return Err("funasr_local cannot use --stt-bin, whose CLI contract is Sherpa; configure --stt-url to the FunASR service".into());
        }
        let endpoint = self
            .stt_url
            .as_deref()
            .ok_or("funasr_local requires --stt-url")?;
        domain::security::validate_outbound_url(endpoint, self.allow_loopback_providers)
            .map_err(|e| format!("invalid STT URL: {e}"))?;
        let mut health = reqwest::Url::parse(endpoint).map_err(|e| e.to_string())?;
        if health.path() != "/stt" || health.query().is_some() || health.fragment().is_some() {
            return Err("FunASR endpoint must use /stt without query or fragment".into());
        }
        health.set_path("/health");
        let response = reqwest::Client::builder()
            .timeout(Duration::from_secs(5))
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|e| e.to_string())?
            .get(health)
            .send()
            .await
            .map_err(|e| format!("FunASR health unavailable: {e}"))?;
        if !response.status().is_success() {
            return Err(format!("FunASR health returned {}", response.status()));
        }
        let body: serde_json::Value = response.json().await.map_err(|e| e.to_string())?;
        if body["engine"].as_str() != Some(profile)
            || body["ready"].as_bool() != Some(true)
            || body["vad"].as_bool() != Some(true)
            || body["punctuation"].as_bool() != Some(true)
            || body["sentence_timestamp"].as_bool() != Some(true)
            || body["batch_size_s"].as_u64() != Some(30)
        {
            return Err("STT health must identify ready FunASR with VAD, punctuation and benchmarked sentence segmentation".into());
        }
        Ok(())
    }
}

pub(super) fn validate_response_identity(
    body: &serde_json::Value,
    expected: Option<&str>,
) -> Result<(), super::WorkerExecError> {
    if let Some(expected) = expected {
        if body["engine"].as_str() != Some(expected)
            || body["time_base"].as_str() != Some("relative")
            || !body["segments"].is_array()
        {
            return Err(super::WorkerExecError::Permanent {
                code: "stt_engine_mismatch",
                msg: format!(
                    "STT response must identify {expected} with relative sentence segments"
                ),
            });
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};

    async fn check(body: &str) -> Result<(), String> {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let body = body.to_string();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0; 4096];
            let n = stream.read(&mut buf).unwrap();
            assert!(String::from_utf8_lossy(&buf[..n]).starts_with("GET /health "));
            write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body).unwrap();
        });
        let mut cfg = MediaWorkerConfig::new("unused".into(), "unused".into());
        cfg.stt_url = Some(format!("http://{address}/stt"));
        let result = cfg.validate_stt_profile("funasr_local").await;
        server.join().unwrap();
        result
    }

    #[tokio::test]
    async fn accepts_benchmarked_funasr_health() {
        check(r#"{"engine":"funasr_local","ready":true,"vad":true,"punctuation":true,"sentence_timestamp":true,"batch_size_s":30}"#).await.unwrap();
    }

    #[tokio::test]
    async fn rejects_other_engine_and_incomplete_pipeline() {
        assert!(check(r#"{"engine":"sherpa","ready":true}"#).await.is_err());
        assert!(check(r#"{"engine":"funasr_local","ready":true}"#)
            .await
            .is_err());
    }

    #[tokio::test]
    async fn rejects_cli_conflict_and_missing_backend_without_fallback() {
        let mut cfg = MediaWorkerConfig::new("unused".into(), "unused".into());
        assert!(cfg.validate_stt_profile("funasr_local").await.is_err());
        cfg.stt_bin = Some("stt_sherpa_bin".into());
        cfg.stt_url = Some("http://127.0.0.1:18081/stt".into());
        assert!(cfg
            .validate_stt_profile("funasr_local")
            .await
            .unwrap_err()
            .contains("Sherpa"));
        assert!(cfg.validate_stt_profile("mock").await.is_err());
    }

    #[test]
    fn response_identity_requires_sentences_only_for_selected_backend() {
        use serde_json::json;
        let valid = json!({"engine":"funasr_local","time_base":"relative","segments":[{"start_ms":0,"end_ms":100,"text":"sentence"}]});
        assert!(validate_response_identity(&valid, Some("funasr_local")).is_ok());
        for body in [
            json!({"segments": []}),
            json!({"engine":"sherpa","time_base":"relative","segments":[]}),
            json!({"engine":"funasr_local","time_base":"absolute","segments":[]}),
            json!({"engine":"funasr_local","time_base":"relative","tokens":[]}),
        ] {
            assert!(matches!(
                validate_response_identity(&body, Some("funasr_local")),
                Err(super::super::WorkerExecError::Permanent {
                    code: "stt_engine_mismatch",
                    ..
                })
            ));
            assert!(validate_response_identity(&body, None).is_ok());
        }
    }
}
