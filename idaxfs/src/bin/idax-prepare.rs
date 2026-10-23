//! Line-oriented adapter for the background queue. HTTP is deliberately a
//! small finite-timeout test source; production sources use LayerSource too.
use anyhow::{ensure, Context, Result};
use incremental_dax::{
    background::{PreparationQueue, Ticket},
    catalog::LayerCatalog,
    repository::ViewRepository,
    shared_pages::SharedPageStore,
    sources::{LayerSource, PagePreparer},
    view::{Address, ViewIndex},
};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    io::{self, BufRead, Read, Write},
    net::TcpStream,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::PathBuf,
    sync::Arc,
    time::Duration,
};

struct HttpSource {
    address: String,
}
impl LayerSource for HttpSource {
    fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
        let mut stream =
            TcpStream::connect_timeout(&self.address.parse()?, Duration::from_secs(5))?;
        stream.set_read_timeout(Some(Duration::from_secs(30)))?;
        stream.set_write_timeout(Some(Duration::from_secs(5)))?;
        write!(
            stream,
            "GET /{offset}/{length} HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n"
        )?;
        let mut response = Vec::new();
        stream
            .take((length + 4096) as u64)
            .read_to_end(&mut response)?;
        ensure!(
            response.starts_with(b"HTTP/1.0 200 "),
            "HTTP preparation failed"
        );
        let split = response
            .windows(4)
            .position(|v| v == b"\r\n\r\n")
            .context("invalid HTTP response")?;
        let body = response[split + 4..].to_vec();
        ensure!(body.len() == length, "short HTTP preparation");
        Ok(body)
    }
}
fn emit(value: Value) -> Result<()> {
    println!("{value}");
    io::stdout().flush()?;
    Ok(())
}
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(
        args.len() == 4,
        "usage: idax-prepare CATALOG DESCRIPTOR HTTP_ADDRESS"
    );
    let catalog = LayerCatalog::new(&args[1])?;
    let descriptor = PathBuf::from(&args[2]);
    fs::write(&descriptor, args[3].as_bytes())?;
    fs::set_permissions(&descriptor, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_encoded(
        &format!("remote:{}", descriptor.display()),
        &descriptor,
        4 * 4096,
        "http-test",
    )?;
    let preparer = Arc::new(PagePreparer::new(catalog.clone())?);
    preparer.attach(
        id,
        Arc::new(HttpSource {
            address: args[3].clone(),
        }),
    )?;
    let queue = PreparationQueue::new(SharedPageStore::new(preparer), 2, 3)?;
    let mut tickets: BTreeMap<String, Ticket> = BTreeMap::new();
    emit(json!({"layer": id.0, "workers": 2, "capacity": 3}))?;
    for line in io::stdin().lock().lines() {
        let value: Value = serde_json::from_str(&line?)?;
        let result = (|| -> Result<Value> {
            let name = value["id"].as_str().unwrap_or("");
            match value["op"].as_str().context("missing command")? {
                "submit" => {
                    ensure!(!tickets.contains_key(name), "duplicate request ID");
                    let offset = value["offset"].as_u64().context("missing offset")?;
                    let generation = value["generation"].as_u64().context("missing generation")?;
                    let view =
                        ViewIndex::empty(4096).apply(0, 4096, Address::Layer { id, offset })?;
                    let ticket = queue.submit(&view, 0, generation)?;
                    let source_key = ticket.key().to_owned();
                    tickets.insert(name.into(), ticket);
                    Ok(json!({"accepted": true, "source_key": source_key}))
                }
                "poll" => {
                    let ticket = tickets.get(name).context("unknown request")?;
                    match ticket.poll() {
                        None => Ok(json!({"pending": true})),
                        Some(Err(error)) => Ok(json!({"failed": error})),
                        Some(Ok(handle)) => {
                            let region = handle.region();
                            let meta = fs::metadata(&region.path)?;
                            Ok(
                                json!({"ready": true, "generation": ticket.generation, "source_key": ticket.key(),
                                "page": region.page, "path": region.path, "file_offset": region.offset,
                                "device": meta.dev(), "inode": meta.ino(), "length": 4096}),
                            )
                        }
                    }
                }
                "cancel" | "release" => {
                    tickets.remove(name).context("unknown request")?;
                    Ok(json!({"released": true}))
                }
                "stats" => {
                    let s = queue.stats();
                    Ok(json!({"outstanding": s.outstanding,
                    "submitted": s.submitted, "completed": s.completed, "canceled": s.canceled}))
                }
                "save-view" => {
                    let repo = ViewRepository::new(catalog.clone())?;
                    let base = repo.load_view(value["base"].as_str().context("missing base")?)?;
                    let mut view = base.view().clone();
                    for page in value["pages"].as_array().context("missing pages")? {
                        view = view.apply(
                            page["logical"].as_u64().context("missing logical")?,
                            4096,
                            Address::Layer {
                                id,
                                offset: page["offset"].as_u64().context("missing source offset")?,
                            },
                        )?;
                    }
                    repo.save_view(value["name"].as_str().context("missing view name")?, &view)?;
                    Ok(json!({"saved": true}))
                }
                "delete-view" => {
                    ViewRepository::new(catalog.clone())?
                        .delete_view(value["name"].as_str().context("missing view name")?)?;
                    Ok(json!({"deleted": true}))
                }
                "gc" => Ok(json!({"collected": ViewRepository::new(catalog.clone())?.collect()?})),
                _ => anyhow::bail!("unknown command"),
            }
        })();
        emit(result.unwrap_or_else(|e| json!({"error": format!("{e:#}")})))?;
    }
    drop(tickets);
    Ok(())
}
