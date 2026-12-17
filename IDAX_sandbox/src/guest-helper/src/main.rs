//! Resident helper: executable on the readonly tools disk, state in RAM.
//! A lost controller invalidates the transaction and NEVER implicitly thaws it.
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{FileExt, MetadataExt};
use std::os::unix::net::UnixStream;
use std::time::Instant;

#[repr(C)]
#[derive(Default, Clone, Copy)]
struct Request {
    fd: i32,
    count: u32,
    rows: u64,
    cursor: u64,
    flags: u64,
}
#[repr(C)]
#[derive(Default, Clone, Copy)]
struct Extent {
    logical: u64,
    offset: u64,
    length: u64,
    binding: u64,
    generation: u64,
}
#[repr(C)]
#[derive(Default)]
struct Block {
    fd: i32,
    operation: u32,
    generation: u64,
    image_bytes: u64,
    entry: u64,
    level: u64,
    minimum: u64,
    rows: u64,
    count: u64,
    mutable_count: u64,
    flags: u64,
}
#[repr(C)]
#[derive(Default, Clone, Copy)]
struct Range {
    ino: u64,
    generation: u64,
    size: u64,
    extent: Extent,
}
#[repr(C)]
#[derive(Default)]
struct Ranges {
    fd: i32,
    count: u32,
    rows: u64,
    ino: u64,
    page: u64,
    mode: u64,
    epoch: u64,
    visited: u64,
}
#[repr(C)]
struct Record {
    ino: u64,
    generation: u64,
    size: u64,
    extents: u64,
    count: u64,
}

fn ioctl<T>(fd: i32, command: u32, data: &mut T) -> Result<()> {
    if unsafe { libc::ioctl(fd, command as _, data as *mut T) } < 0 {
        return Err(std::io::Error::last_os_error()).context(format!("ioctl {command:#x}"));
    }
    Ok(())
}
fn number(v: &Value, key: &str) -> Result<u64> {
    v[key].as_u64().with_context(|| key.to_owned())
}
fn string<'a>(v: &'a Value, key: &str) -> Result<&'a str> {
    v[key].as_str().with_context(|| key.to_owned())
}
fn extent(v: &Value) -> Result<Extent> {
    Ok(Extent {
        logical: number(v, "logical")?,
        offset: number(v, "offset")?,
        length: number(v, "length")?,
        binding: number(v, "binding")?,
        generation: number(v, "generation")?,
    })
}
fn extent_json(e: Extent) -> Value {
    json!({"logical":e.logical,"offset":e.offset,"length":e.length,"binding":e.binding,"generation":e.generation})
}

// At most one ioctl response (1024 entries) can be outstanding. It is
// consumed before the install ioctl and never survives a failed transaction.
struct PendingRanges {
    tx: String,
    root_generation: u64,
    ino: u64,
    page: u64,
    epoch: u64,
    rows: Vec<Range>,
}

struct Group {
    ino: u64,
    generation: u64,
    size: u64,
    extents: Vec<Extent>,
}

impl PendingRanges {
    fn confirm(&self, r: &Value, generation: Option<u64>) -> Result<()> {
        ensure!(
            string(r, "tx")? == self.tx
                && Some(self.root_generation) == generation
                && self.root_generation == number(r, "root_generation")?
                && self.epoch == number(r, "epoch")?
                && self.ino == number(r, "ino")?
                && self.page == number(r, "page")?,
            "compact handoff transaction, root, epoch or cursor mismatch"
        );
        Ok(())
    }

    fn groups(self, base: Option<(u64, u64)>) -> [Vec<Group>; 2] {
        // Match the original broker's grouping and insertion order. A measured
        // build counts installs separately for base and incremental bindings.
        let mut batches = [Vec::<Group>::new(), Vec::new()];
        let mut positions = HashMap::new();
        for row in self.rows {
            let e = row.extent;
            let class = usize::from(base.is_some_and(|b| b != (e.binding, e.generation)));
            let groups = &mut batches[class];
            let key = (class, row.ino, row.generation, row.size);
            let pos = *positions.entry(key).or_insert_with(|| {
                groups.push(Group {
                    ino: row.ino,
                    generation: row.generation,
                    size: row.size,
                    extents: Vec::new(),
                });
                groups.len() - 1
            });
            groups[pos].extents.push(e);
        }
        batches
    }
}

