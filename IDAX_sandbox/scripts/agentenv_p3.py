"""Repository, in-process native leases and explicit RAM zero integration."""
import re


def install(edit, edits):
    base='src/sandbox/firecracker/'
    edit(base+'manifest.rs','''        let manifest = FirecrackerSnapshotManifest {
''','''        let manifest = FirecrackerSnapshotManifest {
            idax_metadata: None,
''')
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
    edit(name,'''        let report = self.run_gc(live_refs, !reconciled).await?;
        Ok(ImageCacheGcSummary::from_report(&report))''','''        let gc_started=std::time::Instant::now();
        let report = self.run_gc(live_refs, !reconciled).await?;
        if let Ok(path)=std::env::var("IDAX_GC_TRACE") {
            use std::io::Write;
            let mut reasons=std::collections::BTreeMap::<&str,usize>::new();
            for blocked in &report.blocked {
                let key=match &blocked.reason {
                    ImageCacheGcBlockedReason::RootedByConfig{..}=>"rooted",
                    ImageCacheGcBlockedReason::Held{..}=>"held",
                    ImageCacheGcBlockedReason::LiveRuntime{..}=>"live_runtime",
                    ImageCacheGcBlockedReason::Unverifiable(_)=>"unverifiable",
                    ImageCacheGcBlockedReason::DeleteFailed(_)=>"delete_failed",
                };
                *reasons.entry(key).or_default()+=1;
            }
            let mut file=std::fs::OpenOptions::new().create(true).append(true).open(path)?;
            writeln!(file,"{}",serde_json::json!({"gc_ns":gc_started.elapsed().as_nanos() as u64,
                "collected":report.collected,"freed_bytes":report.freed_bytes,"retained_reasons":reasons}))?;
        }
        Ok(ImageCacheGcSummary::from_report(&report))''')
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
                range.zeroed && std::env::var("IDAX_RAM_ZEROED").as_deref()!=Ok("off"),
                0,''')
    edit(name,'''    .context("compact dirty memory ranges as overlaybd layer")?;

    Ok((data_path, memory_size))''','''    .context("compact dirty memory ranges as overlaybd layer")?;
    let zeroed_mode=std::env::var("IDAX_RAM_ZEROED").unwrap_or_else(|_|"on".into());
    anyhow::ensure!(zeroed_mode=="on" || zeroed_mode=="off", "IDAX_RAM_ZEROED must be on or off");
    let detected_zero_pages:u64=dirty_ranges.ranges.iter().filter(|r|r.zeroed).map(|r|r.length as u64/4096).sum();
    let zero_pages=if zeroed_mode=="off" {0} else {detected_zero_pages};
    tokio::fs::write(output_dir.join("ram-export.json"),serde_json::to_vec(&serde_json::json!({
        "zero_pages":zero_pages,"detected_zero_pages":detected_zero_pages,"zeroed_enabled":zeroed_mode=="on",
        "skipped_zero_pages":dirty_ranges.skipped_zero_pages,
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


def install_timing(edit):
    """Add timing spans without changing fork ordering or retry policy."""
    base = 'src/sandbox/firecracker/'
    edit(base+'mod.rs', 'pub(crate) mod idax;', 'pub(crate) mod idax;\nmod fork_timing;')
    name = base+'sandbox.rs'
    edit(name, '    ) -> SandboxCaptureResult<Vec<SandboxForkResult>> {',
         '    ) -> SandboxCaptureResult<Vec<SandboxForkResult>> {\n'
         '        let _fork = super::fork_timing::span(self.work_dir.path(), "fork_total");')
    edit(name, '        let snapshot_config = match FirecrackerSandbox::pause(self).await {',
         '        let capture_span = super::fork_timing::span(self.work_dir.path(), "capture");\n'
         '        let snapshot_config = match FirecrackerSandbox::pause(self).await {')
    edit(name, '        let children = spec',
         '        let children_span = super::fork_timing::span(self.work_dir.path(), "children_construct");\n'
         '        let children = spec')
    edit(name, '        let start_results = futures::future::join_all(children.into_iter().map(|child| {',
         '        drop(children_span);\n'
         '        let start_results = futures::future::join_all(children.into_iter().map(|child| {')
    edit(name, 'Err(error) => return self.recover_capture_failure("fork snapshot", error).await,\n        };',
         'Err(error) => return self.recover_capture_failure("fork snapshot", error).await,\n        };\n'
         '        drop(capture_span);')
    edit(name, '    pub async fn resume(&self) -> Result<()> {',
         '    pub async fn resume(&self) -> Result<()> {\n'
         '        let _resume = super::fork_timing::span(self.work_dir.path(), "parent_resume_thaw");')
    edit(name, '    pub(crate) async fn wait_for_ready(&self) -> Result<()> {',
         '    pub(crate) async fn wait_for_ready(&self) -> Result<()> {\n'
         '        let _ready = super::fork_timing::span(self.work_dir.path(), "child_envd_ready");')
    edit(name, '    async fn start_resume(&mut self, config: FirecrackerSnapshotConfig) -> Result<()> {',
         '    async fn start_resume(&mut self, config: FirecrackerSnapshotConfig) -> Result<()> {\n'
         '        let _child = super::fork_timing::span(self.work_dir.path(), "child_start_resume");\n'
         '        let storage_span = super::fork_timing::span(self.work_dir.path(), "child_storage_broker");')
    edit(name, '        // ── Network + Firecracker spawn ──',
         '        drop(storage_span);\n'
         '        let launch_span = super::fork_timing::span(self.work_dir.path(), "child_fc_launch");\n'
         '        // ── Network + Firecracker spawn ──')
    edit(name, '        // Override the network interface to use the new tap0 in our namespace',
         '        drop(launch_span);\n'
         '        let load_span = super::fork_timing::span(self.work_dir.path(), "child_load_snapshot");\n'
         '        // Override the network interface to use the new tap0 in our namespace')
    edit(name, '        // A volume absent from the source state was loaded as a placeholder.',
         '        drop(load_span);\n'
         '        // A volume absent from the source state was loaded as a placeholder.')
    edit(name, '        if let Some(idax)=&self.idax_runtime { idax.call(serde_json::json!({"op":"restore-ready"})).await?; }\n        self.fc_instance.resume().await?;',
         '        if let Some(idax)=&self.idax_runtime { idax.call(serde_json::json!({"op":"restore-ready"})).await?; }\n'
         '        let resume_span = super::fork_timing::span(self.work_dir.path(), "child_resume_vsock_thaw");\n'
         '        self.fc_instance.resume().await?;')
    edit(name, '        debug!("sandbox restored from snapshot config");',
         '        drop(resume_span);\n        debug!("sandbox restored from snapshot config");')
