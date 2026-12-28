use super::AppState;
use axum::{
    extract::{Request, State},
    http::{header, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
};

#[derive(Clone)]
pub struct ApiTokens {
    operator: [u8; 64],
    worker: [u8; 64],
}

impl ApiTokens {
    pub fn new(operator: &str, worker: &str) -> Result<Self, &'static str> {
        fn token(value: &str) -> Option<[u8; 64]> {
            value
                .bytes()
                .all(|b| b.is_ascii_hexdigit())
                .then(|| value.as_bytes().try_into().ok())
                .flatten()
        }
        match (token(operator), token(worker)) {
            (Some(operator), Some(worker)) if operator != worker => Ok(Self { operator, worker }),
            _ => Err("operator and worker tokens must be distinct 64-character hex values"),
        }
    }
}

pub(super) async fn authorize(
    State(state): State<AppState>,
    mut request: Request,
    next: Next,
) -> Response {
    use subtle::ConstantTimeEq;

    if let Some(tokens) = &state.tokens {
        let headers = request.headers().get_all(header::AUTHORIZATION);
        let mut values = headers.iter();
        let bearer = values
            .next()
            .filter(|_| values.next().is_none())
            .and_then(|value| value.as_bytes().strip_prefix(b"Bearer "))
            .and_then(|token| <&[u8; 64]>::try_from(token).ok());
        let api_key_hdr = request
            .headers()
            .get("x-api-key")
            .and_then(|v| <&[u8; 64]>::try_from(v.as_bytes()).ok());
        let ws_query_key = if request.uri().path().starts_with("/ws/") {
            request.uri().query().and_then(|q| {
                q.split('&')
                    .filter_map(|kv| kv.split_once('='))
                    .find(|(k, _)| *k == "api_key")
                    .and_then(|(_, v)| <&[u8; 64]>::try_from(v.as_bytes()).ok())
            })
        } else {
            None
        };
        let supplied = bearer.or(api_key_hdr).or(ws_query_key);
        let Some(token) = supplied else {
            return (
                StatusCode::UNAUTHORIZED,
                [(header::WWW_AUTHENTICATE, "Bearer")],
            )
                .into_response();
        };
        let operator = bool::from(token.ct_eq(&tokens.operator));
        let worker = bool::from(token.ct_eq(&tokens.worker));
        if !operator && !worker {
            return (
                StatusCode::UNAUTHORIZED,
                [(header::WWW_AUTHENTICATE, "Bearer")],
            )
                .into_response();
        }
        let shared_status = request.method() == axum::http::Method::GET
            && request.uri().path() == "/api/v2/worker-pool/status";
        if !shared_status && worker != request.uri().path().starts_with("/internal/workers/") {
            return StatusCode::FORBIDDEN.into_response();
        }
        request.headers_mut().remove(header::AUTHORIZATION);
    }
    next.run(request).await
}
