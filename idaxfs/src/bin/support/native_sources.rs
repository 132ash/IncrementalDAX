//! Native index runs and descriptor transfer for the guest cache controller.
use anyhow::{ensure, Context, Result};
use overlaybd::{image_file::ImageFile, index_file::PageSource};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs::File,
    io::Write,
    os::{
        fd::AsRawFd,
        unix::{fs::MetadataExt, net::UnixStream},
    },
};

pub struct Reply {
    pub value: Value,
    pub files: Vec<File>,
}

impl From<Value> for Reply {
    fn from(value: Value) -> Self {
        Self {
            value,
            files: Vec::new(),
        }
    }
}

pub async fn block_root(image: &ImageFile, request: &Value) -> Result<Reply> {
    let (index, mutable) = image.native_index_state().await?;
    if let Some(generation) = request["generation"].as_u64() {
        ensure!(generation == index.root.generation, "block index changed during association");
    }
    let cursor = usize::try_from(request["cursor"].as_u64().unwrap_or(0))?;
    let mutable_cursor = usize::try_from(request["mutable_cursor"].as_u64().unwrap_or(0))?;
    let resources: Vec<_> = [("body", &index.root.sources), ("node", &index.root.nodes)]
        .into_iter().flat_map(|(kind, files)| files.iter().enumerate()
            .filter_map(move |(slot, file)| file.as_ref().map(|file| (kind, slot, file)))).collect();
    ensure!(cursor <= resources.len(), "block resource cursor exceeds table");
    ensure!(mutable_cursor <= mutable.len(), "mutable cursor exceeds coverage");
    let end = (cursor + 200).min(resources.len());
    let mutable_end = mutable_cursor.saturating_add(2048).min(mutable.len());
    let mut files = Vec::new(); let mut sources = Vec::new();
    for (kind, slot, source) in &resources[cursor..end] {
        let file = File::open(&source.path)?; let stat = file.metadata()?;
        ensure!(stat.is_file() && stat.mode() & 0o222 == 0 && stat.len() == source.bytes,
            "block index resource changed");
        sources.push(json!({"descriptor":files.len(),"kind":kind,"slot":slot,
            "device":stat.dev(),"inode":stat.ino(),"bytes":stat.len(),"readonly_mode":true}));
        files.push(file);
    }
    let (lookups, visited_nodes) = index.lookup_counts();
    Ok(Reply { value: json!({"root":index.root,"path":index.path,"sources":sources,
        "cursor":end,"complete":end == resources.len(),"lookup_calls":lookups,
        "lookup_nodes":visited_nodes,"mutable_cursor":mutable_end,
        "mutable_complete":mutable_end == mutable.len(),"mutable_count":mutable.len(),
        "mutable":mutable[mutable_cursor..mutable_end].iter().map(|m|
            json!({"logical":m.offset()*512,"length":m.length() as u64*512})).collect::<Vec<_>>()}), files })
}

pub async fn resolve(image: &ImageFile, request: &Value) -> Result<Reply> {
    let offset = request["offset"]
        .as_u64()
        .context("source offset required")?;
    let length = request["length"]
        .as_u64()
        .context("source length required")?;
    // The controller batches requests. Bound index/result memory independently
    // of guest image size, including a maximally fragmented native index.
    ensure!(length <= 256 << 20, "source query exceeds 256 MiB");
    let runs = image.source_runs(offset, length).await?;
    let mut files = Vec::new();
    let mut identities = BTreeMap::new();
    let mut sources = Vec::new();
    let mut extents = Vec::new();
    for run in runs {
        let mut row = json!({"logical":run.logical,"length":run.length});
        match run.source {
            PageSource::Buffered => row["kind"] = json!("buffered"),
            PageSource::Zero => row["kind"] = json!("zero"),
            PageSource::Immutable(source) => {
                if let Some(file) = source.shared_file().await? {
                    let stat = file.metadata()?;
                    ensure!(
                        stat.is_file()
                            && source.offset() <= stat.len()
                            && run.length <= stat.len() - source.offset(),
                        "source exceeds backing file"
                    );
                    let key = (stat.dev(), stat.ino());
                    let index = if let Some(&index) = identities.get(&key) {
                        index
                    } else {
                        ensure!(
                            files.len() < 253,
                            "too many descriptors in one source reply"
                        );
                        let index = files.len();
                        sources.push(json!({"descriptor":index,"device":key.0,"inode":key.1,
                            "bytes":stat.len(),"readonly_mode":stat.mode() & 0o222 == 0}));
                        identities.insert(key, index);
                        files.push(file);
                        index
                    };
                    row["kind"] = json!("immutable");
                    row["source"] = json!(index);
                    row["file_offset"] = json!(source.offset());
                } else {
                    row["kind"] = json!("buffered");
                    row["reason"] = json!("source_requires_materialization");
                }
            }
        }
        extents.push(row);
    }
    Ok(Reply {
        value: json!({"offset":offset,"length":length,"sources":sources,"runs":extents}),
        files,
    })
}

pub fn send(stream: &mut UnixStream, reply: &Reply) -> Result<()> {
    let mut bytes = serde_json::to_vec(&reply.value)?;
    bytes.push(b'\n');
    if reply.files.is_empty() {
        stream.write_all(&bytes)?;
        return Ok(());
    }
    let descriptors: Vec<_> = reply.files.iter().map(AsRawFd::as_raw_fd).collect();
    // usize storage provides cmsghdr alignment; the kernel duplicates each
    // descriptor into the receiver, so no daemon registry or lease ID remains.
    let size =
        unsafe { libc::CMSG_SPACE(std::mem::size_of_val(descriptors.as_slice()) as _) } as usize;
    let mut control = vec![0usize; size.div_ceil(std::mem::size_of::<usize>())];
    let mut iov = libc::iovec {
        iov_base: bytes.as_mut_ptr().cast(),
        iov_len: bytes.len(),
    };
    let mut message: libc::msghdr = unsafe { std::mem::zeroed() };
    message.msg_iov = &mut iov;
    message.msg_iovlen = 1;
    message.msg_control = control.as_mut_ptr().cast();
    message.msg_controllen = size;
    unsafe {
        let header = libc::CMSG_FIRSTHDR(&message);
        (*header).cmsg_level = libc::SOL_SOCKET;
        (*header).cmsg_type = libc::SCM_RIGHTS;
        (*header).cmsg_len =
            libc::CMSG_LEN(std::mem::size_of_val(descriptors.as_slice()) as _) as usize;
        std::ptr::copy_nonoverlapping(
            descriptors.as_ptr().cast::<u8>(),
            libc::CMSG_DATA(header),
            std::mem::size_of_val(descriptors.as_slice()),
        );
    }
    let count = loop {
        let count = unsafe { libc::sendmsg(stream.as_raw_fd(), &message, libc::MSG_NOSIGNAL) };
        if count >= 0 {
            break count as usize;
        }
        let error = std::io::Error::last_os_error();
        if error.kind() != std::io::ErrorKind::Interrupted {
            return Err(error.into());
        }
    };
    ensure!(count > 0, "source descriptor transfer made no progress");
    stream.write_all(&bytes[count..])?;
    Ok(())
}
