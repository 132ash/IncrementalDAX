//! A single private slot. The broker passes the connected stream to this
//! branch's VMM. Only the VMM may send the frame, after revoking write access.
//! Never accept a guest address, filename, or physical offset over this channel.
use super::*;
use overlaybd::backend::local::LateCount;
use std::{io::Read, os::unix::fs::PermissionsExt, path::PathBuf};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener as Listener, UnixStream};

const MARKER: &str = ".late-unsealed";
const PAGE: u64 = 4096;

#[derive(Copy, Clone, Default, PartialEq)]
enum State {
    #[default]
    Idle,
    Reserved,
    Bound,
    Cancelled,
    Rejected,
    Failed,
}

#[derive(Default, Clone, Copy)]
struct Slot {
    device: u64,
    inode: u64,
    offset: u64,
}

#[derive(Default)]
struct Log {
    slot: Option<Slot>,
    counters: Option<[Arc<LateCount>; 2]>,
    commit: Option<(u64, u64)>,
    state: State,
    logical: Option<u64>,
    request: Option<usize>,
    events: Vec<&'static str>,
    sealed: bool,
    writes: Vec<(u64, u64)>,
    trace_errors: usize,
    write_errors: usize,
}

#[derive(Default)]
pub(super) struct Audit(Mutex<Log>);

impl Audit {
    pub(super) fn write(&self, start: u64, len: usize, ok: bool) {
        let mut log = self.0.lock().unwrap();
        if !ok {
            log.write_errors += 1;
        } else if log.writes.len() >= 1 << 20 || log.writes.try_reserve(1).is_err() {
            log.trace_errors += 1;
        } else {
            log.writes.push((start, start + len as u64));
        }
    }

    pub(super) fn check(&self) -> Result<()> {
        ensure!(
            self.0.lock().unwrap().state != State::Failed,
            "failed late transaction"
        );
        Ok(())
    }

    fn event(&self, event: &'static str) {
        self.0.lock().unwrap().events.push(event);
    }

    fn fail(&self, reason: &'static str) {
        let mut log = self.0.lock().unwrap();
        log.state = State::Failed;
        log.events.push(reason);
    }

    pub(super) fn status(&self, query: Option<u64>) -> Result<Value> {
        let log = self.0.lock().unwrap();
        let state = match log.state {
            State::Idle => "idle",
            State::Reserved => "reserved",
            State::Bound => "bound",
            State::Cancelled => "cancelled",
            State::Rejected => "rejected",
            State::Failed => "failed",
        };
        let mut status = json!({
            "state":state,"sealed":log.sealed,"events":log.events,
            "logical":log.logical,"device":log.slot.map(|s| s.device),
            "inode":log.slot.map(|s| s.inode),"offset":log.slot.map(|s| s.offset),
            "trace_errors":log.trace_errors,"write_errors":log.write_errors,
            "writes":log.writes.len(),"writes_at_request":log.request,
            "index_bytes":log.commit.map(|c|c.1),
            "payload_bytes":log.commit.map(|c|c.0),
            "slot_write_bytes":log.counters.as_ref().map(|c| c[0].overlap()),
            "upper_write_bytes":log.counters.as_ref().map(|c| c[0].bytes()),
        });
        if let Some(start) = query.or(log.logical) {
            let end = start.checked_add(PAGE).context("query overflow")?;
            ensure!(start % PAGE == 0, "unaligned status query");
            let mut before = 0;
            let mut after = 0;
            let mut bytes = 0;
            for (n, &(left, right)) in log.writes.iter().enumerate() {
                if left < end && right > start {
                    bytes += right.min(end) - left.max(start);
                    if n < log.request.unwrap_or(log.writes.len()) {
                        before += 1;
                    } else {
                        after += 1;
                    }
                }
            }
            status["query"] = json!(start);
            status["ordinary_before"] = json!(before);
            status["ordinary_after"] = json!(after);
            status["ordinary_bytes"] = json!(bytes);
        }
        Ok(status)
    }
}

// The experimental protocol cannot reconnect outstanding VMM mappings.
// A crash can never turn an in-flight slot into a resumable writable upper.
// Previously published roots remain usable in their own branch directories.
pub(super) fn check_reopen(directory: &Path) -> Result<()> {
    ensure!(
        !directory.join(MARKER).try_exists()?,
        "interrupted private late upper"
    );
    Ok(())
}

pub(super) fn pre_seal(target: &Target) -> Result<()> {
    let log = target.stats.late.0.lock().unwrap();
    ensure!(
        log.counters.as_ref().is_none_or(|c| c[0].overlap() == 0),
        "slot overwritten"
    );
    ensure!(
        !matches!(log.state, State::Reserved | State::Failed),
        "late slot has no confirmed write revocation"
    );
    Ok(())
}

pub(super) fn sealed(target: &Target, directory: &Path) {
    let mut log = target.stats.late.0.lock().unwrap();
    if log.slot.is_some() && !log.sealed {
        log.sealed = true;
        log.events.push("sealed");
        if fs::remove_file(directory.join(MARKER)).is_err() {
            log.trace_errors += 1;
        }
    }
}

