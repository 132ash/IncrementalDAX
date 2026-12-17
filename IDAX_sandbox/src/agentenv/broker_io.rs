//! Blocking protocol and publication primitives. Call only from blocking workers.
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::{BufRead, BufReader, Read, Write},
    mem,
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd, RawFd},
        unix::{ffi::OsStrExt, fs::MetadataExt, net::UnixStream},
    },
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

pub(super) const RESPONSE_LIMIT: usize = 8 << 20;

pub(super) fn ready_pipe() -> Result<(File, OwnedFd)> {
    let mut fds = [-1; 2];
    if unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) } < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(unsafe { (File::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) })
}
pub(super) fn read_ready(mut file: File, timeout: Duration) -> Result<Value> {
    let deadline = Instant::now() + timeout;
    let mut data = Vec::new();
    let mut part = [0u8; 4096];
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        ensure!(!remaining.is_zero(), "native ready pipe timeout");
        let mut poll = libc::pollfd {
            fd: file.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let rc = unsafe {
            libc::poll(
                &mut poll,
                1,
                remaining.as_millis().max(1).min(i32::MAX as u128) as i32,
            )
        };
        if rc < 0 {
            let error = std::io::Error::last_os_error();
            if error.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error.into());
        }
        if rc == 0 {
            bail!("native ready pipe timeout");
        }
        let n = file.read(&mut part)?;
        if n == 0 {
            break;
        }
        data.extend_from_slice(&part[..n]);
        ensure!(data.len() <= 4096, "native readiness bound");
    }
    ensure!(
        data.last() == Some(&b'\n'),
        "native exited before readiness"
    );
    checked_json(&data)
}

pub(super) fn enabled(name: &str, default: bool) -> Result<bool> {
    match std::env::var(name).as_deref() {
        Ok("on") => Ok(true),
        Ok("off") => Ok(false),
        Err(std::env::VarError::NotPresent) => Ok(default),
        _ => bail!("{name} must be on or off"),
    }
}
pub(super) fn read_json(path: &Path) -> Result<Value> {
    serde_json::from_reader(File::open(path).with_context(|| format!("open {}", path.display()))?)
        .with_context(|| format!("parse {}", path.display()))
}
pub(super) fn number(value: &Value, key: &str) -> Result<u64> {
    value[key]
        .as_u64()
        .with_context(|| format!("missing unsigned {key}: {value}"))
}
pub(super) fn path(value: &Value, key: &str) -> Result<PathBuf> {
    let path = PathBuf::from(
        value[key]
            .as_str()
            .with_context(|| format!("missing path {key}"))?,
    );
    ensure!(
        path.is_absolute(),
        "IDAX requires absolute local paths: {}",
        path.display()
    );
    Ok(path)
}
pub(super) fn rows<'a>(value: &'a Value, key: &str) -> Result<&'a Vec<Value>> {
    value[key]
        .as_array()
        .with_context(|| format!("missing array {key}"))
}
pub(super) fn identity(path: &Path) -> Result<Value> {
    let st = path.metadata()?;
    Ok(json!([
        st.dev(),
        st.ino(),
        st.len(),
        st.mtime() as i128 * 1_000_000_000 + st.mtime_nsec() as i128
    ]))
}
pub(super) fn lease(fd: RawFd) -> Result<()> {
    if unsafe { libc::flock(fd, libc::LOCK_SH | libc::LOCK_NB) } < 0 {
        return Err(std::io::Error::last_os_error()).context("native source lease");
    }
    Ok(())
}

struct Pending(Vec<PathBuf>);
impl Drop for Pending {
    fn drop(&mut self) {
        for p in &self.0 {
            let _ = fs::remove_file(p);
        }
    }
}
pub(super) fn atomic_json(path: &Path, value: &Value) -> Result<()> {
    publish_json_mode(&[(path.to_owned(), value.clone())], false)
}
pub(super) fn publish_json(entries: &[(PathBuf, Value)]) -> Result<()> {
    publish_json_mode(entries, enabled("IDAX_BUNDLE_BATCH_SYNC", true)?)
}
pub(super) fn publish_json_mode(entries: &[(PathBuf, Value)], batch: bool) -> Result<()> {
    ensure!(!entries.is_empty(), "empty JSON publication");
    let parent = entries[0].0.parent().context("bundle parent")?;
    ensure!(
        !batch || entries.iter().all(|(p, _)| p.parent() == Some(parent)),
        "bundle entries must share a directory"
    );
    let mut pending = Pending(Vec::new());
    for (path, value) in entries {
        let temporary = path.with_extension("pending");
        pending.0.push(temporary.clone());
        let mut file = File::create(&temporary)?;
        serde_json::to_writer(&mut file, value)?;
        file.sync_all()?;
        if !batch {
            fs::rename(&temporary, path)?;
            File::open(path.parent().context("JSON parent")?)?.sync_all()?;
        }
    }
    if batch {
        for (temporary, (path, _)) in pending.0.iter().zip(entries) {
            fs::rename(temporary, path)?;
        }
        File::open(parent)?.sync_all()?;
    }
    Ok(())
}

