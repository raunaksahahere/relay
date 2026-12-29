//! The long-lived objects, wired once per process.

use std::{
    collections::HashMap,
    num::NonZeroUsize,
    sync::{Arc, Mutex, atomic::AtomicBool},
    time::Instant,
};

use anyhow::Result;
use lru::LruCache;
use sqlx::PgPool;
use tokio::sync::Semaphore;
use tokio::task::JoinHandle;
use tokio_util::{sync::CancellationToken, task::TaskTracker};
use uuid::Uuid;

use crate::{
    config::Settings, crypto::Secrets, db, events::Events, providers::Providers,
    snapshot::ConfigStore, state::Store,
};

pub struct App {
    pub settings: Settings,
    pub db: PgPool,
    pub store: Store,
    pub secrets: Secrets,
    pub configs: ConfigStore,
    pub prompts: crate::prompts::Versions,
    pub providers: Providers,
    pub events: Events,
    /// Requests and settlements in flight. Shutdown waits for them.
    pub tasks: TaskTracker,
    /// One permit per request in flight, so a burst cannot take unbounded memory.
    pub(crate) slots: Arc<Semaphore>,
    /// One permit per kilobyte of request bodies above the ordinary limit.
    pub(crate) image_memory: Arc<Semaphore>,
    /// Checking an image takes a processor core for a moment, so only so many at once.
    pub(crate) decoders: Arc<Semaphore>,
    /// Cancelled when draining takes too long: open requests then settle and stop.
    pub abort: CancellationToken,
    pub draining: AtomicBool,
    pub(crate) last_used: Mutex<LruCache<Uuid, Instant>>,
    pub(crate) rejections: Mutex<(i64, HashMap<Uuid, u32>)>,
}

impl App {
    pub fn new(settings: Settings) -> Result<(Self, JoinHandle<()>)> {
        let pool = db::connect(&settings.database_url, settings.db_pool_size)?;
        let store = Store::connect(&settings)?;
        let (events, pump) = Events::start(store.clone());
        let secrets =
            Secrets::new(&settings.secret_key, &settings.encryption_keys, &settings.internal_key)?;
        let app = Self {
            configs: ConfigStore::new(pool.clone()),
            prompts: crate::prompts::Versions::new(pool.clone()),
            providers: Providers::new(&settings, store.clone())?,
            db: pool,
            slots: Arc::new(Semaphore::new(settings.max_in_flight)),
            image_memory: Arc::new(Semaphore::new(settings.image_memory_bytes / 1000)),
            decoders: Arc::new(Semaphore::new(
                std::thread::available_parallelism().map_or(2, std::num::NonZero::get),
            )),
            store,
            secrets,
            events,
            tasks: TaskTracker::new(),
            abort: CancellationToken::new(),
            draining: AtomicBool::new(false),
            last_used: Mutex::new(LruCache::new(NonZeroUsize::new(10_000).expect("positive"))),
            rejections: Mutex::new((0, HashMap::new())),
            settings,
        };
        Ok((app, pump))
    }
}