struct Socket(PathBuf);

impl Drop for Socket {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

pub(super) async fn reserve(target: Arc<Target>, directory: &Path) -> Result<sources::Reply> {
    let _guard = target.barrier.write().await;
    target.check_upper()?;
    let audit = &target.stats.late;
    ensure!(
        audit.0.lock().unwrap().state == State::Idle,
        "single-use slot exhausted"
    );
    let mut bytes = [0u8; 8];
    fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    let token = u64::from_le_bytes(bytes);
    ensure!(token != 0, "invalid capability");
    let path = directory.join("late.sock");
    let listener = Listener::bind(&path)?;
    let socket = Socket(path);
    fs::set_permissions(&socket.0, fs::Permissions::from_mode(0o600))?;
    let marker = fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(directory.join(MARKER))?;
    marker.sync_all()?;
    fs::File::open(directory)?.sync_all()?;
    let (path, device, inode, offset, counters) =
        target.image.late_reserve().await.inspect_err(|_| {
            audit.fail("reserve_failed");
        })?;
    let slot = Slot {
        device,
        inode,
        offset,
    };
    {
        let mut log = audit.0.lock().unwrap();
        log.slot = Some(slot);
        log.counters = Some(counters);
        log.state = State::Reserved;
        log.events.push("reserved");
    }
    let service = target.clone();
    tokio::spawn(async move {
        let accepted = listener.accept().await;
        drop(listener);
        drop(socket);
        let Ok((mut stream, _)) = accepted else {
            service.stats.late.fail("accept_failed");
            return;
        };
        if let Err(err) = receive(&service, &mut stream, token, slot).await {
            service.stats.late.fail("transport_failed");
            eprintln!("late handoff: {err:#}");
        }
    });
    Ok(json!({"path":path,"device":device,"inode":inode,"offset":offset,"token":token}).into())
}

async fn receive(target: &Target, stream: &mut UnixStream, token: u64, slot: Slot) -> Result<()> {
    let mut message = [0u8; 24];
    stream.read_exact(&mut message).await?;
    let supplied = u64::from_le_bytes(message[..8].try_into()?);
    let logical = u64::from_le_bytes(message[8..16].try_into()?);
    let op = u64::from_le_bytes(message[16..].try_into()?);
    let _guard = target.barrier.write().await;
    let audit = &target.stats.late;
    let code = match finish(target, slot, supplied == token, logical, op).await {
        Ok(n) => n,
        Err(err) => {
            audit.fail("failed");
            eprintln!("late commit: {err:#}");
            2
        }
    };
    stream
        .write_all(&code.to_le_bytes())
        .await
        .inspect_err(|_| audit.fail("reply_failed"))?;
    audit.event("replied");
    Ok(())
}

async fn finish(
    target: &Target,
    slot: Slot,
    authorized: bool,
    logical: u64,
    op: u64,
) -> Result<u64> {
    target.check_upper()?;
    let audit = &target.stats.late;
    {
        let mut log = audit.0.lock().unwrap();
        log.events.push("received");
        log.request = Some(log.writes.len());
        ensure!(
            authorized && log.state == State::Reserved,
            "invalid or expired slot"
        );
        ensure!(op <= 2, "unsupported slot operation");
        if op != 0 {
            ensure!(
                logical.is_multiple_of(PAGE)
                    && logical
                        .checked_add(PAGE)
                        .is_some_and(|end| end <= target.image.size_bytes()),
                "block outside image"
            );
            log.logical = Some(logical);
        }
        log.events.push("vmm_revoked");
    }
    if op != 1 {
        target
            .image
            .late_finish(slot.device, slot.inode, slot.offset, None)
            .await?;
        let mut log = audit.0.lock().unwrap();
        log.state = if op == 0 {
            State::Cancelled
        } else {
            State::Rejected
        };
        log.events
            .push(if op == 0 { "cancelled" } else { "rejected" });
        log.events.push("released");
        return Ok(0);
    }

    // The VMM closed its writable mapping before issuing this request. Flush
    // the mapped bytes before publishing their index entry, then drain any
    // buffered index group and require ordinary read-path lookup to agree.
    target.sync().await?;
    audit.event("payload_synced");
    let [data, index] = audit
        .0
        .lock()
        .unwrap()
        .counters
        .clone()
        .context("missing counters")?;
    let start = (data.bytes(), index.bytes());
    target
        .image
        .late_finish(slot.device, slot.inode, slot.offset, Some(logical))
        .await?;
    audit.event("index_verified");
    target.sync().await?;
    let mut log = audit.0.lock().unwrap();
    let bytes = (data.bytes() - start.0, index.bytes() - start.1);
    log.commit = Some(bytes);
    ensure!(
        bytes == (0, 16) && data.overlap() == 0,
        "unexpected writes during binding"
    );
    log.events.push("index_synced");
    log.state = State::Bound;
    Ok(1)
}

#[cfg(test)]
#[path = "late_tests.rs"]
mod tests;