struct Mapping {
    address: usize,
    length: usize,
    _file: File,
}
impl Drop for Mapping {
    fn drop(&mut self) {
        unsafe {
            libc::munmap(self.address as *mut _, self.length);
        }
    }
}
struct Anonymous {
    address: usize,
    length: usize,
}
impl Anonymous {
    fn allocate(length: usize) -> Result<Self> {
        ensure!(
            length > 0 && length <= 64 << 20 && length % 4096 == 0,
            "anonymous probe bounds"
        );
        let address = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                length,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            )
        };
        ensure!(address != libc::MAP_FAILED, "anonymous allocation");
        let value = Self {
            address: address as usize,
            length,
        };
        for n in 0..length {
            unsafe {
                std::ptr::write_volatile(
                    (value.address + n) as *mut u8,
                    1 + (n / 4096 % 251) as u8,
                );
            }
        }
        Ok(value)
    }
    fn verify(&self) -> Result<Value> {
        let pagemap = File::open("/proc/self/pagemap")?;
        let mut pages = Vec::new();
        for page in 0..self.length / 4096 {
            let mut entry = [0u8; 8];
            pagemap.read_exact_at(&mut entry, ((self.address / 4096 + page) * 8) as u64)?;
            let pte = u64::from_ne_bytes(entry);
            ensure!(pte >> 63 != 0, "anonymous page absent");
            for byte in 0..4096 {
                ensure!(
                    unsafe {
                        std::ptr::read_volatile((self.address + page * 4096 + byte) as *const u8)
                    } == 1 + (page % 251) as u8,
                    "reused anonymous page lost at {page}:{byte}"
                );
            }
            pages.push(json!({"offset":page*4096,"va":self.address+page*4096,"gpa":(pte&((1<<55)-1))*4096}));
        }
        Ok(json!({"bytes":self.length,"byte_compare":true,"pages":pages}))
    }
}
impl Drop for Anonymous {
    fn drop(&mut self) {
        unsafe {
            libc::munmap(self.address as *mut _, self.length);
        }
    }
}
struct Helper {
    root: File,
    control: File,
    reporting: Option<File>,
    frozen: bool,
    valid: bool,
    transaction: Option<String>,
    root_generation: Option<u64>,
    maps: HashMap<String, Mapping>,
    anonymous: Option<Anonymous>,
    pending: Option<PendingRanges>,
}
impl Helper {
    fn new() -> Result<Self> {
        Ok(Self {
            root: File::open("/")?,
            control: File::open("/dev/idax-control")?,
            reporting: OpenOptions::new()
                .write(true)
                .open("/sys/module/page_reporting/parameters/checkpoint_flush")
                .ok(),
            frozen: false,
            valid: false,
            transaction: None,
            root_generation: None,
            maps: HashMap::new(),
            anonymous: None,
            pending: None,
        })
    }
    fn check(&self, r: &Value) -> Result<()> {
        ensure!(
            self.frozen && self.valid && self.transaction.as_deref() == Some(string(r, "tx")?),
            "invalid capture transaction"
        );
        Ok(())
    }
    fn install_records(&self, data: &[Record], epoch: u64) -> Result<(u64, u64)> {
        let started = Instant::now();
        let mut installed = 0u64;
        for chunk in data.chunks(256) {
            let mut req = Request {
                fd: self.root.as_raw_fd(),
                count: chunk.len() as u32,
                rows: chunk.as_ptr() as u64,
                cursor: 0,
                flags: epoch,
            };
            ioctl(self.control.as_raw_fd(), 0xc0204936, &mut req)?;
            installed += req.cursor;
        }
        Ok((installed, started.elapsed().as_nanos() as u64))
    }

    fn invalidate(&mut self) {
        self.pending = None;
        self.valid = false;
    }