pub(super) fn clone_bundle(metadata: &Path, destination: &Path) -> Result<Value> {
    let mut saved = read_json(metadata)?;
    let mut root = read_json(&path(&saved, "root")?)?;
    fs::create_dir(destination)?;
    let destination = fs::canonicalize(destination)?;
    let mut links = BTreeMap::new();
    for binding in saved["bindings"].as_array_mut().context("saved bindings")? {
        let source = path(binding, "path")?;
        let st = source.metadata()?;
        ensure!(
            st.dev() == number(binding, "device")?
                && st.ino() == number(binding, "inode")?
                && st.len() == number(binding, "file_size")?,
            "restored immutable source identity changed"
        );
        let target = destination.join(format!("source-{}-{}", st.dev(), st.ino()));
        // EXDEV must propagate: copying breaks source identity and PFN sharing.
        fs::hard_link(&source, &target)?;
        let linked = target.metadata()?;
        ensure!(
            (linked.dev(), linked.ino(), linked.len()) == (st.dev(), st.ino(), st.len()),
            "hardlink identity changed"
        );
        binding["path"] = json!(target);
        links.insert(source, target);
    }
    rewrite_root(&mut root, &links)?;
    let root_path = destination.join("root.json");
    let image = destination.join("image.json");
    let output = destination.join("idax.json");
    saved["root"] = json!(root_path);
    saved["image"] = json!(image);
    let upper = if let Some(upper) = saved.get("private_upper") {
        let (copied, stats) = super::static_upper::copy_upper_measured(upper, &destination)?;
        saved["upper_copies"]["clone"] = stats;
        saved["private_upper"] = copied.clone();
        copied
    } else { json!({}) };
    publish_json(&[
        (root_path.clone(), root),
        (
            image,
            json!({"lowers":[],"upper":upper,"nativeIndex":root_path,"idaxMetadata":output}),
        ),
        (output, saved.clone()),
    ])?;
    Ok(saved)
}
pub(super) fn rewrite_root(root: &mut Value, links: &BTreeMap<PathBuf, PathBuf>) -> Result<()> {
    for kind in ["sources", "nodes"] {
        for row in root[kind]
            .as_array_mut()
            .context("native sources/nodes")?
            .iter_mut()
            .filter(|r| !r.is_null())
        {
            row["path"] = json!(links
                .get(&path(row, "path")?)
                .context("unbound native source")?);
        }
    }
    Ok(())
}

/// Unlike SO_RCVTIMEO, this also bounds connect() when a UDS backlog is full.
pub(super) fn connect(path: &Path, timeout: Duration) -> Result<UnixStream> {
    let bytes = path.as_os_str().as_bytes();
    let mut addr: libc::sockaddr_un = unsafe { mem::zeroed() };
    ensure!(
        bytes.len() < addr.sun_path.len(),
        "Unix socket path too long"
    );
    addr.sun_family = libc::AF_UNIX as _;
    for (dst, src) in addr.sun_path.iter_mut().zip(bytes) {
        *dst = *src as _;
    }
    let deadline = Instant::now() + timeout;
    loop {
        let raw = unsafe {
            libc::socket(
                libc::AF_UNIX,
                libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK,
                0,
            )
        };
        if raw < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        let rc = unsafe {
            libc::connect(
                raw,
                &addr as *const _ as *const libc::sockaddr,
                mem::size_of_val(&addr) as _,
            )
        };
        if rc < 0 {
            let error = std::io::Error::last_os_error();
            if error.raw_os_error() == Some(libc::EAGAIN) && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(1));
                continue;
            }
            if error.raw_os_error() != Some(libc::EINPROGRESS) {
                return Err(error.into());
            }
            let mut poll = libc::pollfd {
                fd: raw,
                events: libc::POLLOUT,
                revents: 0,
            };
            loop {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Err(std::io::Error::from(std::io::ErrorKind::TimedOut).into());
                }
                let rc = unsafe {
                    libc::poll(
                        &mut poll,
                        1,
                        remaining.as_millis().max(1).min(i32::MAX as u128) as i32,
                    )
                };
                if rc > 0 {
                    break;
                }
                if rc < 0
                    && std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted
                {
                    return Err(std::io::Error::last_os_error().into());
                }
            }
            let mut error = 0i32;
            let mut len = mem::size_of_val(&error) as libc::socklen_t;
            if unsafe {
                libc::getsockopt(
                    raw,
                    libc::SOL_SOCKET,
                    libc::SO_ERROR,
                    &mut error as *mut _ as *mut _,
                    &mut len,
                )
            } < 0
            {
                return Err(std::io::Error::last_os_error().into());
            }
            if error != 0 {
                return Err(std::io::Error::from_raw_os_error(error).into());
            }
        }
        let stream = UnixStream::from(fd);
        stream.set_nonblocking(false)?;
        stream.set_read_timeout(Some(timeout))?;
        stream.set_write_timeout(Some(timeout))?;
        return Ok(stream);
    }
}
fn wire(value: &Value) -> Result<Vec<u8>> {
    let mut bytes = serde_json::to_vec(value)?;
    bytes.push(b'\n');
    Ok(bytes)
}
fn read_line(reader: &mut impl BufRead, limit: usize) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    reader
        .take((limit + 1) as u64)
        .read_until(b'\n', &mut bytes)?;
    ensure!(bytes.len() <= limit, "response bound");
    if bytes.last() != Some(&b'\n') {
        return Err(std::io::Error::new(
            std::io::ErrorKind::UnexpectedEof,
            "controller transport closed",
        )
        .into());
    }
    Ok(bytes)
}
fn checked_json(bytes: &[u8]) -> Result<Value> {
    let value: Value = serde_json::from_slice(bytes)?;
    ensure!(value.is_object(), "controller response must be an object");
    ensure!(value.get("error").is_none(), "IDAX controller: {value}");
    Ok(value)
}

