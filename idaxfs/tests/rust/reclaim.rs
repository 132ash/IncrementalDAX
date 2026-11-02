use anyhow::{bail, Result};
use incremental_dax::{
    background::PreparationQueue,
    catalog::{LayerCatalog, LayerId},
    repository::ViewRepository,
    shared_pages::SharedPageStore,
    sources::{LayerSource, PagePreparer},
    view::{Address, ViewIndex},
};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    sync::{mpsc, Arc, Barrier, Condvar, Mutex},
    time::Duration,
};

struct Source {
    gate: Arc<(Mutex<bool>, Condvar)>,
    started: mpsc::Sender<u64>,
    calls: Arc<Mutex<Vec<u64>>>,
}
impl LayerSource for Source {
    fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
        self.calls.lock().unwrap().push(offset);
        self.started.send(offset)?;
        if offset == 0 {
            let (lock, ready) = &*self.gate;
            let (open, _) = ready
                .wait_timeout_while(lock.lock().unwrap(), Duration::from_secs(5), |v| !*v)
                .unwrap();
            if !*open {
                bail!("source timeout")
            }
        }
        if offset == 3 * 4096 {
            bail!("injected network read error")
        }
        Ok(vec![(offset / 4096 + 17) as u8; length])
    }
}
fn encoded(catalog: &LayerCatalog, path: &std::path::Path) -> Result<LayerId> {
    fs::write(path, b"source descriptor")?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o444))?;
    catalog.register_encoded("delayed", path, 4 * 4096, "test-remote")
}
fn release(gate: &Arc<(Mutex<bool>, Condvar)>) {
    *gate.0.lock().unwrap() = true;
    gate.1.notify_all();
}

#[test]
fn failed_preparation_can_retry_while_old_ticket_is_retained() -> Result<()> {
    use std::sync::atomic::{AtomicUsize, Ordering};
    struct Transient(Arc<AtomicUsize>);
    impl LayerSource for Transient {
        fn read(&self, _: u64, length: usize) -> Result<Vec<u8>> {
            if self.0.fetch_add(1, Ordering::SeqCst) == 0 {
                bail!("temporary source error");
            }
            Ok(vec![71; length])
        }
    }
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let id = encoded(&catalog, &tmp.path().join("source"))?;
    let prep = Arc::new(PagePreparer::new(catalog)?);
    let calls = Arc::new(AtomicUsize::new(0));
    prep.attach(id, Arc::new(Transient(calls.clone())))?;
    let queue = PreparationQueue::new(SharedPageStore::new(prep), 1, 1)?;
    let view = ViewIndex::empty(4096).apply(0, 4096, Address::Layer { id, offset: 0 })?;
    let failed = queue.submit(&view, 0, 1)?;
    assert!(failed.wait(Duration::from_secs(2)).is_err());
    let retried = queue.submit(&view, 0, 1)?;
    let ready = retried.wait(Duration::from_secs(2))?;
    assert_eq!(fs::read(&ready.region().path)?, vec![71; 4096]);
    assert!(failed.wait(Duration::from_secs(2)).is_err());
    assert_eq!(calls.load(Ordering::SeqCst), 2);
    assert_eq!(queue.stats().outstanding, 0);
    Ok(())
}

