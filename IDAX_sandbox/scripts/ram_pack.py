"""Install RAM-only packing. All disk compaction callers keep the original behavior."""


def storage(edit):
    edit('lsmt/file/mod.rs', 'pub use helper::{compact_to,',
         'pub use helper::{compact_ram_to, compact_to,')
    name = 'lsmt/file/helper.rs'
    edit(name, 'struct PreparedCompactChunk {', '''#[path = "ram_pack.rs"]
mod ram_pack;

struct PreparedCompactChunk {''')
    signature = '''pub async fn compact_to(
    src_layers: &[Arc<dyn VirtualFile>],
    mappings: &[SegmentMapping],
    virtual_size: u64,
    commit_args: CommitArgs,
) -> Result<()> {'''
    edit(name, signature, signature + '''
    compact_ram_to(src_layers, mappings, virtual_size, commit_args, false).await
}

pub async fn compact_ram_to(
    src_layers: &[Arc<dyn VirtualFile>],
    mappings: &[SegmentMapping],
    virtual_size: u64,
    commit_args: CommitArgs,
    pack_ram: bool,
) -> Result<()> {''')
    edit(name, '''                zero.moffset = dest_moffset;
                compact_index.push(zero);
                // NOTE:''', '''                zero.moffset = if pack_ram { HEADER_SIZE / ALIGNMENT } else { dest_moffset };
                compact_index.push(zero);
                // NOTE:''')
    edit(name, '''        // Phase 2: Copy data blocks, potentially in parallel.
        if concurrency == 1 {''', '''        // Offsets depend on the number of nonzero bytes already emitted.
        if pack_ram {
            dest_moffset = ram_pack::write_chunks(src_layers, writer.as_ref(), chunks, &mut compact_index).await?;
        } else if concurrency == 1 {''')


def server(edit):
    name = 'src/sandbox/firecracker/overlaybd_snapshot.rs'
    edit(name, 'use overlaybd::index_file::compact_to;', 'use overlaybd::index_file::compact_ram_to;')
    edit(name, '        compact_to(src_layers, mappings, virtual_size, commit_args)', '''        let pack = match std::env::var("IDAX_RAM_PACK_ZERO").as_deref() {
            Ok("on") => std::env::var("IDAX_RAM_ZEROED").as_deref() != Ok("off"),
            Ok("off") | Err(std::env::VarError::NotPresent) => false,
            _ => anyhow::bail!("IDAX_RAM_PACK_ZERO must be on or off"),
        };
        compact_ram_to(src_layers, mappings, virtual_size, commit_args, pack)''')
