//! Local test/runtime bridge: standard NBD block I/O and a separate control
//! socket. Neither channel knows about ext4, KVM addresses or the layer catalog.
use anyhow::{ensure, Context, Result};
use incremental_dax::overlay_upper::{recover_seal, OverlayUpper, SealedUpper};
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    os::unix::net::{UnixListener, UnixStream},
    path::PathBuf,
    sync::{Arc, Mutex},
};

struct Backend {
    runtime: tokio::runtime::Runtime,
    upper: OverlayUpper,
    sealed: Option<SealedUpper>,
    directory: PathBuf,
    owner: String,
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
                && next.identity().owner == self.owner
                && next.delta().is_empty(),
            "unexpected unpublished next upper"
        );
        Ok(next)
    }

    fn control(&mut self, request: Value) -> Result<Value> {
        match request["operation"].as_str().context("missing operation")? {
            "status" => Ok(
                json!({"identity": self.upper.identity(), "sequence": self.upper.sequence(),
                "length": self.upper.length(), "pages": self.upper.delta(), "path": self.upper.path(), "sealed": self.sealed}),
            ),
            "flush" => Ok(serde_json::to_value(
                self.runtime.block_on(self.upper.flush())?,
            )?),
            "seal" => {
                let requested = request["epoch"].as_u64().context("missing epoch")?;
                if requested < self.upper.identity().epoch {
                    // A controller may restart after rotation but before the
                    // guest ACK. Replay the terminal old object, never reopen
                    // it as an active writer or change the current epoch.
                    let old = self.runtime.block_on(recover_seal(
                        self.directory.join(format!("epoch-{requested}")),
                    ))?;
                    ensure!(
                        old.fence.identity.owner == self.owner
                            && old.fence.identity.epoch == requested
                            && request["sequence"].as_u64() == Some(old.fence.sequence),
                        "stale terminal fence"
                    );
                    return Ok(serde_json::to_value(old)?);
                }
                ensure!(
                    request["epoch"].as_u64() == Some(self.upper.identity().epoch),
                    "stale epoch"
                );
                ensure!(
                    request["sequence"].as_u64() == Some(self.upper.sequence()),
                    "stale final sequence"
                );
                if self.sealed.is_none() {
                    let fence = self.runtime.block_on(self.upper.flush())?;
                    self.sealed = Some(self.runtime.block_on(self.upper.seal(&fence, None))?);
                }
                Ok(serde_json::to_value(&self.sealed)?)
            }
            "prepare" => {
                ensure!(
                    request["epoch"].as_u64() == Some(self.upper.identity().epoch + 1),
                    "wrong next epoch"
                );
                let next = self.next_upper()?;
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
                let next = self.next_upper()?;
                publish_epoch(&self.directory, epoch)?;
                self.upper = next;
                self.sealed = None;
                Ok(json!({"identity": self.upper.identity(), "path": self.upper.path()}))
            }
            _ => anyhow::bail!("unknown operation"),
        }
    }
    fn request(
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
            0 => self.runtime.block_on(self.upper.read(offset, length)),
            1 => {
                ensure!(
                    offset % 4096 == 0
                        && length > 0
                        && length % 4096 == 0
                        && offset <= self.upper.length()
                        && length as u64 <= self.upper.length() - offset,
                    "NBD writes must contain whole device pages"
                );
                let identity = self.upper.identity().clone();
                for (n, page) in bytes.chunks_exact(4096).enumerate() {
                    self.runtime.block_on(self.upper.write_page(
                        &identity,
                        offset + n as u64 * 4096,
                        page,
                    ))?;
                    // The service is the receipt consumer. The retained delta
                    // supports batched status/replay without growing a queue.
                    self.upper.drain(256);
                }
                if flags & 1 != 0 {
                    self.runtime.block_on(self.upper.flush())?;
                }
                Ok(vec![])
            }
            3 => {
                self.runtime.block_on(self.upper.flush())?;
                Ok(vec![])
            }
            _ => anyhow::bail!("unsupported NBD command"),
        }
    }
}

fn nbd(mut stream: UnixStream, backend: &Mutex<Backend>) -> Result<()> {
    let size = backend.lock().unwrap().upper.length();
    // QEMU supports oldstyle NBD for a single unnamed export. Advertising only
    // FLUSH and FUA keeps the protocol small; discard is not advertised.
    stream.write_all(b"NBDMAGIC")?;
    stream.write_all(&0x0000_4202_8186_1253u64.to_be_bytes())?;
    stream.write_all(&size.to_be_bytes())?;
    stream.write_all(&13u32.to_be_bytes())?; // HAS_FLAGS | SEND_FLUSH | SEND_FUA
    stream.write_all(&[0; 124])?;
    loop {
        let mut header = [0; 28];
        if let Err(error) = stream.read_exact(&mut header) {
            if error.kind() == std::io::ErrorKind::UnexpectedEof {
                return Ok(());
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
            return Ok(());
        }
        let offset = u64::from_be_bytes(header[16..24].try_into()?);
        let length = u32::from_be_bytes(header[24..].try_into()?) as usize;
        ensure!(length <= 1024 * 1024, "request exceeds bounded NBD buffer");
        let mut data = vec![0; if command == 1 { length } else { 0 }];
        stream.read_exact(&mut data)?;
        let result = backend
            .lock()
            .unwrap()
            .request(command, flags, offset, length, &data);
        let error = if result.is_ok() { 0u32 } else { 5u32 };
        stream.write_all(&0x6744_6698u32.to_be_bytes())?;
        stream.write_all(&error.to_be_bytes())?;
        stream.write_all(&header[8..16])?;
        match result {
            Ok(bytes) => stream.write_all(&bytes)?,
            Err(error) => eprintln!("NBD command {command}: {error:#}"),
        }
    }
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(
        args.len() == 5,
        "usage: idax-overlaybd DIRECTORY NBD_SOCKET CONTROL_SOCKET LENGTH"
    );
    let directory = PathBuf::from(&args[1]);
    fs::create_dir_all(&directory)?;
    let runtime = tokio::runtime::Runtime::new()?;
    let owner = fs::canonicalize(&directory)?.display().to_string();
    let (upper, sealed) = if directory.join("active.json").exists() {
        let epoch: u64 = serde_json::from_slice(&fs::read(directory.join("active.json"))?)?;
        let path = directory.join(format!("epoch-{epoch}"));
        let state: Value = serde_json::from_slice(&fs::read(path.join("state.json"))?)?;
        if !state["seal_eof"].is_null() {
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
        upper.length() == args[4].parse::<u64>()? && upper.identity().owner == owner,
        "service identity/length mismatch"
    );
    let backend = Arc::new(Mutex::new(Backend {
        runtime,
        upper,
        sealed,
        directory,
        owner,
    }));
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
        let response = serde_json::from_str(&request)
            .map_err(anyhow::Error::from)
            .and_then(|r| backend.lock().unwrap().control(r));
        let value = match response {
            Ok(value) => json!({"ok": value}),
            Err(error) => json!({"error": format!("{error:#}")}),
        };
        serde_json::to_writer(&mut stream, &value)?;
        stream.write_all(b"\n")?;
    }
    Ok(())
}
