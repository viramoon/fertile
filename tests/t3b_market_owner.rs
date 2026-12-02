//! Loopback-only finance API with the pinned finance tests' synthetic market owner.
//! The caller copies this test into an archive of the committed finance gitlink.

use axum::{Extension, Router};
use finance_api::{AppState, router_with_market_reads};
use finance_collector::line_budget::SubscriptionDemandHandle;
use std::{io::Write, net::Ipv4Addr, path::PathBuf};

mod options {
    include!("market_options.rs");

    pub(super) fn sources() -> MarketReadSources {
        let depth = DepthFrames::default();
        depth.publish(DepthFrame {
            symbol: DepthSymbol::Qqq,
            permissions: DepthPermissions {
                equity_l1_confirmed: true,
                totalview_confirmed: true,
                eds_confirmed: true,
            },
            state: DepthState::Receiving,
            request_id: Some(17),
            requested_rows: 5,
            received_at: Some(AS_OF.parse().unwrap()),
            bids: vec![DepthLevel {
                price: PRICE.parse().unwrap(),
                size: "1.2500".parse().unwrap(),
            }],
            asks: Vec::new(),
        });
        let input = Arc::new(exposure_with_gamma_grid());
        let exposure: Arc<ExposureSource> = Arc::new(move |id, as_of| {
            (id == &input.chain.underlying_id && as_of.is_none_or(|time| time == input.chain.as_of))
                .then(|| input.clone())
        });
        MarketReadSources {
            option_lines: Some(licensed::<Arc<dyn OptionLineSource>>(Arc::new(
                ReplayLines::default(),
            ))),
            depth: Some(licensed(depth)),
            exposure: Some(licensed(exposure)),
            ..Default::default()
        }
    }
}

mod flow {
    include!("option_flow.rs");

    pub(super) fn attach(sources: &mut MarketReadSources) {
        sources.flow_observations = Some(observation_source(observations()));
        sources.flow_verifications = Some(verification_source(verification(false, false)));
    }
}

mod stream {
    include!("option_flow_stream.rs");

    use axum::{Extension, extract::Path, routing::post};

    pub(super) fn fixture_routes(sources: &mut MarketReadSources) -> Router {
        let stream = Arc::new(OptionFlowStream::new(policy()).unwrap());
        sources.flow_stream = Some(Arc::clone(&stream));
        Router::new()
            .route("/fertile-fixture/observation/{sample}", post(publish))
            .layer(Extension(stream))
    }

    async fn publish(
        Extension(stream): Extension<Arc<OptionFlowStream>>,
        Path(sample): Path<u8>,
    ) -> StatusCode {
        // Fixed synthetic samples from the pinned F16 test, all inside its fixture window.
        let (con_id, second) = match sample {
            1 => (CONTRACT + 1, 4),
            2 => (CONTRACT, 5),
            3 => (CONTRACT, 3),
            4 => (CONTRACT, 8),
            _ => return StatusCode::NOT_FOUND,
        };
        stream.publish(observation(con_id, second)).unwrap();
        StatusCode::NO_CONTENT
    }
}

fn synthetic_router(state: AppState) -> Router {
    let mut sources = options::sources();
    flow::attach(&mut sources);
    let (demand, demand_receiver) = SubscriptionDemandHandle::channel();
    sources.subscription_demand = Some(demand);
    let stream_fixture = stream::fixture_routes(&mut sources);
    router_with_market_reads(state, sources)
        .merge(stream_fixture)
        // Keep the in-memory owner attached without creating a broker connection.
        .layer(Extension(demand_receiver))
}

#[tokio::test]
#[ignore = "started and stopped by the isolated fertile integration test"]
async fn serve_owner() {
    let work = std::env::current_dir().unwrap();
    let root = |name| {
        let path = PathBuf::from(std::env::var_os(name).unwrap());
        assert!(path.canonicalize().unwrap().starts_with(&work));
        path
    };
    let state = AppState {
        data_root: root("FERTILE_DATA_ROOT"),
        research_root: root("FERTILE_RESEARCH_ROOT"),
    };
    let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
        .await
        .unwrap();
    let mut terminate =
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).unwrap();
    println!("T3B_OWNER_LISTENING={}", listener.local_addr().unwrap());
    std::io::stdout().flush().unwrap();
    axum::serve(listener, synthetic_router(state))
        .with_graceful_shutdown(async move {
            terminate.recv().await;
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn synthetic_router_attaches_demand_and_stream() {
    use axum::{
        body::{Body, to_bytes},
        http::{Request, StatusCode},
    };
    use tower::ServiceExt;

    let root = tempfile::tempdir().unwrap();
    let router = synthetic_router(AppState {
        data_root: root.path().join("data"),
        research_root: root.path().join("research"),
    });
    let get = |path| {
        router
            .clone()
            .oneshot(Request::get(path).body(Body::empty()).unwrap())
    };
    let demand = get("/api/v1/market/subscriptions/demand").await.unwrap();
    assert_eq!(demand.status(), StatusCode::OK);
    let json = |body| async {
        serde_json::from_slice::<serde_json::Value>(&to_bytes(body, 16_384).await.unwrap()).unwrap()
    };
    assert_eq!(json(demand.into_body()).await["state"], "enabled");

    let publish = router
        .clone()
        .oneshot(
            Request::post("/fertile-fixture/observation/2")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(publish.status(), StatusCode::NO_CONTENT);
    let snapshot = get(concat!(
        "/api/v1/options/flow/snapshot?con_id=42",
        "&start=2025-03-07T16:00:00Z&end=2025-03-07T16:00:10Z"
    ))
    .await
    .unwrap();
    assert_eq!(snapshot.status(), StatusCode::OK);
    let snapshot = json(snapshot.into_body()).await;
    assert_eq!(
        snapshot["snapshot"]["items"][0]["clue"]["observed_at"],
        "2025-03-07T16:00:05Z"
    );
}
