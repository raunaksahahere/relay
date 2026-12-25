use std::{
    sync::{Arc, atomic::Ordering},
    time::Duration,
};

use anyhow::{Context, Result};
use axum::serve::ListenerExt;
use relay_gateway::{app::App, config::Settings, http, telemetry};
use tokio::{
    net::TcpListener,
    signal::unix::{SignalKind, signal},
    time::timeout,
};
use tokio_util::sync::CancellationToken;

async fn listen(address: &str) -> Result<TcpListener> {
    TcpListener::bind(address).await.with_context(|| format!("cannot listen on {address}"))
}

/// `relay-gateway health`: the container health check, so the image needs no other tools.
async fn health(address: &str) -> Result<()> {
    let port = address.rsplit(':').next().unwrap_or("8080");
    let url = format!("http://127.0.0.1:{port}/health/ready");
    let client = reqwest::Client::builder().no_proxy().timeout(Duration::from_secs(4)).build()?;
    client.get(url).send().await?.error_for_status()?;
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    if std::env::args().nth(1).as_deref() == Some("health") {
        let address =
            std::env::var("RELAY_GATEWAY_LISTEN").unwrap_or_else(|_| "0.0.0.0:8080".into());
        return health(&address).await;
    }
    let settings = Settings::from_env()?;
    telemetry::init_logs(&settings.log_level);
    let tracer = telemetry::init_tracing(&settings)?;
    let drain = settings.drain;
    let (public, internal) =
        (listen(&settings.listen).await?, listen(&settings.internal_listen).await?);
    let (app, events) = App::new(settings)?;
    let app = Arc::new(app);
    tracing::info!(
        public = %public.local_addr()?, internal = %internal.local_addr()?, "gateway started"
    );

    let stop = CancellationToken::new();
    // Without this, small streamed chunks would wait for earlier ones to be acknowledged.
    let public = public.tap_io(|tcp| drop(tcp.set_nodelay(true)));
    let internal = internal.tap_io(|tcp| drop(tcp.set_nodelay(true)));
    let servers = [
        tokio::spawn(
            axum::serve(public, http::public(app.clone()))
                .with_graceful_shutdown(stop.clone().cancelled_owned())
                .into_future(),
        ),
        tokio::spawn(
            axum::serve(internal, http::internal(app.clone()))
                .with_graceful_shutdown(stop.clone().cancelled_owned())
                .into_future(),
        ),
    ];

    let (mut term, mut int) = (signal(SignalKind::terminate())?, signal(SignalKind::interrupt())?);
    tokio::select! { _ = term.recv() => {}, _ = int.recv() => {} }
    tracing::info!("draining");
    app.draining.store(true, Ordering::Relaxed);
    stop.cancel();
    let finished = async {
        for server in servers {
            let _ = server.await;
        }
        app.tasks.close();
        app.tasks.wait().await;
    };
    if timeout(drain, finished).await.is_err() {
        // Open requests stop their provider call, settle what they used and end.
        tracing::warn!("drain limit reached: stopping open requests");
        app.abort.cancel();
        app.tasks.close();
        let _ = timeout(Duration::from_secs(5), app.tasks.wait()).await;
    }
    drop(app); // ends the event queue once it is written
    let _ = timeout(Duration::from_secs(2), events).await;
    let _ = tokio::task::spawn_blocking(move || tracer.shutdown()).await;
    Ok(())
}