#[test]
fn bounded_single_flight_cancellation_and_gc_leases() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let id = encoded(&catalog, &tmp.path().join("source"))?;
    let prep = Arc::new(PagePreparer::new(catalog.clone())?);
    let gate = Arc::new((Mutex::new(false), Condvar::new()));
    let (started, event) = mpsc::channel();
    let calls = Arc::new(Mutex::new(Vec::new()));
    prep.attach(
        id,
        Arc::new(Source {
            gate: gate.clone(),
            started,
            calls: calls.clone(),
        }),
    )?;
    let queue = PreparationQueue::new(SharedPageStore::new(prep), 1, 2)?;
    let view = ViewIndex::empty(4 * 4096).apply(0, 4 * 4096, Address::Layer { id, offset: 0 })?;
    let first = queue.submit(&view, 0, 7)?;
    assert_eq!(event.recv_timeout(Duration::from_secs(2))?, 0);
    let other = queue.submit(&view, 0, 8)?;
    let third = queue.submit(&view, 0, 9)?;
    assert_eq!(queue.stats().submitted, 1);
    assert!(first.wait(Duration::from_millis(1)).is_err());
    let canceled = queue.submit(&view, 4096, 7)?;
    assert!(queue.submit(&view, 8192, 7).is_err());
    canceled.cancel();
    assert_eq!(queue.stats().outstanding, 1);
    let next = queue.submit(&view, 8192, 7)?;
    first.cancel(); // other consumers still need the one shared computation
    let repo = ViewRepository::new(catalog.clone())?;
    assert!(!repo.collect()?.contains(&id)); // does not wait for source completion
    release(&gate);
    let a = other.wait(Duration::from_secs(2))?;
    let b = third.wait(Duration::from_secs(2))?;
    assert!(Arc::ptr_eq(&a, &b));
    assert_eq!(other.generation, 8);
    assert_eq!(
        next.wait(Duration::from_secs(2))?.region().page.offset,
        8192
    );
    assert_eq!(*calls.lock().unwrap(), vec![0, 8192]);
    assert_eq!(queue.stats().canceled, 1);
    drop((a, b, other, third, next, queue));
    assert!(repo.collect()?.contains(&id));
    Ok(())
}

#[test]
fn concurrent_last_cancel_and_resubscribe_keeps_new_consumer() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let id = encoded(&catalog, &tmp.path().join("source"))?;
    let prep = Arc::new(PagePreparer::new(catalog)?);
    let gate = Arc::new((Mutex::new(false), Condvar::new()));
    let (started, event) = mpsc::channel();
    prep.attach(
        id,
        Arc::new(Source {
            gate: gate.clone(),
            started,
            calls: Arc::new(Mutex::new(Vec::new())),
        }),
    )?;
    let queue = PreparationQueue::new(SharedPageStore::new(prep), 1, 2)?;
    let view = ViewIndex::empty(8192).apply(0, 8192, Address::Layer { id, offset: 0 })?;
    let running = queue.submit(&view, 0, 1)?;
    assert_eq!(event.recv_timeout(Duration::from_secs(2))?, 0);
    let mut pending = queue.submit(&view, 4096, 1)?;
    let barrier = Barrier::new(2);
    let (send, receive) = mpsc::channel::<incremental_dax::background::Ticket>();
    std::thread::scope(|scope| -> Result<()> {
        let barrier = &barrier;
        scope.spawn(move || {
            while let Ok(ticket) = receive.recv() {
                barrier.wait();
                ticket.cancel();
                barrier.wait();
            }
        });
        for generation in 2..514 {
            send.send(pending)?;
            barrier.wait();
            let next = queue.submit(&view, 4096, generation);
            barrier.wait();
            pending = next?;
            // Whichever operation won, the new subscriber must still own a
            // pending job. Cancellation may only remove an unobserved job.
            assert!(pending.poll().is_none());
        }
        drop(send);
        // A running job keeps its identity even across a period with no
        // consumers. A new subscriber must receive its immutable result.
        running.cancel();
        let running = queue.submit(&view, 0, 514)?;
        release(&gate);
        running.wait(Duration::from_secs(2))?;
        assert_eq!(
            pending.wait(Duration::from_secs(2))?.region().page.offset,
            4096
        );
        Ok(())
    })
}