    fn command(&mut self, r: Value) -> Result<Value> {
        let op = string(&r, "op")?;
        ensure!(
            self.pending.is_none() || op == "handoff-compact",
            "unconsumed handoff batch"
        );
        match op {
            "status" => {
                return Ok(
                    json!({"frozen":self.frozen,"valid":self.valid,"tx":self.transaction,"root_generation":self.root_generation}),
                )
            }
            "freeze" => {
                let tx = string(&r, "tx")?;
                ensure!(!tx.is_empty() && tx.len() <= 128, "invalid transaction id");
                if self.frozen {
                    self.check(&r)?;
                    return Ok(json!({"frozen":true}));
                }
                let meminfo = std::fs::read_to_string("/proc/meminfo")?;
                let kb = |key: &str| -> u64 {
                    meminfo
                        .lines()
                        .find_map(|line| {
                            line.strip_prefix(key)?
                                .split_whitespace()
                                .next()?
                                .parse()
                                .ok()
                        })
                        .unwrap_or(0)
                };
                let sync_started = Instant::now();
                if r["pre_sync"].as_bool() == Some(true) {
                    ensure!(
                        unsafe { libc::syncfs(self.root.as_raw_fd()) } == 0,
                        "pre-freeze syncfs: {}",
                        std::io::Error::last_os_error()
                    );
                }
                let sync_ns = sync_started.elapsed().as_nanos() as u64;
                let started = Instant::now();
                ioctl(self.root.as_raw_fd(), 0xc0045877, &mut 0i32)?;
                self.frozen = true;
                self.valid = true;
                self.transaction = Some(tx.into());
                return Ok(
                    json!({"frozen":true,"freeze_ioctl_ns":started.elapsed().as_nanos() as u64,
                    "pre_sync_ns":sync_ns,"dirty_kb":kb("Dirty:"),"writeback_kb":kb("Writeback:")}),
                );
            }
            "invalidate" => {
                ensure!(
                    self.transaction.as_deref() == Some(string(&r, "tx")?),
                    "transaction mismatch"
                );
                self.invalidate();
            }
            "restore-transaction" => {
                ensure!(
                    self.frozen && self.transaction.as_deref() == Some(string(&r, "tx")?),
                    "restore transaction mismatch"
                );
                ensure!(
                    self.root_generation == Some(number(&r, "root_generation")?),
                    "restored root generation mismatch"
                );
                self.valid = true;
            }
            "thaw" => {
                self.check(&r)?;
                // Controller calls this only after successful RAM capture or
                // an explicit, consistent rollback before source publication.
                ensure!(
                    r["consistent"].as_bool() == Some(true),
                    "consistency confirmation required"
                );
                ioctl(self.root.as_raw_fd(), 0xc0045878, &mut 0i32)?;
                self.frozen = false;
                self.valid = false;
                self.transaction = None;
            }
            "report-free" => {
                self.check(&r)?;
                let started = Instant::now();
                self.reporting
                    .as_mut()
                    .context("page reporting unavailable")?
                    .write_all_at(b"1", 0)
                    .context("checkpoint free-page report")?;
                return Ok(json!({"report_free_ioctl_ns":started.elapsed().as_nanos() as u64}));
            }
            "prepare-reuse" => {
                self.check(&r)?;
                let count = r["warm_allocations"].as_u64().unwrap_or(1);
                ensure!((1..=3).contains(&count), "reuse warm allocation bound");
                let mut warm = Vec::new();
                for _ in 0..count {
                    warm.push(Anonymous::allocate(number(&r, "bytes")? as usize)?);
                }
                drop(warm);
            }
            "reuse" => {
                self.check(&r)?;
                self.anonymous = Some(Anonymous::allocate(number(&r, "bytes")? as usize)?);
                return self.anonymous.as_ref().unwrap().verify();
            }
            "verify-reuse" => {
                return self
                    .anonymous
                    .as_ref()
                    .context("no anonymous reuse probe")?
                    .verify();
            }
            "drain-retired" => {
                self.check(&r)?;
                let mut values = [0u64; 8];
                let mut block = Block {
                    fd: self.root.as_raw_fd(),
                    operation: 6,
                    generation: self
                        .root_generation
                        .context("drain requires committed root")?,
                    entry: r["cursor"].as_u64().unwrap_or(0),
                    rows: values.as_mut_ptr() as u64,
                    count: values.len() as u64,
                    ..Default::default()
                };
                ioctl(self.control.as_raw_fd(), 0xc0504939, &mut block)?;
                return Ok(
                    json!({"drain_visited":values[0],"drain_evicted_pages":values[1],
                    "drain_skipped_pinned":values[2],"drain_skipped_dirty":values[3],
                    "drain_catalogs":values[4],"cursor":values[5],"drain_ioctl_ns":values[6],
                    "drain_skipped_mlocked_mappings":values[7]}),
                );
            }
            "root" => {
                self.check(&r)?;
                let mut init = Request {
                    fd: self.root.as_raw_fd(),
                    ..Default::default()
                };
                ioctl(self.control.as_raw_fd(), 0xc0204931, &mut init)?;
                let root = &r["root"];
                let rows = r["sources"].as_array().context("sources")?;
                let mutable = r["mutable"].as_array().context("mutable")?;
                let mut b = Block {
                    fd: self.root.as_raw_fd(),
                    generation: number(root, "generation")?,
                    image_bytes: number(root, "image_bytes")?,
                    entry: number(root, "entry")?,
                    level: number(root, "level")?,
                    minimum: r["minimum"].as_u64().unwrap_or(0),
                    mutable_count: mutable.len() as u64,
                    ..Default::default()
                };
                ioctl(self.control.as_raw_fd(), 0xc0504939, &mut b)?;
                let install = (|| -> Result<()> {
                    for chunk in rows.chunks(200) {
                        let data: Vec<[u64; 6]> = chunk
                            .iter()
                            .map(|r| {
                                Ok([
                                    number(r, "kind")?,
                                    number(r, "slot")?,
                                    number(r, "offset")?,
                                    number(r, "length")?,
                                    number(r, "binding")?,
                                    number(r, "generation")?,
                                ])
                            })
                            .collect::<Result<_>>()?;
                        b.operation = 1;
                        b.rows = data.as_ptr() as u64;
                        b.count = data.len() as u64;
                        ioctl(self.control.as_raw_fd(), 0xc0504939, &mut b)?;
                    }
                    for chunk in mutable.chunks(2048) {
                        let data: Vec<[u64; 2]> = chunk
                            .iter()
                            .map(|r| Ok([number(r, "logical")?, number(r, "length")?]))
                            .collect::<Result<_>>()?;
                        b.operation = 2;
                        b.rows = data.as_ptr() as u64;
                        b.count = data.len() as u64;
                        ioctl(self.control.as_raw_fd(), 0xc0504939, &mut b)?;
                    }
                    b.operation = 3;
                    b.rows = 0;
                    b.count = rows.len() as u64;
                    ioctl(self.control.as_raw_fd(), 0xc0504939, &mut b)
                })();
                if install.is_err() {
                    b.operation = 5;
                    let _ = ioctl(self.control.as_raw_fd(), 0xc0504939, &mut b);
                }
                install?;
                self.root_generation = Some(b.generation);
            }
            "install" => {
                self.check(&r)?;
                let file = File::open(string(&r, "path")?)?;
                let data = r["extents"]
                    .as_array()
                    .context("extents")?
                    .iter()
                    .map(extent)
                    .collect::<Result<Vec<_>>>()?;
                let mut req = Request {
                    fd: file.as_raw_fd(),
                    count: data.len() as u32,
                    rows: data.as_ptr() as u64,
                    cursor: 0,
                    flags: 0,
                };
                ioctl(self.control.as_raw_fd(), 0xc0204929, &mut req)?;
                return Ok(json!({"installed":req.cursor}));
            }
            "ranges" | "ranges-compact" => {
                self.check(&r)?;
                let compact = op == "ranges-compact";
                if compact {
                    ensure!(
                        self.root_generation == Some(number(&r, "root_generation")?),
                        "compact ranges require the committed root"
                    );
                }
                let limit = r["limit"].as_u64().unwrap_or(256);
                ensure!((1..=1024).contains(&limit), "ranges batch bound");
                let mut rows = vec![Range::default(); limit as usize];
                let mut req = Ranges {
                    fd: self.root.as_raw_fd(),
                    count: rows.len() as u32,
                    rows: rows.as_mut_ptr() as u64,
                    ino: r["ino"].as_u64().unwrap_or(0),
                    page: r["page"].as_u64().unwrap_or(0),
                    mode: 1,
                    ..Default::default()
                };
                let (ino, page) = (req.ino, req.page);
                let started = Instant::now();
                ioctl(self.control.as_raw_fd(), 0xc0384935, &mut req)?;
                let ioctl_ns = started.elapsed().as_nanos() as u64;
                ensure!(req.count as usize <= rows.len(), "ranges response bound");
                if compact {
                    rows.truncate(req.count as usize);
                    let hints: Vec<_> = rows
                        .iter()
                        .map(|row| {
                            let e = row.extent;
                            [e.binding, e.generation, e.offset, e.length]
                        })
                        .collect();
                    if !rows.is_empty() {
                        self.pending = Some(PendingRanges {
                            tx: string(&r, "tx")?.to_owned(),
                            root_generation: number(&r, "root_generation")?,
                            ino,
                            page,
                            epoch: req.epoch,
                            rows,
                        });
                    }
                    return Ok(json!({"hints":hints, "start_ino":ino, "start_page":page,
                        "root_generation":self.root_generation, "ino":req.ino,"page":req.page,
                        "epoch":req.epoch,"visited":req.visited,"ioctl_ns":ioctl_ns}));
                }
                let data:Vec<_>=rows[..req.count as usize].iter().map(|row|json!({"ino":row.ino,"generation":row.generation,"size":row.size,"extent":extent_json(row.extent)})).collect();
                return Ok(
                    json!({"rows":data,"ino":req.ino,"page":req.page,"epoch":req.epoch,"visited":req.visited,"ioctl_ns":ioctl_ns}),
                );
            }
            "handoff-compact" => {
                self.check(&r)?;
                let pending = self
                    .pending
                    .take()
                    .context("missing compact handoff batch")?;
                pending.confirm(&r, self.root_generation)?;
                let epoch = pending.epoch;
                let base = serde_json::from_value(r["base"].clone())?;
                let mut by_origin = [0u64; 2];
                let mut ioctl_ns = 0;
                for (class, groups) in pending.groups(base).into_iter().enumerate() {
                    if groups.is_empty() {
                        continue;
                    }
                    let data: Vec<_> = groups
                        .iter()
                        .map(|group| Record {
                            ino: group.ino,
                            generation: group.generation,
                            size: group.size,
                            extents: group.extents.as_ptr() as u64,
                            count: group.extents.len() as u64,
                        })
                        .collect();
                    let (installed, elapsed) = self.install_records(&data, epoch)?;
                    by_origin[class] = installed;
                    ioctl_ns += elapsed;
                }
                return Ok(json!({"installed":by_origin[0]+by_origin[1],
                                 "by_origin":by_origin,"ioctl_ns":ioctl_ns}));
            }
            "handoff" => {
                self.check(&r)?;
                let rows = r["rows"].as_array().context("rows")?;
                ensure!(rows.len() <= 1024, "handoff batch bound");
                let extents: Vec<Vec<Extent>> = rows
                    .iter()
                    .map(|row| {
                        row["extents"]
                            .as_array()
                            .context("extents")?
                            .iter()
                            .map(extent)
                            .collect()
                    })
                    .collect::<Result<_>>()?;
                ensure!(
                    extents.iter().map(Vec::len).sum::<usize>() <= 4096,
                    "handoff extent bound"
                );
                let data: Vec<Record> = rows
                    .iter()
                    .zip(&extents)
                    .map(|(row, e)| {
                        Ok(Record {
                            ino: number(row, "ino")?,
                            generation: number(row, "generation")?,
                            size: number(row, "size")?,
                            extents: e.as_ptr() as u64,
                            count: e.len() as u64,
                        })
                    })
                    .collect::<Result<_>>()?;
                let (installed, ioctl_ns) = self.install_records(&data, number(&r, "epoch")?)?;
                return Ok(json!({"installed":installed,"ioctl_ns":ioctl_ns}));
            }
            "mmap" => {
                ensure!(!self.frozen, "probe requires a running filesystem");
                let path = string(&r, "path")?.to_owned();
                if !self.maps.contains_key(&path) {
                    let file = File::open(&path)?;
                    let length = file.metadata()?.len() as usize & !4095;
                    ensure!(length > 0 && length <= 64 << 20, "probe file bounds");
                    let address = unsafe {
                        libc::mmap(
                            std::ptr::null_mut(),
                            length,
                            libc::PROT_READ,
                            libc::MAP_SHARED,
                            file.as_raw_fd(),
                            0,
                        )
                    };
                    ensure!(
                        address != libc::MAP_FAILED,
                        "mmap: {}",
                        std::io::Error::last_os_error()
                    );
                    self.maps.insert(
                        path.clone(),
                        Mapping {
                            address: address as usize,
                            length,
                            _file: file,
                        },
                    );
                }
                let m = &self.maps[&path];
                let pm = File::open("/proc/self/pagemap")?;
                let mut pages = Vec::new();
                let mut sum = 0u64;
                for n in 0..m.length / 4096 {
                    let va = m.address + n * 4096;
                    // Touch and inspect every byte, not just one representative page.
                    let mut head = [0u8; 16];
                    for offset in 0..4096 {
                        let byte = unsafe { std::ptr::read_volatile((va + offset) as *const u8) };
                        sum += byte as u64;
                        if offset < 16 {
                            head[offset] = byte;
                        }
                    }
                    let mut pte = [0u8; 8];
                    pm.read_exact_at(&mut pte, (va / 4096 * 8) as u64)?;
                    let pte = u64::from_le_bytes(pte);
                    ensure!(pte >> 63 == 1, "non-present probe PTE");
                    pages.push(
                        json!({"offset":n*4096,"va":va,"gpa":(pte&((1<<55)-1))*4096,"head":head}),
                    );
                }
                return Ok(
                    json!({"pages":pages,"sum":sum,"pid":std::process::id(),"inode":m._file.metadata()?.ino()}),
                );
            }
            "write" => {
                ensure!(!self.frozen, "filesystem frozen");
                let file = OpenOptions::new().write(true).open(string(&r, "path")?)?;
                let data = string(&r, "data")?.as_bytes();
                file.write_all_at(data, number(&r, "offset")?)?;
                file.sync_all()?;
            }
            _ => bail!("unsupported operation"),
        }
        Ok(json!({"ok":true,"tx":self.transaction,"frozen":self.frozen}))
    }
}
fn write_reply(writer: &mut impl Write, reply: &Value, batch: bool) -> Result<()> {
    if batch {
        let mut bytes = serde_json::to_vec(reply)?;
        ensure!(bytes.len() < 8 << 20, "reply exceeds protocol bound");
        bytes.push(b'\n');
        writer.write_all(&bytes)?;
    } else {
        // Kept only for independent transport A/B. Value's Display formatter
        // can turn every JSON token into a separate VSOCK write/VM exit.
        writeln!(writer, "{}", reply)?;
    }
    Ok(())
}

