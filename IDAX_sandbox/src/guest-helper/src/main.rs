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
        })
    }
    fn check(&self, r: &Value) -> Result<()> {
        ensure!(
            self.frozen && self.valid && self.transaction.as_deref() == Some(string(r, "tx")?),
            "invalid capture transaction"
        );
        Ok(())
    }
    fn command(&mut self, r: Value) -> Result<Value> {
        match string(&r, "op")? {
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
                ioctl(self.root.as_raw_fd(), 0xc0045877, &mut 0i32)?;
                self.frozen = true;
                self.valid = true;
                self.transaction = Some(tx.into());
            }
            "invalidate" => {
                ensure!(
                    self.transaction.as_deref() == Some(string(&r, "tx")?),
                    "transaction mismatch"
                );
                self.valid = false;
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
                self.reporting
                    .as_mut()
                    .context("page reporting unavailable")?
                    .write_all_at(b"1", 0)
                    .context("checkpoint free-page report")?;
            }
            "prepare-reuse" => {
                self.check(&r)?;
                drop(Anonymous::allocate(number(&r, "bytes")? as usize)?);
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
            "ranges" => {
                self.check(&r)?;
                let mut rows = vec![Range::default(); 256];
                let mut req = Ranges {
                    fd: self.root.as_raw_fd(),
                    count: rows.len() as u32,
                    rows: rows.as_mut_ptr() as u64,
                    ino: r["ino"].as_u64().unwrap_or(0),
                    page: r["page"].as_u64().unwrap_or(0),
                    mode: 1,
                    ..Default::default()
                };
                ioctl(self.control.as_raw_fd(), 0xc0384935, &mut req)?;
                let data:Vec<_>=rows[..req.count as usize].iter().map(|row|json!({"ino":row.ino,"generation":row.generation,"size":row.size,"extent":extent_json(row.extent)})).collect();
                return Ok(
                    json!({"rows":data,"ino":req.ino,"page":req.page,"epoch":req.epoch,"visited":req.visited}),
                );
            }
            "handoff" => {
                self.check(&r)?;
                let rows = r["rows"].as_array().context("rows")?;
                ensure!(rows.len() <= 256, "handoff batch bound");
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
                let mut req = Request {
                    fd: self.root.as_raw_fd(),
                    count: data.len() as u32,
                    rows: data.as_ptr() as u64,
                    cursor: 0,
                    flags: number(&r, "epoch")?,
                };
                ioctl(self.control.as_raw_fd(), 0xc0204936, &mut req)?;
                return Ok(json!({"installed":req.cursor}));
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
            let result = serde_json::from_str(&line)
                .context("request JSON")
                .and_then(|r| helper.command(r));
            let reply = match result {
                Ok(v) => v,
                Err(e) => {
                    if helper.frozen {
                        helper.valid = false;
                    }
                    json!({"error":format!("{e:#}"),"invalidated":helper.frozen})
                }
            };
            if writeln!(stream, "{}", reply).is_err() {
                break;
            }
        }
        if helper.frozen {
            helper.valid = false;
        }
    }
}
