use std::net::SocketAddr;
use std::sync::Arc;

use control_plane::http::ApiTokens;
use control_plane::{build_router, AppState, ControlPlaneStore, InMemoryStore, PgStore};

#[tokio::main]
async fn main() {
    let bind = std::env::var("PGRUST_BIND").unwrap_or_else(|_| "127.0.0.1:8088".to_string());
    let addr: SocketAddr = bind.parse().expect("invalid PGRUST_BIND socket address");

    let cfg = domain::BackpressureConfig::from_env().expect("invalid scheduler settings");
    let (store, backend): (Arc<dyn ControlPlaneStore>, &str) =
        match std::env::var("PGRUST_STORE").as_deref() {
            Ok("memory") => {
                assert!(
                    addr.ip().is_loopback(),
                    "memory mode requires a loopback bind"
                );
                assert!(
                    std::env::var_os("PGRUST_DATABASE_URL").is_none(),
                    "memory mode does not accept PGRUST_DATABASE_URL"
                );
                (Arc::new(InMemoryStore::with_backpressure(cfg)), "memory")
            }
            Ok("postgres") | Err(std::env::VarError::NotPresent) => {
                let dsn = std::env::var("PGRUST_DATABASE_URL")
                    .ok()
                    .filter(|v| !v.trim().is_empty());
                let Some(dsn) = dsn else {
                    panic!("postgres mode requires PGRUST_DATABASE_URL");
                };
                let root = std::env::var_os("PGRUST_ARTIFACT_ROOT")
                    .expect("postgres mode requires PGRUST_ARTIFACT_ROOT");
                let Ok(pg) = PgStore::connect(&dsn).await else {
                    panic!("failed to connect PGRUST_DATABASE_URL");
                };
                let pg = pg
                    .with_backpressure(cfg)
                    .with_artifact_root(std::path::Path::new(&root))
                    .expect("invalid PGRUST_ARTIFACT_ROOT");
                assert!(
                    pg.verify_schema().await.is_ok(),
                    "apply PostgreSQL migrations through {:04}",
                    control_plane::store::postgres::migrations::CURRENT_SCHEMA_VERSION
                );
                let pg = match std::env::var_os("PGRUST_ARTIFACT_VOLUME_ID") {
                    Some(value) => pg.with_artifact_recovery(
                        value.to_string_lossy().parse().expect("invalid PGRUST_ARTIFACT_VOLUME_ID"),
                        std::env::var_os("PGRUST_SOURCE_ROOT").map(std::path::PathBuf::from),
                    ),
                    None => pg,
                };
                let integrity = pg.artifact_integrity(true).await.expect("startup integrity check");
                eprintln!("artifact integrity: {integrity}");
                assert_ne!(integrity["status"], "mount_mismatch", "artifact volume unavailable");
                if std::env::var("PGRUST_SERIES_ARCHIVE_REPAIR").as_deref() == Ok("1") {
                    let repair = pg.clone();
                    tokio::spawn(async move { repair.run_series_archive_repairs().await });
                }
                (Arc::new(pg), "postgres")
            }
            _ => panic!("PGRUST_STORE must be postgres or memory"),
        };

    // Unified background Doctor loop (replaces standalone reaper):
    // - every 5s: lease reap + orphan GPU/profile/attempt sweep + stuck-job rescue
    // - every PGRUST_DOCTOR_INTERVAL_SECS (default 60s): optional safe orphan artifact GC if PGRUST_DOCTOR_AUTO_GC=1
    {
        let doctor_store = Arc::clone(&store);
        let gc_interval_secs = std::env::var("PGRUST_DOCTOR_INTERVAL_SECS")
            .ok()
            .and_then(|v| v.parse::<u64>().ok())
            .unwrap_or(60)
            .max(10);
        let auto_gc = std::env::var("PGRUST_DOCTOR_AUTO_GC").as_deref() == Ok("1");
        tokio::spawn(async move {
            let mut ticker = tokio::time::interval(std::time::Duration::from_secs(5));
            let mut last_gc = std::time::Instant::now();
            loop {
                ticker.tick().await;
                let run_gc = auto_gc
                    && last_gc.elapsed() >= std::time::Duration::from_secs(gc_interval_secs);
                if run_gc {
                    last_gc = std::time::Instant::now();
                }
                if let Err(err) = doctor_store.doctor_heal(run_gc, 3600, false).await {
                    eprintln!("doctor error: {err}");
                }
            }
        });
    }

    let state = AppState::new(store);
    let state = if backend == "postgres" {
        assert!(
            addr.ip().is_loopback(),
            "use a loopback bind behind a TLS proxy"
        );
        let operator =
            std::env::var("PGRUST_OPERATOR_TOKEN").expect("PGRUST_OPERATOR_TOKEN required");
        let worker = std::env::var("PGRUST_WORKER_TOKEN").expect("PGRUST_WORKER_TOKEN required");
        state.with_tokens(
            ApiTokens::new(&operator, &worker).expect("invalid API token configuration"),
        )
    } else {
        state
    };
    let app = build_router(state);
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .expect("failed to bind TCP listener");
    let listening_addr = listener.local_addr().expect("failed to read bound address");
    println!("pgrust_v3 control_plane ({backend}) listening on http://{listening_addr}");
    axum::serve(listener, app)
        .await
        .expect("axum server terminated with error");
}