#[cfg(test)]
mod reply_tests {
    use super::*;

    fn pending(rows: Vec<Range>) -> PendingRanges {
        PendingRanges {
            tx: "tx1".into(),
            root_generation: 4,
            epoch: 5,
            ino: 7,
            page: 11,
            rows,
        }
    }

    #[test]
    fn compact_confirmation_binds_transaction_root_epoch_and_start_cursor() -> Result<()> {
        let p = pending(Vec::new());
        let ack = json!({"tx":"tx1", "root_generation":4, "epoch":5, "ino":7, "page":11});
        p.confirm(&ack, Some(4))?;
        for key in ["tx", "root_generation", "epoch", "ino", "page"] {
            let mut changed = ack.clone();
            changed[key] = if key == "tx" {
                json!("tx2")
            } else {
                json!(999)
            };
            assert!(p.confirm(&changed, Some(4)).is_err());
        }
        assert!(p.confirm(&ack, None).is_err());
        assert!(p.confirm(&ack, Some(6)).is_err());
        Ok(())
    }

    #[test]
    fn compact_failure_discards_candidates_before_any_reconnect() -> Result<()> {
        let mut helper = Helper {
            root: File::open("/")?,
            control: File::open("/dev/null")?,
            reporting: None,
            frozen: true,
            valid: true,
            transaction: Some("tx1".into()),
            root_generation: Some(4),
            maps: HashMap::new(),
            anonymous: None,
            pending: Some(pending(vec![Range::default()])),
        };
        let mut cmd = json!({"op":"handoff-compact","tx":"tx1","root_generation":4,
                             "epoch":5,"ino":7,"page":12});
        assert!(helper
            .command(json!({"op":"report-free","tx":"tx1"}))
            .is_err());
        assert!(helper.command(cmd.clone()).is_err());
        cmd["page"] = json!(11);
        assert!(helper
            .command(cmd.clone())
            .unwrap_err()
            .to_string()
            .contains("missing compact"));
        helper.pending = Some(pending(vec![Range::default()]));
        helper.invalidate();
        assert!(helper.pending.is_none());
        assert!(helper.command(cmd).is_err());
        Ok(())
    }