#[test]
fn unrelated_completion_composite_identity_and_errors() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let id = encoded(&catalog, &tmp.path().join("source"))?;
    let raw = tmp.path().join("raw");
    fs::write(&raw, vec![99; 4096])?;
    fs::set_permissions(&raw, fs::Permissions::from_mode(0o444))?;
    let raw_id = catalog.register_layer("raw", &raw)?;
    let prep = Arc::new(PagePreparer::new(catalog.clone())?);
    let gate = Arc::new((Mutex::new(false), Condvar::new()));
    let (started, event) = mpsc::channel();
    let calls = Arc::new(Mutex::new(Vec::new()));
    prep.attach(
        id,
        Arc::new(Source {
            gate: gate.clone(),
            started,
            calls,
        }),
    )?;
    let store = SharedPageStore::new(prep);
    let queue = PreparationQueue::new(store.clone(), 2, 4)?;
    let slow = ViewIndex::empty(4096).apply(0, 2048, Address::Layer { id, offset: 0 })?;
    let other_parent = slow.apply(
        2048,
        2048,
        Address::Layer {
            id: raw_id,
            offset: 2048,
        },
    )?;
    assert_ne!(
        PagePreparer::request_page(&slow, 0)?.0,
        PagePreparer::request_page(&other_parent, 0)?.0
    );
    let delayed = queue.submit(&slow, 0, 1)?;
    assert_eq!(event.recv_timeout(Duration::from_secs(2))?, 0);
    let fast = ViewIndex::empty(4096).apply(
        0,
        4096,
        Address::Layer {
            id: raw_id,
            offset: 0,
        },
    )?;
    let fast_ticket = queue.submit(&fast, 0, 1)?;
    assert_eq!(
        fast_ticket
            .wait(Duration::from_secs(2))?
            .region()
            .page
            .layer,
        raw_id
    );
    assert!(delayed.poll().is_none());
    // An independent checkpoint can complete while the old source task waits.
    let mut parent = incremental_dax::instance::Instance::create(
        tmp.path().join("instance"),
        slow.clone(),
        store,
    )?;
    parent.write(0, &[42; 4096])?;
    parent.seal()?;
    assert_eq!(parent.read(0, 4096)?, vec![42; 4096]);
    assert!(delayed.poll().is_none());
    let error = ViewIndex::empty(4096).apply(
        0,
        4096,
        Address::Layer {
            id,
            offset: 3 * 4096,
        },
    )?;
    let failed = queue.submit(&error, 0, 1)?;
    let failed_too = queue.submit(&error, 0, 2)?;
    assert!(failed
        .wait(Duration::from_secs(2))
        .err()
        .unwrap()
        .to_string()
        .contains("network"));
    assert!(failed_too.wait(Duration::from_secs(2)).is_err());
    release(&gate);
    let output = delayed.wait(Duration::from_secs(2))?;
    let bytes = fs::read(&output.region().path)?;
    assert_eq!(&bytes[..2048], &[17; 2048]);
    assert_eq!(&bytes[2048..], &[0; 2048]);
    assert_eq!(parent.read(0, 4096)?, vec![42; 4096]);
    Ok(())
}

#[cfg(feature = "overlaybd")]
#[test]
fn compressed_page_uses_the_same_background_pipeline() -> Result<()> {
    use overlaybd::{
        backend::local::LocalFile,
        virtual_file::VirtualFile,
        zfile::{zfile_compress, CompressArgs, CompressOptions},
    };
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let plain = tmp.path().join("plain");
    let zipped = tmp.path().join("compressed");
    fs::write(&plain, [83; 4096])?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let output = Arc::new(LocalFile::open_rw(&zipped, true)?);
        zfile_compress(
            Arc::new(LocalFile::open_ro(&plain)?),
            output.clone(),
            &CompressArgs::new(CompressOptions::new(CompressOptions::LZ4, 4096, 0)),
        )
        .await?;
        output.sync().await?;
        anyhow::Ok(())
    })?;
    fs::set_permissions(&zipped, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_encoded("compressed", &zipped, 4096, "zfile")?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
    let queue = PreparationQueue::new(store, 2, 2)?;
    let view = ViewIndex::empty(4096).apply(0, 4096, Address::Layer { id, offset: 0 })?;
    let first = queue.submit(&view, 0, 1)?;
    let second = queue.submit(&view, 0, 2)?;
    let a = first.wait(Duration::from_secs(2))?;
    let b = second.wait(Duration::from_secs(2))?;
    assert!(Arc::ptr_eq(&a, &b));
    assert_eq!(fs::read(&a.region().path)?, vec![83; 4096]);
    assert_eq!(queue.stats().submitted, 1);
    Ok(())
}
