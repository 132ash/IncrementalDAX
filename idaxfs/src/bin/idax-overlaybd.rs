//! Local test/runtime bridge: standard NBD block I/O and a separate control
//! socket. Neither channel knows about ext4, KVM addresses or the layer catalog.
use anyhow::{ensure, Context, Result};
use incremental_dax::overlay_upper::{recover_seal, OverlayUpper, SealedUpper};
use serde::Serialize;
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, BufWriter, Read, Write},
    os::{
        fd::AsRawFd,
        unix::net::{UnixListener, UnixStream},
    },
    path::PathBuf,
    sync::Arc,
    time::Instant,
};

#[path = "support/memory_save.rs"]
mod memory_save;
use memory_save::{MemorySave, Task as MemoryTask};
use tokio::sync::Mutex;
#[cfg(feature = "ublk")]
#[path = "support/ublk.rs"]
mod ublk;
#[cfg(feature = "ublk")]
#[path = "support/native.rs"]
mod native;

#[derive(Default, Serialize)]
struct RequestStats {
    batches: u64,
    requests: u64,
    merged_writes: u64,
    read_ns: u64,
    write_ns: u64,
    read_bytes: u64,
    write_bytes: u64,
    flush_ns: u64,
    lock_wait_ns: u64,
    dependency_wait_ns: u64,
}

// Identity is constant for an epoch. The optional wire representation avoids
// repeating its owner path for every page; persistent recovery formats stay
// unchanged and old clients still receive complete Receipt objects.
fn receipt_values(pages: &[incremental_dax::overlay_upper::Receipt], compact: bool) -> Value {
    if compact {
        json!(pages
            .iter()
            .map(|p| (p.logical, p.offset, p.allocation_generation, p.sequence))
            .collect::<Vec<_>>())
    } else {
        json!(pages)
    }
}
fn sealed_value(
    sealed: &incremental_dax::overlay_upper::SealedUpper,
    compact: bool,
) -> Result<Value> {
    Ok(
        json!({"path": sealed.path, "fence": sealed.fence, "layout_revision": sealed.layout_revision,
        "pages": receipt_values(&sealed.pages, compact), "compact_receipts": compact,
        "body_copy_bytes": sealed.body_copy_bytes, "index_trailer_bytes": sealed.index_trailer_bytes}),
    )
}

struct Backend {
    runtime: tokio::runtime::Runtime,
    upper: OverlayUpper,
    prepared: Option<OverlayUpper>,
    sealed: Option<SealedUpper>,
    last_sealed: Option<SealedUpper>,
    retired: Option<std::thread::JoinHandle<()>>,
    directory: PathBuf,
    owner: String,
    session: String,
    stats: RequestStats,
    memory: Option<Arc<MemorySave>>,
    publisher: memory_save::Publisher,
}