    #[test]
    fn compact_preserves_file_versions_binding_generations_and_extent_order() {
        let row = |ino, generation, size, logical, binding, revision| Range {
            ino,
            generation,
            size,
            extent: Extent {
                logical,
                offset: logical + 4096,
                length: 4096,
                binding,
                generation: revision,
            },
        };
        let rows = vec![
            row(2, 1, 16384, 0, 0, 1),
            row(2, 1, 16384, 4096, 0, 2),
            row(2, 1, 16384, 8192, 0, 1),
            row(2, 1, 16384, 12288, 1, 1),
            row(2, 2, 16384, 0, 0, 1),
            row(2, 1, 8192, 0, 0, 1),
            row(3, 1, 16384, 0, 0, 1),
        ];
        let [all, none] = pending(rows.clone()).groups(None);
        assert!(none.is_empty());
        assert_eq!(all.len(), 4);
        assert_eq!(all[0].extents.len(), 4);
        let [base, delta] = pending(rows).groups(Some((0, 1)));
        assert_eq!(base.len(), 4);
        assert_eq!(base[0].extents.len(), 2);
        assert_eq!(base[0].extents[1].logical, 8192);
        assert_eq!(delta.len(), 1);
        assert_eq!(delta[0].extents.len(), 2);
        assert_eq!(delta[0].extents[0].generation, 2);
        assert_eq!(delta[0].extents[1].binding, 1);
    }