pub(super) fn send_fds(stream: &mut UnixStream, value: &Value, fds: &[RawFd]) -> Result<()> {
    let bytes = wire(value)?;
    if fds.is_empty() {
        stream.write_all(&bytes)?;
        return Ok(());
    }
    ensure!(fds.len() <= 253, "FD batch bound");
    let space = unsafe { libc::CMSG_SPACE(mem::size_of_val(fds) as _) } as usize;
    let mut control = vec![0usize; space.div_ceil(mem::size_of::<usize>())];
    let mut iov = libc::iovec {
        iov_base: bytes.as_ptr() as *mut _,
        iov_len: bytes.len(),
    };
    let mut msg: libc::msghdr = unsafe { mem::zeroed() };
    msg.msg_iov = &mut iov;
    msg.msg_iovlen = 1;
    msg.msg_control = control.as_mut_ptr() as *mut _;
    msg.msg_controllen = space;
    unsafe {
        let header = libc::CMSG_FIRSTHDR(&msg);
        (*header).cmsg_level = libc::SOL_SOCKET;
        (*header).cmsg_type = libc::SCM_RIGHTS;
        (*header).cmsg_len = libc::CMSG_LEN(mem::size_of_val(fds) as _) as usize;
        std::ptr::copy_nonoverlapping(
            fds.as_ptr(),
            libc::CMSG_DATA(header) as *mut RawFd,
            fds.len(),
        );
    }
    let sent = loop {
        let n = unsafe { libc::sendmsg(stream.as_raw_fd(), &msg, libc::MSG_NOSIGNAL) };
        if n >= 0 {
            break n as usize;
        }
        let error = std::io::Error::last_os_error();
        if error.kind() != std::io::ErrorKind::Interrupted {
            return Err(error.into());
        }
    };
    ensure!(sent > 0, "short FD send");
    // SCM_RIGHTS is attached only once, even on a short sendmsg.
    stream.write_all(&bytes[sent..])?;
    Ok(())
}
pub(super) fn vmm_command(socket: &Path, request: Value, fd: Option<RawFd>) -> Result<Value> {
    let mut stream = connect(socket, Duration::from_secs(30))?;
    send_fds(&mut stream, &request, &fd.into_iter().collect::<Vec<_>>())?;
    checked_json(&read_line(&mut BufReader::new(stream), RESPONSE_LIMIT)?)
}

