use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use control_plane::http::ApiTokens;
use control_plane::{build_router, AppState, InMemoryStore};
use std::sync::Arc;
use tower::ServiceExt;
#[tokio::test]
async fn publish_routes_require_operator_authorization() {
    let operator = "ab".repeat(32);
    let worker = "cd".repeat(32);
    let app = build_router(
        AppState::new(Arc::new(InMemoryStore::new()))
            .with_tokens(ApiTokens::new(&operator, &worker).unwrap()),
    );
    for (method, path) in [
        ("GET", "/api/v2/deliveries/review"),
        ("POST", "/api/v2/deliveries/approve"),
    ] {
        for (token, expected) in [
            (None, StatusCode::UNAUTHORIZED),
            (Some(&worker), StatusCode::FORBIDDEN),
            (Some(&operator), StatusCode::NOT_IMPLEMENTED),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("content-type", "application/json");
            if let Some(token) = token {
                request = request.header("authorization", format!("Bearer {token}"));
            }
            let body = if method == "POST" {
                serde_json::json!({"delivery_id":1,"intent_key":"one","final_revision":0,"final_artifact_key":"one.mp4","sha256":"ab".repeat(32)}).to_string()
            } else {
                String::new()
            };
            let response = app
                .clone()
                .oneshot(request.body(Body::from(body)).unwrap())
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
    }
}