    #[test]
    fn serialization_preserves_wire_bytes_and_handles_short_writes() {
        struct Sink {
            bytes: Vec<u8>,
            calls: usize,
            limit: usize,
        }
        impl Write for Sink {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                self.calls += 1;
                let n = bytes.len().min(self.limit);
                self.bytes.extend_from_slice(&bytes[..n]);
                Ok(n)
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        let reply = json!({"rows":(0..1024).map(|n|json!({"ino":n,
            "generation":u64::MAX,"path":"quote\" newline\n 中文"})).collect::<Vec<_>>()});
        let mut old = Sink {
            bytes: Vec::new(),
            calls: 0,
            limit: usize::MAX,
        };
        let mut new = Sink {
            bytes: Vec::new(),
            calls: 0,
            limit: usize::MAX,
        };
        let mut short = Sink {
            bytes: Vec::new(),
            calls: 0,
            limit: 37,
        };
        write_reply(&mut old, &reply, false).unwrap();
        write_reply(&mut new, &reply, true).unwrap();
        write_reply(&mut short, &reply, true).unwrap();
        assert_eq!(old.bytes, new.bytes);
        assert_eq!(short.bytes, new.bytes);
        assert!(old.calls > 10000);
        assert_eq!(new.calls, 1);
        println!(
            "1024 rows: legacy writes={}, batched writes={}, bytes={}",
            old.calls,
            new.calls,
            new.bytes.len()
        );
    }
}

fn main() -> Result<()> {
    let mut helper = Helper::new()?;
    let fd = unsafe { libc::socket(libc::AF_VSOCK, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0) };
    ensure!(fd >= 0, "vsock socket: {}", std::io::Error::last_os_error());
    let listener = unsafe { File::from_raw_fd(fd) };
    let mut addr: libc::sockaddr_vm = unsafe { std::mem::zeroed() };
    addr.svm_family = libc::AF_VSOCK as _;
    addr.svm_cid = libc::VMADDR_CID_ANY;
    addr.svm_port = 10555;
    ensure!(
        unsafe {
            libc::bind(
                fd,
                (&addr as *const libc::sockaddr_vm).cast(),
                std::mem::size_of_val(&addr) as _,
            )
        } == 0,
        "vsock bind"
    );
    ensure!(unsafe { libc::listen(fd, 4) } == 0, "vsock listen");
    eprintln!("IDAX helper ready");
    loop {
        let fd = unsafe {
            libc::accept4(
                listener.as_raw_fd(),
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                libc::SOCK_CLOEXEC,
            )
        };
        if fd < 0 {
            continue;
        }
        let mut stream = unsafe { UnixStream::from_raw_fd(fd) };
        // Persistent transaction connection. Read-only probes may use short connections.
        let mut reader = BufReader::new(stream.try_clone()?);
        let mut line = String::new();
        loop {
            line.clear();
            match reader.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
            if line.len() > 4 << 20 {
                break;
            }
            let request = serde_json::from_str::<Value>(&line).context("request JSON");
            let batch = request
                .as_ref()
                .ok()
                .and_then(|r| r["reply_batch"].as_bool())
                .unwrap_or(true);
            let result = request.and_then(|r| helper.command(r));
            let reply = match result {
                Ok(v) => v,
                Err(e) => {
                    if helper.frozen {
                        helper.invalidate();
                    }
                    json!({"error":format!("{e:#}"),"invalidated":helper.frozen})
                }
            };
            if write_reply(&mut stream, &reply, batch).is_err() {
                break;
            }
        }
        if helper.frozen {
            helper.invalidate();
        }
    }
}
