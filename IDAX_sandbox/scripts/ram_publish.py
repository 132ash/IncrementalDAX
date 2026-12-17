"""Install bounded streaming SHA-256 for raw RAM snapshots and publication counters."""

from pathlib import Path
import shutil

BASE = "src/sandbox/firecracker/"
ROOT = Path(__file__).resolve().parents[1]


def install(edit):
    edit(BASE + "mod.rs", "mod overlaybd_snapshot;", "mod overlaybd_snapshot;\npub(crate) mod ram_publish;")
    edit("src/sandbox/mod.rs", "pub(crate) use firecracker::idax;",
         "pub(crate) use firecracker::{idax, ram_publish};")
    name = BASE + "manifest.rs"
    edit(name, "pub struct FirecrackerSnapshotManifest {", """pub struct FirecrackerSnapshotManifest {
    #[serde(skip)]
    pub(crate) ram_receipt: Option<super::ram_publish::Receipt>,""")
    for prefix in ["Self", "let manifest = FirecrackerSnapshotManifest"]:
        anchor = f"{prefix} {{\n            idax_metadata: None,"
        edit(name, anchor, anchor + "\n            ram_receipt: None,")

    name = BASE + "overlaybd_snapshot.rs"
    edit(name, """    concurrency: usize,
) -> Result<()> {
    let lower_tmp""", """    concurrency: usize,
) -> Result<Option<super::ram_publish::Receipt>> {
    let lower_tmp""")
    edit(name, "        let commit_args = create_commit_args(output_file, mode, concurrency).await?;",
         """        let mut commit_args = create_commit_args(output_file, mode, concurrency).await?;
        let stream = if mode == OverlaybdCompactOutput::Raw && super::ram_publish::enabled()? {
            super::ram_publish::Stream::start(&mut commit_args, &lower_tmp)
        } else {
            None
        };""")
    edit(name, """        Ok(())
    }
    .await;

    if build_result.is_err()""", """        Ok(match stream {
            Some(stream) => stream.finish().await,
            None => None,
        })
    }
    .await;

    if build_result.is_err()""")
    edit(name, "    publish_memory_overlaybd_layer(\n        &src_layers,",
         "    let receipt = publish_memory_overlaybd_layer(\n        &src_layers,")
    edit(name, "    Ok((data_path, memory_size))", "    Ok((data_path, memory_size, receipt))")
    for file in [name, BASE + "sandbox.rs"]:
        edit(file, "-> Result<(PathBuf, u64)> {",
             "-> Result<(PathBuf, u64, Option<super::ram_publish::Receipt>)> {")

    name = BASE + "sandbox.rs"
    edit(name, "let (mem_layer_path, mem_virtual_size) = self",
         "let (mem_layer_path, mem_virtual_size, receipt) = self")
    edit(name, "        manifest.idax_metadata=snapshot_common.idax_metadata.clone();",
         """        manifest.idax_metadata=snapshot_common.idax_metadata.clone();
        manifest.ram_receipt = receipt;""")
    edit(name, """        let dirty_ranges = self.fc_instance.get_dirty_memory_ranges().await?;
        convert_dirty_memory_to_overlaybd(""", """        let scan = std::time::Instant::now();
        let dirty_ranges = self.fc_instance.get_dirty_memory_ranges().await?;
        let export = std::time::Instant::now();
        let result = convert_dirty_memory_to_overlaybd(""")
    edit(name, '        .context("convert dirty memory ranges to overlaybd layer")',
         '''        .context("convert dirty memory ranges to overlaybd layer")?;
        let data = serde_json::json!({
            "ram_scan_ns": export.duration_since(scan).as_nanos() as u64,
            "ram_export_ns": export.elapsed().as_nanos() as u64,
            "ram_dirty_bytes": dirty_ranges.ranges.iter().map(|r| r.length as u64).sum::<u64>(),
            "ram_discarded_bytes": dirty_ranges.ranges.iter().filter(|r| r.discarded).map(|r| r.length as u64).sum::<u64>(),
            "ram_zeroed_bytes": dirty_ranges.ranges.iter().filter(|r| r.zeroed).map(|r| r.length as u64).sum::<u64>(),
        });
        tokio::fs::write(snapshot_dir.join("ram-timing.json"), serde_json::to_vec(&data)?).await?;
        Ok(result)''')

    name = "src/snapshot/repository/backends/posixfs/artifacts.rs"
    edit(name, "        let committed_layout = self.committed_layout(snapshot_id);",
         """        let publish = std::time::Instant::now();
        let committed_layout = self.committed_layout(snapshot_id);""")
    edit(name, "        let memory_layers = self.derive_memory_layers(&manifest.memory.image_config_path)?;",
         """        let memory_start = std::time::Instant::now();
        let mut stats = crate::sandbox::ram_publish::PublishStats::default();
        let memory_layers = self.derive_memory_layers(
            &manifest.memory.image_config_path, manifest.ram_receipt.as_ref(), &mut stats,
        )?;
        stats.record(&manifest.vm_state.path, &committed_layout.snapshot_dir(),
                     manifest.ram_receipt.as_ref(), publish, memory_start)
            .map_err(|e| RepositoryError::backend("record snapshot stages", e))?;""")
    edit(name, """        mem_image_config_path: &Path,
    ) -> RepositoryResult<Vec<ManagedLayer>> {""", """        mem_image_config_path: &Path,
        receipt: Option<&crate::sandbox::ram_publish::Receipt>,
        stats: &mut crate::sandbox::ram_publish::PublishStats,
    ) -> RepositoryResult<Vec<ManagedLayer>> {""")
    edit(name, """                    return self.import_managed_layer_with_descriptor(
                        layer_path,
                        &layer.digest,
                        layer.size,
                    );
                }
                self.import_managed_layer_by_hash(layer_path)""", """                    let start = std::time::Instant::now();
                    let managed = self.import_managed_layer_with_descriptor(
                        layer_path, &layer.digest, layer.size,
                    )?;
                    stats.ancestor_ns += start.elapsed().as_nanos() as u64;
                    stats.ancestor_bytes += layer.size;
                    return Ok(managed);
                }
                let source = fs::canonicalize(layer_path)
                    .map_err(|e| RepositoryError::backend("canonicalize RAM layer", e))?;
                let descriptor = if let Some(digest) = receipt.and_then(|r| r.verified(&source)) {
                    stats.reused_bytes += digest.size;
                    digest.clone()
                } else {
                    let start = std::time::Instant::now();
                    let digest = FileDigest::describe_blocking(&source)
                        .map_err(|e| RepositoryError::backend("hash RAM layer", e))?;
                    stats.rehash_ns += start.elapsed().as_nanos() as u64;
                    stats.rehash_bytes += digest.size;
                    digest
                };
                let start = std::time::Instant::now();
                let result = self.store_managed_layer(&source, &descriptor.sha256,
                    descriptor.size, overlaybd_layer_uuid(&source), &mut stats.sync_ns);
                stats.store_ns += start.elapsed().as_nanos() as u64;
                result""")
    edit(name, """        uuid: Option<String>,
    ) -> RepositoryResult<crate::snapshot::ManagedLayer> {""", """        uuid: Option<String>,
        sync_ns: &mut u64,
    ) -> RepositoryResult<crate::snapshot::ManagedLayer> {""")
    edit(name, "self.store_managed_layer(&canonical, digest, size, overlaybd_layer_uuid(&canonical))?",
         "self.store_managed_layer(&canonical, digest, size, overlaybd_layer_uuid(&canonical), &mut 0)?")
    edit(name, """            descriptor.size,
            overlaybd_layer_uuid(&canonical),
        )?;""", """            descriptor.size,
            overlaybd_layer_uuid(&canonical),
            &mut 0,
        )?;""")
    edit(name, """        hard_link_or_copy_managed_layer(source, &destination, parent)?;
        sync_dir(parent)?;""", """        hard_link_or_copy_managed_layer(source, &destination, parent, sync_ns)?;
        let start = std::time::Instant::now();
        sync_dir(parent)?;
        *sync_ns += start.elapsed().as_nanos() as u64;""")
    edit(name, """    destination_parent: &Path,
) -> RepositoryResult<()> {
    match fs::hard_link(source, destination) {
        Ok(()) => {
            finalize_hard_linked_file(destination)?;""", """    destination_parent: &Path,
    sync_ns: &mut u64,
) -> RepositoryResult<()> {
    match fs::hard_link(source, destination) {
        Ok(()) => {
            chmod_read_only(destination)?;
            let start = std::time::Instant::now();
            sync_hard_linked_file(destination)?;
            *sync_ns += start.elapsed().as_nanos() as u64;""")
    edit(name, """    chmod_read_only(path)?;
    fs::File::open(path)""", """    chmod_read_only(path)?;
    sync_hard_linked_file(path)
}

fn sync_hard_linked_file(path: &Path) -> RepositoryResult<()> {
    fs::File::open(path)""")
    edit(name, """    temp.as_file().sync_all().map_err(|error| {
        RepositoryError::backend(
            format!("sync temp managed layer '{}'", temp.path().display()),""",
         """    let start = std::time::Instant::now();
    temp.as_file().sync_all().map_err(|error| {
        RepositoryError::backend(
            format!("sync temp managed layer '{}'", temp.path().display()),""")
    edit(name, "    match temp.persist_noclobber(destination) {",
         "    *sync_ns += start.elapsed().as_nanos() as u64;\n    match temp.persist_noclobber(destination) {")


def prepare(tree):
    """Apply after build_performance.prepare in a private experiment tree."""
    def edit(name, old, new):
        path = tree / name
        current = path.read_text()
        if current.count(old) != 1:
            raise ValueError(f"unexpected RAM integration anchor in {name}: {old[:100]}")
        path.write_text(current.replace(old, new))

    if "mod ram_publish;" not in (tree / BASE / "mod.rs").read_text():
        install(edit)
    shutil.copy2(ROOT / "src/agentenv/ram_publish.rs", tree / BASE / "ram_publish.rs")