pub(super) fn recv_native(stream: &UnixStream, capacity: usize) -> Result<(Value, Vec<OwnedFd>)> {
    let space = unsafe { libc::CMSG_SPACE((capacity * mem::size_of::<RawFd>()) as _) } as usize;
    let mut control = vec![0usize; space.div_ceil(mem::size_of::<usize>())];
    let mut part = vec![0u8; 262144];
    let mut data = Vec::new();
    let mut files = Vec::new();
    loop {
        let mut iov = libc::iovec {
            iov_base: part.as_mut_ptr() as *mut _,
            iov_len: part.len(),
        };
        let mut msg: libc::msghdr = unsafe { mem::zeroed() };
        msg.msg_iov = &mut iov;
        msg.msg_iovlen = 1;
        msg.msg_control = control.as_mut_ptr() as *mut _;
        msg.msg_controllen = space;
        let n = unsafe { libc::recvmsg(stream.as_raw_fd(), &mut msg, libc::MSG_CMSG_CLOEXEC) };
        if n < 0 {
            let error = std::io::Error::last_os_error();
            if error.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error.into());
        }
        // Own all installed descriptors BEFORE inspecting flags or parsing JSON.
        unsafe {
            let mut header = libc::CMSG_FIRSTHDR(&msg);
            while !header.is_null() {
                if (*header).cmsg_level == libc::SOL_SOCKET
                    && (*header).cmsg_type == libc::SCM_RIGHTS
                {
                    let count =
                        ((*header).cmsg_len - libc::CMSG_LEN(0) as usize) / mem::size_of::<RawFd>();
                    for i in 0..count {
                        files.push(OwnedFd::from_raw_fd(
                            (libc::CMSG_DATA(header) as *const RawFd)
                                .add(i)
                                .read_unaligned(),
                        ));
                    }
                }
                header = libc::CMSG_NXTHDR(&msg, header);
            }
        }
        ensure!(
            msg.msg_flags & libc::MSG_CTRUNC == 0,
            "truncated native FD batch"
        );
        ensure!(files.len() <= 253, "native FD batch bound");
        ensure!(n > 0, "native controller closed");
        data.extend_from_slice(&part[..n as usize]);
        ensure!(data.len() <= RESPONSE_LIMIT, "native response bound");
        if data.last() == Some(&b'\n') {
            return Ok((checked_json(&data)?, files));
        }
    }
}
pub(super) fn native_call(
    socket: &Path,
    op: &str,
    mut args: Value,
) -> Result<(Value, Vec<OwnedFd>)> {
    native_call_timeout(socket, op, args.take(), Duration::from_secs(120))
}
pub(super) fn native_call_timeout(
    socket: &Path,
    op: &str,
    mut args: Value,
    timeout: Duration,
) -> Result<(Value, Vec<OwnedFd>)> {
    args["operation"] = json!(op);
    let mut stream = connect(socket, timeout)?;
    stream.write_all(&wire(&args)?)?;
    recv_native(&stream, 253)
}

pub(super) struct GuestClient {
    reader: BufReader<UnixStream>,
}
impl GuestClient {
    pub(super) fn connect(socket: &Path, timeout: Duration) -> Result<Self> {
        let mut stream = connect(socket, timeout)?;
        stream.write_all(b"CONNECT 10555\n")?;
        let mut reader = BufReader::new(stream);
        let reply = read_line(&mut reader, 256)?;
        ensure!(reply.starts_with(b"OK "), "vsock connect: {reply:?}");
        let client = Self { reader };
        client.timeout(Duration::from_secs(30))?;
        Ok(client)
    }
    pub(super) fn timeout(&self, timeout: Duration) -> Result<()> {
        self.reader.get_ref().set_read_timeout(Some(timeout))?;
        self.reader.get_ref().set_write_timeout(Some(timeout))?;
        Ok(())
    }
    pub(super) fn call(&mut self, op: &str, args: Value) -> Result<Value> {
        self.call_measured(op, args, None)
    }
    pub(super) fn call_measured(
        &mut self,
        op: &str,
        mut args: Value,
        metrics: Option<(&mut Value, &str)>,
    ) -> Result<Value> {
        args["op"] = json!(op);
        args["reply_batch"] = json!(enabled("IDAX_GUEST_REPLY_BATCH", true)?);
        let start = Instant::now();
        let request = wire(&args)?;
        let encoded = Instant::now();
        self.reader.get_mut().write_all(&request)?;
        let response = read_line(&mut self.reader, RESPONSE_LIMIT)?;
        let received = Instant::now();
        let reply = checked_json(&response).with_context(|| format!("guest {op}"))?;
        if let Some((detail, prefix)) = metrics {
            let decode = super::ns(received);
            for (name, value) in [
                ("tx_bytes", request.len() as u64),
                ("rx_bytes", response.len() as u64),
                ("encode_ns", encoded.duration_since(start).as_nanos() as u64),
                ("decode_ns", decode),
                // Includes guest processing, VSOCK transport and scheduling.
                ("exchange_ns", received.duration_since(encoded).as_nanos() as u64),
            ] {
                super::add(detail, &format!("{prefix}_{name}"), value);
            }
        }
        Ok(reply)
    }
}
