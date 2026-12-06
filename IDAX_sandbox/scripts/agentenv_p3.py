"""Repository, in-process native leases and explicit RAM zero integration."""
import re


def install(edit, edits):
    base='src/sandbox/firecracker/'
    edit(base+'sandbox.rs','''        debug!(snapshot_dir = %snapshot_dir.display(), "pausing sandbox");''','''        let capture_started=std::time::Instant::now();
        let mut pause_ns=0u64;
        debug!(snapshot_dir = %snapshot_dir.display(), "pausing sandbox");''')
    edit(base+'sandbox.rs','''            self.fc_instance.pause().await
        }.await;''','''            let pause_started=std::time::Instant::now();
            let result=self.fc_instance.pause().await;
            pause_ns=pause_started.elapsed().as_nanos() as u64;
            result
        }.await;''')
    edit(base+'sandbox.rs','''        let snapshot_result = self.snapshot_to_dir(snapshot_dir).await;''','''        let prepared_ns=capture_started.elapsed().as_nanos() as u64;
        let snapshot_result = self.snapshot_to_dir(snapshot_dir).await;
        if snapshot_result.is_ok() {
            tokio::fs::write(snapshot_dir.join("capture-timing.json"),serde_json::to_vec(&serde_json::json!({
                "prepare_pause_ns":prepared_ns,"pause_ns":pause_ns,"prepare_ns":prepared_ns-pause_ns,
                "save_ns":capture_started.elapsed().as_nanos() as u64-prepared_ns,
                "capture_ns":capture_started.elapsed().as_nanos() as u64,"gc_enabled":false,"idax":self.idax_capture}))?).await?;
        }''')
    edit('src/sandbox/mod.rs','mod firecracker;','mod firecracker;\npub(crate) use firecracker::idax;')
    edit(base+'config.rs','        let manifest = snapshot.manifest();','''        let manifest = snapshot.manifest();
        anyhow::ensure!(base_common.idax.is_some()==manifest.idax_metadata.is_some(),
            "snapshot storage mode differs from this node's firecracker.storage_mode");
        base_common.idax_metadata=manifest.idax_metadata.clone();''')
    name='src/snapshot/repository/backends/posixfs/artifacts.rs'
    edit(name,'        let committed_layout = self.committed_layout(snapshot_id);','''        let committed_layout = self.committed_layout(snapshot_id);
        let mut manifest = manifest.clone();
        if let Some(metadata)=manifest.idax_metadata.as_ref() {
            let output=crate::sandbox::idax::publish_bundle(metadata,&committed_layout.snapshot_dir().join("idax"))
                .map_err(|e|RepositoryError::backend("publish IDAX inode-preserving bundle",e))?;
            manifest.rootfs.image_config_path=crate::sandbox::idax::validate_bundle(&output)
                .map_err(|e|RepositoryError::backend("validate published IDAX bundle",e))?;
            manifest.idax_metadata=Some(output);
        }''')
    edit(name,'''            manifest,
        )?;
        let memory_layers''','''            &manifest,
        )?;
        let memory_layers''')
    edit(name,'        let rootfs_layers = self.derive_rootfs_layers(&manifest.rootfs.image_config_path, false)?;',
         '''        let rootfs_layers = if manifest.idax_metadata.is_some() {Vec::new()}
            else {self.derive_rootfs_layers(&manifest.rootfs.image_config_path, false)?};''')
    name='src/snapshot/repository/backends/posixfs/runtime.rs'
    edit(name,'''        let rootfs_image_config_path = self
            .materialize_and_pin(''','''        let rootfs_image_config_path = if let Some(metadata)=committed_manifest.idax_metadata.as_ref() {
            crate::sandbox::idax::validate_bundle(metadata)
                .map_err(|e|RepositoryError::backend("resolve IDAX native bundle",e))?
        } else { self
            .materialize_and_pin(''')
    edit(name,'''            .await?;
        let attached_drives = self
            .resolve_attached_drives''','''            .await? };
        let attached_drives = self
            .resolve_attached_drives''')
    name='src/image/cache/service.rs'
    edit(name,'''    async fn release_hold(&self, owner: &ImageCacheHoldOwner) -> Result<()> {
        self.metadata_store()''','''    async fn release_hold(&self, owner: &ImageCacheHoldOwner) -> Result<()> {
        crate::sandbox::idax::release_native(&owner.to_string());
        self.metadata_store()''')
    edit(name,'''        let refs = self
            .commit_store_hard_commits_from_config_paths(
                config_paths,
                "parse image-cache hold config",''','''        let config_paths:Vec<_>=config_paths.into_iter().collect();
        crate::sandbox::idax::pin_native(&owner.to_string(),&config_paths)?;
        let refs = self
            .commit_store_hard_commits_from_config_paths(
                config_paths,
                "parse image-cache hold config",''')
    edit('src/sandbox/backend.rs','    overlaybd_image_config_paths: Vec<PathBuf>,','''    // Native configs transitively hold every radix node/body and saved IDAX
    // binding through the same RuntimeArtifactSet owner in image/cache/service.
    overlaybd_image_config_paths: Vec<PathBuf>,''')
    models='thirdparty/firecracker-client/src/models/'
    edit(models+'dirty_memory_range.rs','pub struct DirtyMemoryRange {','''pub struct DirtyMemoryRange {
    #[serde(default)]
    pub zeroed: bool,
    #[serde(default)]
    pub discarded: bool,''')
    edit(models+'dirty_memory_range.rs','''        DirtyMemoryRange {
            base_host_virt_addr,''','''        DirtyMemoryRange {
            zeroed: false, discarded: false,
            base_host_virt_addr,''')
    edit(models+'dirty_memory_ranges.rs','pub struct DirtyMemoryRanges {','''pub struct DirtyMemoryRanges {
    #[serde(default)]
    pub skipped_zero_pages: u64,''')
    edit(models+'dirty_memory_ranges.rs','''        DirtyMemoryRanges {
            page_size,''','''        DirtyMemoryRanges {
            skipped_zero_pages: 0,
            page_size,''')
    name=base+'overlaybd_snapshot.rs'
    edit(name,'''                base_host_virt_addr / OVERLAYBD_ALIGNMENT,
                false,
                0,''','''                base_host_virt_addr / OVERLAYBD_ALIGNMENT,
                range.zeroed,
                0,''')
    edit(name,'''    .context("compact dirty memory ranges as overlaybd layer")?;

    Ok((data_path, memory_size))''','''    .context("compact dirty memory ranges as overlaybd layer")?;
    let zero_pages:u64=dirty_ranges.ranges.iter().filter(|r|r.zeroed).map(|r|r.length as u64/4096).sum();
    tokio::fs::write(output_dir.join("ram-export.json"),serde_json::to_vec(&serde_json::json!({
        "zero_pages":zero_pages,"skipped_zero_pages":dirty_ranges.skipped_zero_pages,
        "memory_size":memory_size,"ranges":dirty_ranges.ranges}))?).await?;

    Ok((data_path, memory_size))''')
    # Existing test literals need defaults for the two new optional fields.
    previous=edits[name]
    changed=re.sub(r'(DirtyMemoryRange \{\n)(\s+)',r'\1\2zeroed: false, discarded: false,\n\2',previous)
    changed=re.sub(r'(DirtyMemoryRanges \{\n)(\s+)',r'\1\2skipped_zero_pages: 0,\n\2',changed)
    edit(name,previous,changed)
    edit(base+'sandbox.rs','''        let dirty_ranges = self.fc_instance.get_dirty_memory_ranges().await?;''','''        if self.idax_runtime.is_some() && tokio::fs::read_to_string(self.work_dir.path().join("idax-fault")).await.ok().as_deref()==Some("ram") {
            anyhow::bail!("injected RAM export failure after device/KVM state save");
        }
        let dirty_ranges = self.fc_instance.get_dirty_memory_ranges().await?;''')
