use anyhow::{bail, Result};
use async_trait::async_trait;
use bytes::Bytes;
use overlaybd::backend::local::LocalFile;
use overlaybd::virtual_file::VirtualFile;
use overlaybd::index_file::{create_file_rw, LayerInfo, LSMTFile, RwLayout};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use tempfile::TempDir;
use tokio::sync::Notify;

struct ObservedFile {
    inner: Arc<dyn VirtualFile>,
    name: &'static str,
    events: Arc<Mutex<Vec<&'static str>>>,
    syncs: AtomicUsize,
    fail_sync: AtomicBool,
    pause_sync: AtomicBool,
    entered: Notify,
    resume: Notify,
}

impl ObservedFile {
    fn new(inner: Arc<dyn VirtualFile>, name: &'static str,
           events: Arc<Mutex<Vec<&'static str>>>) -> Arc<Self> {
        Arc::new(Self { inner, name, events, syncs: AtomicUsize::new(0),
            fail_sync: AtomicBool::new(false), pause_sync: AtomicBool::new(false),
            entered: Notify::new(), resume: Notify::new() })
    }
    fn count(&self) -> usize { self.syncs.load(Ordering::SeqCst) }
}

#[async_trait]
impl VirtualFile for ObservedFile {
    async fn read_at(&self, offset: u64, len: usize) -> Result<Bytes> {
        self.inner.read_at(offset, len).await
    }
    async fn write_at(&self, offset: u64, bytes: &[u8]) -> Result<usize> {
        self.inner.write_at(offset, bytes).await
    }
    async fn size(&self) -> Result<u64> { self.inner.size().await }
    async fn truncate(&self, size: u64) -> Result<()> { self.inner.truncate(size).await }
    async fn sync(&self) -> Result<()> {
        self.syncs.fetch_add(1, Ordering::SeqCst);
        self.events.lock().unwrap().push(self.name);
        if self.fail_sync.swap(false, Ordering::SeqCst) { bail!("injected sync failure"); }
        if self.pause_sync.swap(false, Ordering::SeqCst) {
            self.entered.notify_one();
            self.resume.notified().await;
        }
        self.inner.sync().await
    }
}

async fn fixture(dir: &TempDir) -> Result<(Arc<ObservedFile>, Arc<ObservedFile>, LSMTFile)> {
    let events = Arc::new(Mutex::new(Vec::new()));
    let data = ObservedFile::new(Arc::new(LocalFile::new(dir.path().join("body.data"))?),
                                 "data", events.clone());
    let index = ObservedFile::new(Arc::new(LocalFile::new(dir.path().join("mapping.index"))?),
                                  "index", events);
    let mut info = LayerInfo::new(data.clone(), Some(index.clone()), 1 << 20);
    info.rw_layout = RwLayout::HybridLogStructured;
    Ok((data, index, create_file_rw(info).await?))
}

#[tokio::test]
async fn hybrid_sync_tracks_mapping_changes_and_reopen() -> Result<()> {
    let dir = TempDir::new()?;
    let (data, index, file) = fixture(&dir).await?;
    file.write_at(0, &[0x31; 4096]).await?;
    file.sync().await?;
    assert_eq!((data.count(), index.count()), (1, 1));
    assert_eq!(*data.events.lock().unwrap(), ["data", "index"]);
    file.write_at(0, &[0x52; 4096]).await?;
    file.sync().await?;
    file.sync().await?;
    assert_eq!((data.count(), index.count()), (3, 1));
    file.write_at(4096, &[0x73; 4096]).await?;
    file.sync().await?;
    assert_eq!(index.count(), 2);
    file.update_vsize(2 << 20).await?;
    file.sync().await?;
    assert_eq!(index.count(), 3);
    file.discard(4096, 4096).await?;
    file.sync().await?;
    assert_eq!(index.count(), 4);
    drop(file);
    let reopened = LSMTFile::open(data.clone(), Some(index.clone()), None, vec![]).await?;
    assert_eq!(reopened.size().await?, 2 << 20);
    assert_eq!(&reopened.read_at(0, 4096).await?[..], &[0x52; 4096]);
    assert_eq!(&reopened.read_at(4096, 4096).await?[..], &[0; 4096]);
    reopened.sync().await?;
    assert_eq!(index.count(), 5);
    Ok(())
}

#[tokio::test]
async fn failed_sync_preserves_pending_index() -> Result<()> {
    let dir = TempDir::new()?;
    let (data, index, file) = fixture(&dir).await?;
    file.write_at(0, &[0x31; 4096]).await?;
    index.fail_sync.store(true, Ordering::SeqCst);
    assert!(file.sync().await.is_err());
    file.sync().await?;
    assert_eq!((data.count(), index.count()), (2, 2));
    file.sync().await?;
    assert_eq!((data.count(), index.count()), (3, 2));
    file.write_at(4096, &[0x52; 4096]).await?;
    data.fail_sync.store(true, Ordering::SeqCst);
    assert!(file.sync().await.is_err());
    assert_eq!(index.count(), 2);
    file.sync().await?;
    assert_eq!((data.count(), index.count()), (5, 3));
    Ok(())
}

#[tokio::test]
async fn update_during_sync_keeps_new_epoch_pending() -> Result<()> {
    let dir = TempDir::new()?;
    let (data, index, file) = fixture(&dir).await?;
    file.write_at(0, &[0x31; 4096]).await?;
    index.pause_sync.store(true, Ordering::SeqCst);
    let (synced, changed) = tokio::join!(file.sync(), async {
        index.entered.notified().await;
        let result = file.write_at(4096, &[0x52; 4096]).await;
        index.resume.notify_one();
        result
    });
    synced?; changed?;
    assert_eq!(index.count(), 1);
    file.sync().await?;
    assert_eq!(index.count(), 2);
    drop(file);
    let reopened = LSMTFile::open(data, Some(index), None, vec![]).await?;
    assert_eq!(&reopened.read_at(0, 4096).await?[..], &[0x31; 4096]);
    assert_eq!(&reopened.read_at(4096, 4096).await?[..], &[0x52; 4096]);
    Ok(())
}