fn new_session() -> Result<String> {
    let mut bytes = [0u8; 16];
    fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

fn publish_epoch(directory: &std::path::Path, epoch: u64) -> Result<()> {
    let mut file = fs::File::create(directory.join("active.pending"))?;
    serde_json::to_writer(&mut file, &epoch)?;
    file.sync_all()?;
    fs::rename(
        directory.join("active.pending"),
        directory.join("active.json"),
    )?;
    fs::File::open(directory)?.sync_all()?;
    Ok(())
}

impl Backend {
    fn cursor(&self) -> Value {
        json!({"identity": self.upper.identity(), "session": self.session,
               "sequence": self.upper.sequence()})
    }

    fn layout_cursor(&self) -> Value {
        json!({"identity": self.upper.identity(), "session": self.session,
               "revision": self.upper.layout_revision()})
    }

    // Reserve the next owner/files while the old epoch is still abortable.
    fn next_upper(&self) -> Result<OverlayUpper> {
        let epoch = self.upper.identity().epoch + 1;
        let path = self.directory.join(format!("epoch-{epoch}"));
        let next = if path.exists() {
            self.runtime.block_on(OverlayUpper::reopen(&path, 256))?
        } else {
            self.runtime.block_on(OverlayUpper::create(
                &path,
                &self.owner,
                epoch,
                self.upper.length(),
                256,
            ))?
        };
        ensure!(
            next.identity().epoch == epoch
                && next.identity().owner.as_ref() == self.owner
                && next.delta().is_empty(),
            "unexpected unpublished next upper"
        );
        Ok(next)
    }

    fn control(&mut self, request: Value) -> Result<Value> {
        let compact = request["compact_receipts"].as_bool().unwrap_or(false);
        let descriptor = request["descriptor"].as_bool().unwrap_or(false);
        match request["operation"].as_str().context("missing operation")? {
            "memory_preload" => memory_save::execute(
                &self.publisher,
                std::path::Path::new(request["catalog"].as_str().context("missing catalog")?),
                incremental_dax::publication::Request::Preload {
                    base: request["base"].as_str().context("missing base")?.into(),
                },
            ),
            "memory_identity" => {
                Ok(json!({"identity":self.upper.identity(), "length":self.upper.length()}))
            }
            "memory_status" => {
                let mut status = self.memory.as_ref().context("no memory task")?.status();
                if status["state"] == "durable" {
                    status["service_confirmed_ns"] = memory_save::now().into();
                }
                Ok(status)
            }
            "memory_retry" => {
                let old = self.memory.as_ref().context("no memory task")?;
                ensure!(
                    request["request_id"].as_str() == Some(&old.task.request_id),
                    "stale memory retry"
                );
                if old.status()["state"] == "failed" {
                    self.memory = Some(MemorySave::start_with_publisher(
                        old.path.clone(),
                        self.directory.clone(),
                        None,
                        self.publisher.clone(),
                    )?);
                }
                Ok(self.memory.as_ref().unwrap().status())
            }
            "memory_cut" => {
                let source = PathBuf::from(request["task"].as_str().context("missing task path")?);
                let task: MemoryTask = serde_json::from_slice(&fs::read(&source)?)?;
                task.validate()?;
                if let Some(old) = &self.memory {
                    if old.task.request_id == task.request_id {
                        ensure!(
                            serde_json::to_value(&old.task)? == serde_json::to_value(&task)?,
                            "memory replay changed"
                        );
                        return Ok(
                            json!({"identity":self.upper.identity(), "path":self.upper.path()}),
                        );
                    }
                    old.wait()?;
                }
                ensure!(
                    task.epoch == self.upper.identity().epoch
                        && task.length == self.upper.length()
                        && self.sealed.is_none(),
                    "stale memory cut"
                );
                let next = self
                    .prepared
                    .take()
                    .context("prepare the next upper before memory cut")?;
                let path = self.directory.join(format!("memory-{}.json", task.epoch));
                memory_save::save(&path, &task)?;
                memory_save::save(&self.directory.join("memory-current.json"), &path)?;
                publish_epoch(&self.directory, task.epoch + 1)?;
                let old = std::mem::replace(&mut self.upper, next);
                self.memory = Some(MemorySave::start_with_publisher(
                    path,
                    self.directory.clone(),
                    Some(old),
                    self.publisher.clone(),
                )?);
                Ok(
                    json!({"identity":self.upper.identity(), "path":self.upper.path(), "q_created_during_cut":0}),
                )
            }
            "metrics" => Ok(
                json!({"process_id":std::process::id(),"requests": self.stats,
                "flush": self.upper.flush_stats(), "writes": self.upper.write_stats(),
                "layout_revision": self.upper.layout_revision(), "layout_chunks": self.upper.chunk_count(),
                "write_sequence": self.upper.sequence(), "durable_sequence": self.upper.durable_sequence(),
                "epoch": self.upper.identity().epoch}),
            ),
            "status" => Ok(
                json!({"identity": self.upper.identity(), "sequence": self.upper.sequence(),
                "length": self.upper.length(), "pages": receipt_values(&self.upper.delta(), compact), "compact_receipts": compact, "path": self.upper.path(),
                "sealed": self.sealed, "cursor": self.cursor(),
                "layout_cursor": self.layout_cursor(), "layout_revision": self.upper.layout_revision()}),
            ),
            "layout_changes" => {
                if request["compact_directory"].as_bool().unwrap_or(false) {
                    self.upper.compact_directory()?;
                }
                let cursor = &request["cursor"];
                let since = if cursor.is_null() {
                    0
                } else {
                    cursor["revision"]
                        .as_u64()
                        .context("invalid layout cursor revision")?
                };
                let reset = cursor.is_null()
                    || cursor["session"].as_str() != Some(self.session.as_str())
                    || cursor["identity"] != serde_json::to_value(self.upper.identity())?
                    || since > self.upper.layout_revision();
                let chunks = self.upper.layout_since(if reset { 0 } else { since })?;
                Ok(
                    json!({"identity": self.upper.identity(), "sequence": self.upper.sequence(),
                    "durable_sequence": self.upper.durable_sequence(), "length": self.upper.length(),
                    "path": self.upper.path(), "chunks": chunks, "chunk_pages": 64,
                    "layout_revision": self.upper.layout_revision(), "layout_cursor": self.layout_cursor(),
                    "from_revision": if reset { 0 } else { since }, "reset": reset,
                    "receipt_pages": self.upper.receipt_count(), "layout_chunks": self.upper.chunk_count(),
                    "sealed": self.sealed.is_some()}),
                )
            }
            "receipt_changes" => {
                let cursor = &request["cursor"];
                let since = if cursor.is_null() {
                    0
                } else {
                    cursor["sequence"]
                        .as_u64()
                        .context("invalid receipt cursor sequence")?
                };
                let reset = cursor.is_null()
                    || cursor["session"].as_str() != Some(self.session.as_str())
                    || cursor["identity"] != serde_json::to_value(self.upper.identity())?
                    || since > self.upper.sequence();
                let pages = if reset {
                    self.upper.delta()
                } else {
                    self.upper.delta_since(since)?
                };
                Ok(
                    json!({"identity": self.upper.identity(), "sequence": self.upper.sequence(),
                    "length": self.upper.length(), "pages": receipt_values(&pages, compact), "compact_receipts": compact, "path": self.upper.path(),
                    "sealed": self.sealed.is_some(), "cursor": self.cursor(), "reset": reset,
                    "receipt_pages": self.upper.receipt_count()}),
                )
            }
            "flush" => {
                if let Some(memory) = &self.memory {
                    memory.wait()?;
                }
                Ok(serde_json::to_value(
                    self.runtime.block_on(self.upper.flush())?,
                )?)
            }
            "seal" => {
                let requested = request["epoch"].as_u64().context("missing epoch")?;
                if requested < self.upper.identity().epoch {
                    // A controller may restart after rotation but before the
                    // guest ACK. Replay the terminal old object, never reopen
                    // it as an active writer or change the current epoch.
                    let old = if descriptor
                        && self
                            .last_sealed
                            .as_ref()
                            .is_some_and(|s| s.fence.identity.epoch == requested)
                    {
                        self.last_sealed.as_ref().unwrap().clone()
                    } else {
                        if let Some(retired) = self.retired.take() {
                            retired
                                .join()
                                .map_err(|_| anyhow::anyhow!("metadata retirement failed"))?;
                        }
                        self.runtime.block_on(recover_seal(
                            self.directory.join(format!("epoch-{requested}")),
                        ))?
                    };
                    ensure!(
                        old.fence.identity.owner.as_ref() == self.owner
                            && old.fence.identity.epoch == requested
                            && request["sequence"].as_u64() == Some(old.fence.sequence),
                        "stale terminal fence"
                    );
                    ensure!(
                        request["layout_revision"].is_null()
                            || request["layout_revision"].as_u64() == Some(old.layout_revision),
                        "stale terminal layout revision"
                    );
                    let mut value = sealed_value(&old, compact)?;
                    if descriptor {
                        value.as_object_mut().unwrap().remove("pages");
                        value["compact_receipts"] = false.into();
                    }
                    return Ok(value);
                }
                ensure!(
                    request["epoch"].as_u64() == Some(self.upper.identity().epoch),
                    "stale epoch"
                );
                ensure!(
                    request["sequence"].as_u64() == Some(self.upper.sequence()),
                    "stale final sequence"
                );
                ensure!(
                    request["layout_revision"].is_null()
                        || request["layout_revision"].as_u64()
                            == Some(self.upper.layout_revision()),
                    "stale final layout revision"
                );
                if self.sealed.is_none() {
                    let fence = self.runtime.block_on(self.upper.flush())?;
                    self.sealed = Some(if descriptor {
                        self.runtime.block_on(self.upper.seal_compact(&fence))?
                    } else {
                        self.runtime.block_on(self.upper.seal(&fence, None))?
                    });
                }
                if !descriptor && self.sealed.as_ref().unwrap().pages.is_empty() {
                    self.sealed.as_mut().unwrap().pages = self.upper.delta();
                }
                let mut value = sealed_value(self.sealed.as_ref().unwrap(), compact)?;
                if descriptor {
                    value.as_object_mut().unwrap().remove("pages");
                    value["compact_receipts"] = false.into();
                }
                Ok(value)
            }
            "prepare" => {
                if let Some(retired) = self.retired.take() {
                    retired
                        .join()
                        .map_err(|_| anyhow::anyhow!("metadata retirement failed"))?;
                }
                ensure!(
                    request["epoch"].as_u64() == Some(self.upper.identity().epoch + 1),
                    "wrong next epoch"
                );
                if self.prepared.is_none() {
                    self.prepared = Some(self.next_upper()?);
                }
                let next = self.prepared.as_ref().unwrap();
                Ok(json!({"identity": next.identity(), "path": next.path()}))
            }
            "rotate" => {
                if self.sealed.is_none()
                    && request["epoch"].as_u64() == Some(self.upper.identity().epoch)
                {
                    return Ok(
                        json!({"identity": self.upper.identity(), "path": self.upper.path()}),
                    );
                }
                ensure!(self.sealed.is_some(), "old epoch has not sealed");
                let epoch = self.upper.identity().epoch + 1;
                ensure!(request["epoch"].as_u64() == Some(epoch), "wrong next epoch");
                let next = match self.prepared.take() {
                    Some(next) => next,
                    None => self.next_upper()?,
                };
                publish_epoch(&self.directory, epoch)?;
                if let Some(retired) = self.retired.take() {
                    retired
                        .join()
                        .map_err(|_| anyhow::anyhow!("metadata retirement failed"))?;
                }
                let old = std::mem::replace(&mut self.upper, next);
                self.last_sealed = self.sealed.take();
                self.retired = Some(std::thread::spawn(move || drop(old)));
                Ok(json!({"identity": self.upper.identity(), "path": self.upper.path()}))
            }
            _ => anyhow::bail!("unknown operation"),
        }
    }
    #[cfg(test)]
    fn request(
        &mut self,
        command: u16,
        flags: u16,
        offset: u64,
        length: usize,
        bytes: &[u8],
    ) -> Result<Vec<u8>> {
        let runtime = self.runtime.handle().clone();
        runtime.block_on(self.request_async(command, flags, offset, length, bytes))
    }

    async fn request_async(
        &mut self,
        command: u16,
        flags: u16,
        offset: u64,
        length: usize,
        bytes: &[u8],
    ) -> Result<Vec<u8>> {
        self.stats.requests += 1;
        let started = Instant::now();
        let result = self
            .request_inner(command, flags, offset, length, bytes)
            .await;
        let elapsed = started.elapsed().as_nanos() as u64;
        match command {
            0 => self.stats.read_ns += elapsed,
            1 => self.stats.write_ns += elapsed,
            3 => self.stats.flush_ns += elapsed,
            _ => (),
        }
        if result.is_ok() {
            match command {
                0 => self.stats.read_bytes += length as u64,
                1 => self.stats.write_bytes += length as u64,
                _ => (),
            }
        }
        result
    }

    async fn request_inner(
        &mut self,
        command: u16,
        flags: u16,
        offset: u64,
        length: usize,
        bytes: &[u8],
    ) -> Result<Vec<u8>> {
        ensure!(
            self.sealed.is_none(),
            "sealed epoch is inaccessible through the block writer"
        );
        ensure!(flags & !1 == 0, "unsupported request flags");
        match command {
            0 => self.upper.read(offset, length).await,
            1 => {
                ensure!(
                    offset % 4096 == 0
                        && length > 0
                        && length % 4096 == 0
                        && bytes.len() == length
                        && offset <= self.upper.length()
                        && length as u64 <= self.upper.length() - offset,
                    "NBD writes must contain whole device pages"
                );
                self.upper.write_pages_coalesced(offset, bytes).await?;
                if flags & 1 != 0 {
                    self.upper.flush().await?;
                }
                Ok(vec![])
            }
            3 => {
                self.upper.flush().await?;
                Ok(vec![])
            }
            4 => {
                ensure!(flags == 0, "discard flags unsupported");
                self.upper.discard_pages(offset, length as u64).await?;
                Ok(vec![])
            }
            _ => anyhow::bail!("unsupported NBD command"),
        }
    }
}

// Oldstyle negotiation has no block-size option. QEMU can legally combine
// BIOs into requests up to 32 MiB; batching has a separate working-set budget.
const NBD_MAX_BYTES: usize = 32 * 1024 * 1024;
const NBD_BATCH_BYTES: usize = 1024 * 1024;
const NBD_BATCH_REQUESTS: usize = 32;

struct NbdRequest {
    handle: [u8; 8],
    command: u16,
    flags: u16,
    offset: u64,
    length: usize,
    data: Vec<u8>,
}

impl NbdRequest {
    fn read(stream: &mut impl Read) -> Result<Option<Self>> {
        let mut header = [0; 28];
        if let Err(error) = stream.read_exact(&mut header) {
            if error.kind() == std::io::ErrorKind::UnexpectedEof {
                return Ok(None);
            }
            return Err(error.into());
        }
        ensure!(
            u32::from_be_bytes(header[..4].try_into()?) == 0x2560_9513,
            "invalid NBD request"
        );
        let flags = u16::from_be_bytes(header[4..6].try_into()?);
        let command = u16::from_be_bytes(header[6..8].try_into()?);
        if command == 2 {
            return Ok(None);
        }
        let offset = u64::from_be_bytes(header[16..24].try_into()?);
        let length = u32::from_be_bytes(header[24..].try_into()?) as usize;
        ensure!(
            length <= NBD_MAX_BYTES,
            "request exceeds bounded NBD buffer"
        );
        let mut data = vec![0; if command == 1 { length } else { 0 }];
        stream.read_exact(&mut data)?;
        Ok(Some(Self {
            handle: header[8..16].try_into()?,
            command,
            flags,
            offset,
            length,
            data,
        }))
    }

    fn plain_write(&self) -> bool {
        self.command == 1
            && self.flags == 0
            && self.length > 0
            && self.offset % 4096 == 0
            && self.length % 4096 == 0
    }

    fn reply(&self, output: &mut impl Write, result: Result<Vec<u8>>) -> Result<()> {
        let mut header = [0; 16];
        header[..4].copy_from_slice(&0x6744_6698u32.to_be_bytes());
        header[4..8].copy_from_slice(&(if result.is_ok() { 0u32 } else { 5u32 }).to_be_bytes());
        header[8..].copy_from_slice(&self.handle);
        output.write_all(&header)?;
        match result {
            Ok(bytes) => output.write_all(&bytes)?,
            Err(error) => eprintln!("NBD command {}: {error:#}", self.command),
        }
        Ok(())
    }
}

fn nbd(mut stream: UnixStream, backend: &Mutex<Backend>) -> Result<()> {
    let size = backend.blocking_lock().upper.length();
    // One block connection owns the request order, including FLUSH and FUA.
    stream.write_all(b"NBDMAGIC")?;
    stream.write_all(&0x0000_4202_8186_1253u64.to_be_bytes())?;
    stream.write_all(&size.to_be_bytes())?;
    stream.write_all(&45u32.to_be_bytes())?; // HAS_FLAGS | SEND_FLUSH | SEND_FUA | SEND_TRIM
    stream.write_all(&[0; 124])?;
    let mut input = BufReader::with_capacity(64 * 1024, stream.try_clone()?);
    let mut output = BufWriter::with_capacity(64 * 1024, stream);
    while let Some(first) = NbdRequest::read(&mut input)? {
        // Count read replies as well as write payloads. A request larger than
        // the batch budget runs alone, bounded by the protocol maximum.
        let mut batch_bytes = first.length;
        let mut requests = vec![first];
        let mut disconnected = false;
        while requests.len() < NBD_BATCH_REQUESTS
            && batch_bytes < NBD_BATCH_BYTES
            && complete_request_ready(&input, NBD_BATCH_BYTES - batch_bytes)?
        {
            match NbdRequest::read(&mut input)? {
                Some(request) => {
                    batch_bytes += request.length;
                    requests.push(request);
                }
                None => {
                    disconnected = true;
                    break;
                }
            }
        }
        nbd_batch(backend, &requests, &mut output)?;
        output.flush()?;
        if disconnected {
            break;
        }
    }
    Ok(())
}

// Inspect only bytes already in the socket. Partial headers/payloads are left
// for the next blocking read, after this batch's replies have been sent.
fn complete_request_ready(input: &BufReader<UnixStream>, budget: usize) -> Result<bool> {
    let buffered = input.buffer();
    let mut header = [0u8; 28];
    let copied = buffered.len().min(header.len());
    header[..copied].copy_from_slice(&buffered[..copied]);
    let payload_length = |header: &[u8; 28]| {
        if u16::from_be_bytes([header[6], header[7]]) == 1 {
            u32::from_be_bytes(header[24..28].try_into().unwrap()) as usize
        } else {
            0
        }
    };
    if copied == header.len() {
        if u32::from_be_bytes(header[24..28].try_into()?) as usize > budget {
            return Ok(false);
        }
        let length = payload_length(&header);
        if length > NBD_MAX_BYTES || buffered.len() >= header.len() + length {
            return Ok(true);
        }
    }
    let stream = input.get_ref();
    let mut available: libc::c_int = 0;
    // SAFETY: live socket descriptor and writable integer output.
    let ret = unsafe { libc::ioctl(stream.as_raw_fd(), libc::FIONREAD, &mut available) };
    if ret < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    if buffered.len() + (available as usize) < header.len() {
        return Ok(false);
    }
    if copied < header.len() {
        // SAFETY: the remaining header slice is writable and MSG_PEEK leaves
        // socket bytes in place for BufReader to consume with the payload.
        let count = unsafe {
            libc::recv(
                stream.as_raw_fd(),
                header[copied..].as_mut_ptr().cast(),
                header.len() - copied,
                libc::MSG_PEEK | libc::MSG_DONTWAIT,
            )
        };
        if count < 0 {
            let error = std::io::Error::last_os_error();
            if error.kind() == std::io::ErrorKind::WouldBlock {
                return Ok(false);
            }
            return Err(error.into());
        }
        if count as usize != header.len() - copied {
            return Ok(false);
        }
    }
    if u32::from_be_bytes(header[24..28].try_into()?) as usize > budget {
        return Ok(false);
    }
    let length = payload_length(&header);
    Ok(length > NBD_MAX_BYTES || buffered.len() + (available as usize) >= 28 + length)
}

fn nbd_batch(
    backend: &Mutex<Backend>,
    requests: &[NbdRequest],
    output: &mut impl Write,
) -> Result<()> {
    let started = Instant::now();
    let mut guard = backend.blocking_lock();
    let mut lock_wait_ns = started.elapsed().as_nanos() as u64;
    let mut dependency_wait_ns = 0;
    if requests.iter().any(|r| r.command == 3 || r.flags & 1 != 0) {
        loop {
            let dependency = guard.memory.clone();
            drop(guard);
            let started = Instant::now();
            if let Some(memory) = &dependency {
                if let Err(error) = memory.wait() {
                    for request in requests {
                        request.reply(output, Err(anyhow::anyhow!("{error:#}")))?;
                    }
                    return Ok(());
                }
            }
            dependency_wait_ns += started.elapsed().as_nanos() as u64;
            let started = Instant::now();
            guard = backend.blocking_lock();
            lock_wait_ns += started.elapsed().as_nanos() as u64;
            if guard.memory.as_ref().map(|m| &m.task.request_id)
                == dependency.as_ref().map(|m| &m.task.request_id)
            {
                break;
            }
        }
    }
    let mut backend = guard;
    backend.stats.lock_wait_ns += lock_wait_ns;
    backend.stats.dependency_wait_ns += dependency_wait_ns;
    backend.stats.batches += 1;
    let runtime = backend.runtime.handle().clone();
    let replies = runtime.block_on(async {
        let mut first = 0;
        let mut replies = Vec::new();
        while first < requests.len() {
            let request = &requests[first];
            let mut end = first + 1;
            let mut length = request.length;
            if request.plain_write() {
                while end < requests.len()
                    && requests[end].plain_write()
                    && request.offset.checked_add(length as u64) == Some(requests[end].offset)
                    && length + requests[end].length <= NBD_BATCH_BYTES
                    && request
                        .offset
                        .checked_add((length + requests[end].length) as u64)
                        .is_some_and(|end| end <= backend.upper.length())
                {
                    length += requests[end].length;
                    end += 1;
                }
            }
            if end == first + 1 {
                replies.push(
                    backend
                        .request_async(
                            request.command,
                            request.flags,
                            request.offset,
                            request.length,
                            &request.data,
                        )
                        .await,
                );
            } else {
                let mut payload = Vec::with_capacity(length);
                for request in &requests[first..end] {
                    payload.extend_from_slice(&request.data);
                }
                let result = backend
                    .request_async(1, 0, request.offset, length, &payload)
                    .await;
                backend.stats.merged_writes += (end - first - 1) as u64;
                match result {
                    Ok(_) => {
                        for _ in first..end {
                            replies.push(Ok(Vec::new()));
                        }
                    }
                    Err(error) => {
                        for _ in first..end {
                            replies.push(Err(anyhow::anyhow!("{error:#}")));
                        }
                    }
                }
            }
            first = end;
        }
        replies
    });
    drop(backend);
    for (request, result) in requests.iter().zip(replies) {
        request.reply(output, result)?;
    }
    Ok(())
}

fn write_control_response(stream: impl Write, value: &Value) -> Result<()> {
    // A status/seal response contains every receipt. Serializing directly to
    // UnixStream issues a syscall for each JSON token (including string bytes),
    // making control latency and background polling scale with token count.
    // Bound the buffer independently of the delta size and flush the complete
    // newline-delimited reply before accepting another control connection.
    let mut output = BufWriter::with_capacity(64 * 1024, stream);
    serde_json::to_writer(&mut output, value)?;
    output.write_all(b"\n")?;
    output.flush()?;
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    #[cfg(feature = "ublk")]
    if args.get(1).is_some_and(|arg| arg.starts_with("native-")) {
        return native::main(&args[1..]);
    }
    ensure!(
        args.len() >= 5,
        "usage: idax-overlaybd DIRECTORY NBD_SOCKET CONTROL_SOCKET LENGTH [--ublk [--ublk-depth=N] [--ublk-buffer-bytes=N]]"
    );
    #[cfg(feature = "ublk")]
    let ublk_config = ublk::Config::parse(&args[5..])?;
    #[cfg(not(feature = "ublk"))]
    ensure!(args.len() == 5, "build with --features ublk to select ublk");
    let directory = PathBuf::from(&args[1]);
    fs::create_dir_all(&directory)?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let owner = fs::canonicalize(&directory)?.display().to_string();
    let memory_path: Option<PathBuf> = if directory.join("memory-current.json").exists() {
        let path: PathBuf =
            serde_json::from_slice(&fs::read(directory.join("memory-current.json"))?)?;
        let task: MemoryTask = serde_json::from_slice(&fs::read(&path)?)?;
        let active: u64 = serde_json::from_slice(&fs::read(directory.join("active.json"))?)?;
        if active == task.epoch {
            publish_epoch(&directory, task.epoch + 1)?;
        }
        Some(path)
    } else {
        None
    };
    let (upper, sealed) = if directory.join("active.json").exists() {
        let epoch: u64 = serde_json::from_slice(&fs::read(directory.join("active.json"))?)?;
        let path = directory.join(format!("epoch-{epoch}"));
        let state: Value = serde_json::from_slice(&fs::read(path.join("state.json"))?)?;
        if !state["seal_eof"].is_null() || path.join("seal-intent.json").exists() {
            let sealed = runtime.block_on(recover_seal(&path))?;
            (OverlayUpper::open_terminal(&path, 256)?, Some(sealed))
        } else {
            (runtime.block_on(OverlayUpper::reopen(&path, 256))?, None)
        }
    } else {
        let upper = runtime.block_on(OverlayUpper::create(
            directory.join("epoch-1"),
            &owner,
            1,
            args[4].parse()?,
            256,
        ))?;
        publish_epoch(&directory, 1)?;
        (upper, None)
    };
    ensure!(
        upper.length() == args[4].parse::<u64>()? && upper.identity().owner.as_ref() == owner,
        "service identity/length mismatch"
    );
    let publisher = memory_save::Publisher::default();
    let memory = memory_path
        .map(|path| {
            MemorySave::start_with_publisher(path, directory.clone(), None, publisher.clone())
        })
        .transpose()?;
    let backend = Arc::new(Mutex::new(Backend {
        runtime,
        upper,
        prepared: None,
        last_sealed: None,
        retired: None,
        sealed,
        directory,
        owner,
        session: new_session()?,
        stats: RequestStats::default(),
        memory,
        publisher,
    }));
    #[cfg(feature = "ublk")]
    let mut ublk_device = ublk_config.map(|config| ublk::Device::start(backend.clone(), config)).transpose()?;
    let data_listener = UnixListener::bind(&args[2])?;
    let control_listener = UnixListener::bind(&args[3])?;
    let data_backend = backend.clone();
    std::thread::spawn(move || {
        // One block connection per upper owner. Disconnect/reconnect is allowed.
        for stream in data_listener.incoming() {
            match stream.and_then(|s| nbd(s, &data_backend).map_err(std::io::Error::other)) {
                Ok(()) => (),
                Err(error) => eprintln!("NBD connection: {error}"),
            }
        }
    });
    for stream in control_listener.incoming() {
        let mut stream = stream?;
        let mut request = String::new();
        BufReader::new(&mut stream)
            .take(65536)
            .read_line(&mut request)?;
        #[cfg(feature = "ublk")]
        if serde_json::from_str::<Value>(&request)?["operation"] == "stop_ublk" {
            if let Some(device) = ublk_device.take() {
                device.stop()?;
            }
            write_control_response(&mut stream, &json!({"ok":{}}))?;
            continue;
        }
        let request: Value = serde_json::from_str(&request)?;
        #[cfg(feature = "ublk")]
        if request["operation"] == "ublk_metrics" {
            let value = ublk_device.as_ref().map(|device| device.metrics());
            write_control_response(&mut stream, &json!({"ok":value}))?;
            continue;
        }
        if request["operation"] == "memory_wait" {
            // Hold neither the data-plane mutex nor the control listener while
            // the saver runs. A disconnected waiter leaves publication alive.
            let memory = backend.blocking_lock().memory.clone();
            std::thread::spawn(move || {
                let response = (|| -> Result<Value> {
                    let id = request["request_id"]
                        .as_str()
                        .context("missing request_id")?;
                    let timeout = request["timeout_ms"]
                        .as_u64()
                        .context("missing timeout_ms")?;
                    ensure!(timeout <= 30_000, "memory wait exceeds 30 seconds");
                    memory
                        .context("no memory task")?
                        .wait_status(id, std::time::Duration::from_millis(timeout))
                })();
                let value = match response {
                    Ok(value) => json!({"ok":value}),
                    Err(error) => json!({"error":format!("{error:#}")}),
                };
                if let Err(error) = write_control_response(&mut stream, &value) {
                    eprintln!("memory waiter disconnected: {error}");
                }
            });
            continue;
        }
        let response = backend.blocking_lock().control(request);
        let value = match response {
            Ok(value) => json!({"ok": value}),
            Err(error) => json!({"error": format!("{error:#}")}),
        };
        write_control_response(&mut stream, &value)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn layout_cursor_ignores_rewrites_but_seal_requires_final_data() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let mut backend = cursor_backend_with_length(directory.path(), 128 * 4096)?;
        backend.request(1, 0, 0, 4096, &[7; 4096])?;
        let first = backend.control(json!({"operation":"layout_changes"}))?;
        let cursor = first["layout_cursor"].clone();
        assert_eq!(first["chunks"][0]["members"], 1);
        for value in [0, 9, 0] {
            backend.request(1, 0, 0, 4096, &[value; 4096])?;
            let next = backend.control(json!({"operation":"layout_changes", "cursor":cursor}))?;
            assert_eq!(next["layout_cursor"], cursor);
            assert!(next["chunks"].as_array().unwrap().is_empty());
        }
        backend.request(4, 0, 0, 4096, &[])?;
        assert_eq!(backend.request(0, 0, 0, 4096, &[])?, vec![0; 4096]);
        assert!(backend
            .control(json!({"operation":"seal", "epoch":1,
            "sequence":first["sequence"], "layout_revision":first["layout_revision"]}))
            .is_err());
        backend.request(1, 0, 63 * 4096, 8192, &[5; 8192])?;
        let next = backend.control(json!({"operation":"layout_changes", "cursor":cursor}))?;
        assert_eq!(next["chunks"].as_array().unwrap().len(), 2);
        assert_eq!(next["chunks"][0]["members"], json!(1u64 | (1 << 63)));
        assert!(backend
            .control(json!({"operation":"seal", "epoch":1,
            "sequence":next["sequence"], "layout_revision":first["layout_revision"]}))
            .is_err());
        let mut future = next["layout_cursor"].clone();
        future["revision"] = json!(u64::MAX);
        assert_eq!(
            backend.control(json!({"operation":"layout_changes", "cursor":future}))?["reset"],
            true
        );
        backend.session = "restarted".into();
        let reset = backend
            .control(json!({"operation":"layout_changes", "cursor":next["layout_cursor"]}))?;
        assert_eq!(reset["reset"], true);
        assert_eq!(reset["chunks"].as_array().unwrap().len(), 2);
        let sealed = backend.control(json!({"operation":"seal", "epoch":1,
            "sequence":next["sequence"], "layout_revision":next["layout_revision"]}))?;
        assert_eq!(sealed["layout_revision"], next["layout_revision"]);
        backend.control(json!({"operation":"rotate", "epoch":2}))?;
        let reset = backend
            .control(json!({"operation":"layout_changes", "cursor":reset["layout_cursor"]}))?;
        assert_eq!(reset["reset"], true);
        assert!(reset["chunks"].as_array().unwrap().is_empty());
        Ok(())
    }

    #[test]
    fn compact_receipts_preserve_zero_versions_and_final_fence() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let mut backend = cursor_backend(temp.path())?;
        backend.request(1, 0, 0, 4096, &vec![7; 4096])?;
        backend.request(1, 0, 4096, 4096, &vec![0; 4096])?;
        let full = backend.control(json!({"operation":"status"}))?;
        let compact = backend.control(json!({"operation":"status", "compact_receipts":true}))?;
        let check = |full: &Value, compact: &Value| {
            for (a, b) in full["pages"]
                .as_array()
                .unwrap()
                .iter()
                .zip(compact["pages"].as_array().unwrap())
            {
                assert_eq!(
                    b,
                    &json!([
                        a["logical"],
                        a["offset"],
                        a["allocation_generation"],
                        a["sequence"]
                    ])
                );
            }
            assert_eq!(
                full["pages"].as_array().unwrap().len(),
                compact["pages"].as_array().unwrap().len()
            );
        };
        check(&full, &compact);
        assert!(compact["pages"][1][1].is_u64());
        let sealed =
            backend.control(json!({"operation":"seal", "epoch":1, "sequence":full["sequence"]}))?;
        let compact_sealed = backend.control(json!({"operation":"seal", "epoch":1,
            "sequence":full["sequence"], "compact_receipts":true}))?;
        check(&sealed, &compact_sealed);
        assert_eq!(sealed["fence"], compact_sealed["fence"]);
        assert!(backend
            .control(json!({"operation":"seal", "epoch":1,
            "sequence":0, "compact_receipts":true}))
            .is_err());
        Ok(())
    }

    fn queued_request(
        handle: u64,
        command: u16,
        flags: u16,
        offset: u64,
        data: Vec<u8>,
    ) -> NbdRequest {
        NbdRequest {
            handle: handle.to_be_bytes(),
            command,
            flags,
            offset,
            length: data.len(),
            data: if command == 1 { data } else { Vec::new() },
        }
    }

    #[test]
    fn failed_memory_dependency_rejects_fua_before_writing_next_epoch() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let mut backend = cursor_backend(directory.path())?;
        let task = directory.path().join("request.json");
        let pool = directory.path().join("pool");
        fs::write(&pool, vec![3; 16 * 4096])?;
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        fs::set_permissions(&pool, fs::Permissions::from_mode(0o400))?;
        let meta = fs::metadata(&pool)?;
        memory_save::save(
            &task,
            &MemoryTask {
                request_id: "failed-dependency".into(),
                generation: 2,
                epoch: 1,
                length: 16 * 4096,
                pool,
                pool_device: meta.dev(),
                pool_inode: meta.ino(),
                pages: vec![0].into(),
                dirty: vec![0].into(),
                membership_revision: 1,
                release_cache: false,
                catalog: directory.path().join("catalog"),
                base: "base".into(),
                name: "next".into(),
                storage_tool: "unused".into(),
                output: directory.path().join("manifest.json"),
                requested_ns: memory_save::now(),
                hold: None,
                fault: Some("after-memory".into()),
            },
        )?;
        let mut invalid: MemoryTask = serde_json::from_slice(&fs::read(&task)?)?;
        invalid.dirty = vec![4096].into();
        let bad = directory.path().join("invalid.json");
        memory_save::save(&bad, &invalid)?;
        assert!(backend
            .control(json!({"operation":"memory_cut", "task":bad}))
            .is_err());
        assert_eq!(backend.upper.identity().epoch, 1);
        assert!(backend.memory.is_none());
        assert!(!directory.path().join("memory-current.json").exists());
        assert!(backend
            .control(json!({"operation":"memory_cut", "task":task}))
            .is_err());
        backend.control(json!({"operation":"prepare", "epoch":2}))?;
        backend.control(json!({"operation":"memory_cut", "task":task}))?;
        assert!(backend.memory.as_ref().unwrap().wait().is_err());
        let backend = Mutex::new(backend);
        let (mut client, mut server) = UnixStream::pair()?;
        let request = queued_request(1, 1, 1, 0, vec![9; 4096]);
        nbd_batch(&backend, &[request], &mut server)?;
        read_reply(&mut client, 1, 5, 0)?;
        assert_eq!(backend.blocking_lock().upper.sequence(), 0);
        assert_eq!(fs::read(directory.path().join("pool"))?, vec![3; 16 * 4096]);
        Ok(())
    }

    fn read_reply(
        stream: &mut UnixStream,
        handle: u64,
        error: u32,
        length: usize,
    ) -> Result<Vec<u8>> {
        let mut header = [0; 16];
        stream.read_exact(&mut header)?;
        assert_eq!(&header[..4], &0x6744_6698u32.to_be_bytes());
        assert_eq!(&header[4..8], &error.to_be_bytes());
        assert_eq!(&header[8..], &handle.to_be_bytes());
        let mut bytes = vec![0; length];
        stream.read_exact(&mut bytes)?;
        Ok(bytes)
    }

    #[test]
    fn queued_writes_preserve_flush_fua_read_and_error_order() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let backend = Mutex::new(cursor_backend(directory.path())?);
        let (mut client, mut server) = UnixStream::pair()?;
        client.set_read_timeout(Some(std::time::Duration::from_secs(10)))?;
        let requests = [
            queued_request(1, 1, 0, 0, vec![1; 4096]),
            queued_request(2, 1, 0, 4096, vec![2; 4096]),
            queued_request(3, 3, 0, 0, Vec::new()),
            queued_request(4, 1, 1, 0, vec![3; 4096]),
            queued_request(5, 0, 0, 0, vec![0; 8192]),
            queued_request(6, 1, 0, 15 * 4096, vec![4; 4096]),
            queued_request(7, 1, 0, 16 * 4096, vec![5; 4096]),
            queued_request(8, 3, 0, 0, Vec::new()),
        ];
        std::thread::scope(|scope| -> Result<()> {
            let backend = &backend;
            let worker = scope.spawn(move || nbd_batch(backend, &requests, &mut server));
            for handle in 1..=4 {
                read_reply(&mut client, handle, 0, 0)?;
            }
            assert_eq!(
                read_reply(&mut client, 5, 0, 8192)?,
                [vec![3; 4096], vec![2; 4096]].concat()
            );
            read_reply(&mut client, 6, 0, 0)?;
            read_reply(&mut client, 7, 5, 0)?;
            read_reply(&mut client, 8, 0, 0)?;
            worker.join().unwrap()
        })?;
        let backend = backend.into_inner();
        assert_eq!(backend.stats.merged_writes, 1);
        assert_eq!(backend.upper.flush_stats().calls, 4);
        drop(backend);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        runtime.block_on(async {
            let upper = OverlayUpper::reopen(directory.path().join("epoch-1"), 256).await?;
            assert_eq!(
                upper.read(0, 8192).await?,
                [vec![3; 4096], vec![2; 4096]].concat()
            );
            assert_eq!(upper.read(15 * 4096, 4096).await?, vec![4; 4096]);
            Ok(())
        })
    }

    #[test]
    fn large_nbd_requests_preserve_fua_reads_and_restart() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let backend = Mutex::new(cursor_backend_with_length(
            directory.path(),
            NBD_MAX_BYTES as u64,
        )?);
        let (mut client, server) = UnixStream::pair()?;
        client.set_read_timeout(Some(std::time::Duration::from_secs(10)))?;
        let send_header = |client: &mut UnixStream,
                           command: u16,
                           flags: u16,
                           handle: u64,
                           length: usize|
         -> Result<()> {
            let mut header = [0; 28];
            header[..4].copy_from_slice(&0x2560_9513u32.to_be_bytes());
            header[4..6].copy_from_slice(&flags.to_be_bytes());
            header[6..8].copy_from_slice(&command.to_be_bytes());
            header[8..16].copy_from_slice(&handle.to_be_bytes());
            header[24..28].copy_from_slice(&(length as u32).to_be_bytes());
            client.write_all(&header)?;
            Ok(())
        };
        std::thread::scope(|scope| -> Result<()> {
            let worker = scope.spawn(|| nbd(server, &backend));
            let mut hello = [0; 152];
            client.read_exact(&mut hello)?;
            for (n, length) in [2 * 1024 * 1024, NBD_MAX_BYTES].into_iter().enumerate() {
                let payload = vec![6 + n as u8; length];
                send_header(&mut client, 1, 1, n as u64 * 2, length)?;
                client.write_all(&payload)?;
                read_reply(&mut client, n as u64 * 2, 0, 0)?;
                send_header(&mut client, 0, 0, n as u64 * 2 + 1, length)?;
                assert_eq!(
                    read_reply(&mut client, n as u64 * 2 + 1, 0, length)?,
                    payload
                );
            }
            // Both headers are already queued; the read replies must still be
            // processed in separate batches rather than retaining 64 MiB.
            send_header(&mut client, 0, 0, 4, NBD_MAX_BYTES)?;
            send_header(&mut client, 0, 0, 5, NBD_MAX_BYTES)?;
            for handle in [4, 5] {
                assert!(read_reply(&mut client, handle, 0, NBD_MAX_BYTES)?
                    .iter()
                    .all(|v| *v == 7));
            }
            send_header(&mut client, 2, 0, 6, 0)?;
            worker.join().unwrap()
        })?;
        let backend = backend.into_inner();
        assert_eq!(backend.stats.requests, 6);
        assert_eq!(backend.stats.batches, 6);
        assert_eq!(backend.upper.flush_stats().calls, 3);
        drop(backend);
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?
            .block_on(async {
                let upper = OverlayUpper::reopen(directory.path().join("epoch-1"), 256).await?;
                assert!(upper.read(0, NBD_MAX_BYTES).await?.iter().all(|v| *v == 7));
                Ok(())
            })
    }

    #[test]
    fn isolated_nbd_fua_replies_without_waiting_for_a_batch() -> Result<()> {
        for partial in [12, 28 + 2048, 28 + 4095] {
            let directory = tempfile::tempdir()?;
            let backend = Mutex::new(cursor_backend(directory.path())?);
            let (mut client, server) = UnixStream::pair()?;
            client.set_read_timeout(Some(std::time::Duration::from_secs(10)))?;
            std::thread::scope(|scope| -> Result<()> {
                let worker = scope.spawn(|| nbd(server, &backend));
                let mut hello = [0; 152];
                client.read_exact(&mut hello)?;
                assert_eq!(&hello[..8], b"NBDMAGIC");
                let mut request = Vec::new();
                request.extend_from_slice(&0x2560_9513u32.to_be_bytes());
                request.extend_from_slice(&1u16.to_be_bytes());
                request.extend_from_slice(&1u16.to_be_bytes());
                request.extend_from_slice(&9u64.to_be_bytes());
                request.extend_from_slice(&0u64.to_be_bytes());
                request.extend_from_slice(&4096u32.to_be_bytes());
                request.extend_from_slice(&[7; 4096]);
                let mut next = request.clone();
                next[8..16].copy_from_slice(&10u64.to_be_bytes());
                client.write_all(&[request, next[..partial].to_vec()].concat())?;
                read_reply(&mut client, 9, 0, 0)?;
                let mut disconnect = next[..28].to_vec();
                disconnect[4..6].copy_from_slice(&0u16.to_be_bytes());
                disconnect[6..8].copy_from_slice(&2u16.to_be_bytes());
                disconnect[24..28].copy_from_slice(&0u32.to_be_bytes());
                client.write_all(&[next[partial..].to_vec(), disconnect].concat())?;
                read_reply(&mut client, 10, 0, 0)?;
                worker.join().unwrap()
            })?;
            assert_eq!(backend.blocking_lock().upper.flush_stats().calls, 3);
        }
        Ok(())
    }

    #[test]
    fn prepared_upper_is_retained_until_durable_rotation() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let upper = runtime.block_on(OverlayUpper::create(
            directory.path().join("epoch-1"),
            "test",
            1,
            8192,
            256,
        ))?;
        let mut backend = Backend {
            runtime,
            upper,
            prepared: None,
            last_sealed: None,
            retired: None,
            sealed: None,
            directory: directory.path().to_owned(),
            owner: "test".into(),
            session: "session-test".into(),
            stats: RequestStats::default(),
            memory: None,
            publisher: memory_save::Publisher::default(),
        };
        let next = backend.control(json!({"operation": "prepare", "epoch": 2}))?;
        assert_eq!(
            next,
            backend.control(json!({"operation": "prepare", "epoch": 2}))?
        );
        assert!(backend
            .control(json!({"operation": "rotate", "epoch": 2}))
            .is_err());
        backend.request(1, 1, 0, 8192, &[7; 8192])?;
        backend.control(json!({"operation": "seal", "epoch": 1, "sequence": 2}))?;
        assert_eq!(
            next,
            backend.control(json!({"operation": "rotate", "epoch": 2}))?
        );
        assert_eq!(backend.upper.sequence(), 0);
        assert_eq!(
            next,
            backend.control(json!({"operation": "rotate", "epoch": 2}))?
        );
        Ok(())
    }

    #[derive(Default)]
    struct Writes {
        bytes: Vec<u8>,
        calls: usize,
        flushed: bool,
    }

    impl Write for Writes {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.calls += 1;
            self.bytes.extend_from_slice(bytes);
            Ok(bytes.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            self.flushed = true;
            Ok(())
        }
    }

    #[test]
    fn receipt_reply_batches_writes_and_flushes_a_complete_line() {
        let pages: Vec<_> = (0..8192)
            .map(|n| {
                json!({"logical": n * 4096u64, "offset": (n + 1) * 4096u64,
                "identity": {"owner": "/runtime/overlay/epoch-1", "epoch": 1}, "sequence": n + 1})
            })
            .collect();
        let value = json!({"ok": {"pages": pages}});
        let mut writes = Writes::default();
        write_control_response(&mut writes, &value).unwrap();
        assert_eq!(writes.bytes.last(), Some(&b'\n'));
        assert_eq!(
            serde_json::from_slice::<Value>(&writes.bytes).unwrap(),
            value
        );
        assert!(writes.flushed);
        assert!(writes.calls <= writes.bytes.len() / (64 * 1024) + 2);
    }

    fn cursor_backend(directory: &std::path::Path) -> Result<Backend> {
        cursor_backend_with_length(directory, 16 * 4096)
    }

    fn cursor_backend_with_length(directory: &std::path::Path, length: u64) -> Result<Backend> {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let upper = runtime.block_on(OverlayUpper::create(
            directory.join("epoch-1"),
            "cursor",
            1,
            length,
            256,
        ))?;
        Ok(Backend {
            runtime,
            upper,
            prepared: None,
            last_sealed: None,
            retired: None,
            sealed: None,
            directory: directory.to_owned(),
            owner: "cursor".into(),
            session: "first-process".into(),
            stats: RequestStats::default(),
            memory: None,
            publisher: memory_save::Publisher::default(),
        })
    }

    #[test]
    fn receipt_cursor_coalesces_writes_and_resets_invalid_incarnations() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let mut backend = cursor_backend(directory.path())?;
        backend.request(1, 0, 0, 8192, &[7; 8192])?;
        let full = backend.control(json!({"operation":"status"}))?;
        assert_eq!(full["pages"].as_array().unwrap().len(), 2);
        let old = full["cursor"].clone();
        let unchanged = backend.control(json!({"operation":"receipt_changes", "cursor":old}))?;
        assert_eq!(unchanged["reset"], false);
        assert!(unchanged["pages"].as_array().unwrap().is_empty());
        for _ in 0..128 {
            backend.request(1, 0, 0, 4096, &[9; 4096])?;
        }
        backend.request(1, 0, 4096, 4096, &[0; 4096])?;
        let change = backend.control(json!({"operation":"receipt_changes", "cursor":old}))?;
        assert_eq!(change["receipt_pages"], 2);
        assert_eq!(change["pages"].as_array().unwrap().len(), 2);
        assert!(change["pages"][1]["offset"].is_u64());
        assert_eq!(
            change,
            backend.control(json!({"operation":"receipt_changes", "cursor":old}))?
        );
        let current = change["cursor"].clone();
        let mut future = current.clone();
        future["sequence"] = json!(u64::MAX);
        let reset = backend.control(json!({"operation":"receipt_changes", "cursor":future}))?;
        assert_eq!(reset["reset"], true);
        assert_eq!(reset["pages"].as_array().unwrap().len(), 2);
        let mut stale_epoch = current.clone();
        stale_epoch["identity"]["epoch"] = json!(99);
        assert_eq!(
            backend.control(json!({"operation":"receipt_changes", "cursor":stale_epoch}))?["reset"],
            true
        );
        backend.session = "second-process".into();
        assert_eq!(
            backend.control(json!({"operation":"receipt_changes", "cursor":current}))?["reset"],
            true
        );
        assert!(backend
            .control(json!({"operation":"receipt_changes", "cursor":{"sequence":-1}}))
            .is_err());
        assert_eq!(
            backend.control(json!({"operation":"receipt_changes"}))?["reset"],
            true
        );
        Ok(())
    }

    #[test]
    fn receipt_cursors_do_not_replace_final_fences_or_epoch_rotation() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let mut backend = cursor_backend(directory.path())?;
        backend.request(1, 0, 0, 4096, &[7; 4096])?;
        let before = backend.control(json!({"operation":"status"}))?;
        let next = backend.control(json!({"operation":"prepare", "epoch":2}))?;
        assert_eq!(
            next,
            backend.control(json!({"operation":"prepare", "epoch":2}))?
        );
        backend.request(1, 0, 0, 4096, &[8; 4096])?;
        assert!(backend
            .control(json!({"operation":"seal", "epoch":1, "sequence":before["sequence"]}))
            .is_err());
        let final_status = backend.control(json!({"operation":"status"}))?;
        let sealed = backend
            .control(json!({"operation":"seal", "epoch":1, "sequence":final_status["sequence"]}))?;
        assert_eq!(sealed["pages"], final_status["pages"]);
        let changes = backend
            .control(json!({"operation":"receipt_changes", "cursor":final_status["cursor"]}))?;
        assert_eq!(changes["sealed"], true);
        assert!(changes["pages"].as_array().unwrap().is_empty());
        assert_eq!(
            next,
            backend.control(json!({"operation":"rotate", "epoch":2}))?
        );
        assert_eq!(
            next,
            backend.control(json!({"operation":"rotate", "epoch":2}))?
        );
        let reset =
            backend.control(json!({"operation":"receipt_changes", "cursor":before["cursor"]}))?;
        assert_eq!(reset["reset"], true);
        assert!(reset["pages"].as_array().unwrap().is_empty());
        assert_eq!(backend.upper.receipt_count(), 0);
        backend.request(1, 0, 4096, 4096, &[0; 4096])?;
        let zero =
            backend.control(json!({"operation":"receipt_changes", "cursor":reset["cursor"]}))?;
        assert_eq!(zero["reset"], false);
        assert_eq!(zero["pages"].as_array().unwrap().len(), 1);
        assert!(zero["pages"][0]["offset"].is_u64());
        Ok(())
    }
}
