//! Per-team live event feed. Publishing never blocks or fails a request.

use std::time::Duration;

use serde_json::Value;
use tokio::{sync::mpsc, task::JoinHandle};
use uuid::Uuid;

use crate::state::Store;

const BATCH: usize = 100;

#[derive(Clone)]
pub struct Events(mpsc::Sender<(Uuid, String)>);

impl Events {
    /// The task ends once every sender is gone and the queue is written.
    pub fn start(store: Store) -> (Self, JoinHandle<()>) {
        let (tx, mut rx) = mpsc::channel(10_000);
        let pump = tokio::spawn(async move {
            let mut batch = Vec::with_capacity(BATCH);
            while rx.recv_many(&mut batch, BATCH).await > 0 {
                if store.publish(&batch).await.is_err() {
                    tracing::warn!(count = batch.len(), "events dropped: Redis unavailable");
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
                batch.clear();
            }
        });
        (Self(tx), pump)
    }

    pub fn publish(&self, team: Uuid, event: &Value) {
        if self.0.try_send((team, event.to_string())).is_err() {
            tracing::warn!("event dropped: queue full");
        }
    }
}
