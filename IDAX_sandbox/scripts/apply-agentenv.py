#!/usr/bin/env python3
"""Generate the AgentENV integration without touching the original checkout."""
from pathlib import Path
import difflib
import shutil
import sys
from agentenv_p3 import install as install_p3

ROOT=Path(__file__).resolve().parents[1]
TREE=ROOT/'vendor/agentenv'
BASE=ROOT/'build/integrated/agentenv-integration-base'
LAST=ROOT/'build/integrated/agentenv-integration-last'
sys.path.insert(0, str(ROOT/'improvements/M1.5_fork/experiment/scripts'))
from instrument_agentenv import install as install_timing


def main():
    edits={}
    def edit(name,old,new):
        if name not in edits:
            base=BASE/name;base.parent.mkdir(parents=True,exist_ok=True)
            if not base.exists():shutil.copyfile(TREE/name,base)
            current=(TREE/name).read_text()
            if current!=base.read_text() and (not (LAST/name).exists() or current!=(LAST/name).read_text()):
                raise SystemExit('Unrecognized source edits: '+name)
            edits[name]=base.read_text()
        if edits[name].count(old)!=1:raise SystemExit('Non-unique anchor: '+name+': '+old[:100])
        edits[name]=edits[name].replace(old,new)
    base='src/sandbox/firecracker/'
    edit('src/cfg.rs','pub struct UblkOverlaybdTomlConfig {','''pub struct UblkOverlaybdTomlConfig {
    /// Use aligned O_DIRECT body I/O; metadata remains buffered.
    #[config(default = false)]
    pub body_direct_io: bool,''')
    edit('src/setup/deps.rs','"ioEngine": 0,','"ioEngine": if app_config.ublk.overlaybd.body_direct_io {2} else {0},')
    edit(base+'mod.rs','mod config;','mod config;\nmod broker;\npub(crate) mod idax;\npub(crate) mod native_gc;')
    edit(base+'config.rs','    pub(super) managed_snapshot_root: Option<Arc<PersistentSnapshotRootGuard>>,','''    pub(super) managed_snapshot_root: Option<Arc<PersistentSnapshotRootGuard>>,
    #[serde(skip)]
    pub(super) native_bundle: Option<Arc<super::native_gc::BundleGuard>>,''')
    edit('src/cfg.rs','pub struct FirecrackerConfig {','''pub struct FirecrackerConfig {
    #[config(default = "overlaybd")]
    pub storage_mode: String,
    pub idax_broker: Option<PathBuf>,
    pub idax_native: Option<PathBuf>,
    pub idax_cache: Option<PathBuf>,
    #[config(default = true)]
    pub idax_require_kvm_source: bool,''')
    edit(base+'config.rs','pub struct FirecrackerCommonConfig {','''pub struct FirecrackerCommonConfig {
    #[serde(default)]
    pub idax: Option<super::idax::Config>,
    #[serde(default)]
    pub idax_metadata: Option<PathBuf>,''')
    edit(base+'config.rs','''        Self {
            firecracker_binary,
            tools_drive_version,''','''        Self {
            idax: None,
            idax_metadata: None,
            firecracker_binary,
            tools_drive_version,''')
    edit(base+'config.rs','        common.envd_version = config.envd.version.clone();','        common.idax = super::idax::Config::from_app(config)?;\n        common.envd_version = config.envd.version.clone();')
    edit(base+'manifest.rs','pub struct FirecrackerSnapshotManifest {','''pub struct FirecrackerSnapshotManifest {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idax_metadata: Option<PathBuf>,''')
    edit(base+'manifest.rs','''            version: MANIFEST_FORMAT_VERSION,
            vm_state: FirecrackerVmStateArtifacts {
                path: vm_state_path.into(),''','''            idax_metadata: None,
            version: MANIFEST_FORMAT_VERSION,
            vm_state: FirecrackerVmStateArtifacts {
                path: vm_state_path.into(),''')
    edit(base+'instance.rs','        drive.is_read_only = Some(read_only);','''        drive.is_read_only = Some(read_only);
        // Only the writable workload disk needs guest FLUSH negotiation.
        // Keep the immutable tools drive and any extra drives unchanged.
        if drive_id == crate::sandbox::extra_drive::USER_ROOTFS_DRIVE_ID && !read_only {
            drive.cache_type = Some(firecracker_client::models::drive::CacheType::Writeback);
        }''')
    edit(base+'instance.rs','    process: Option<Child>,','    process: Option<Child>,\n    idax: Option<bool>,')
    edit(base+'instance.rs','            process: None,','            process: None,\n            idax: None,')
    edit(base+'instance.rs','    pub fn pid(&self) -> Result<Pid> {','''    pub fn enable_idax(&mut self, require_source: bool) { self.idax=Some(require_source); }

    pub async fn configure_idax_vsock(&self) -> Result<()> {
        self.client.request_no_content(Method::PUT,"/vsock",Some(&serde_json::json!({
            "guest_cid":3,"uds_path":"idax.vsock"}))).await
    }

    pub fn pid(&self) -> Result<Pid> {''')
    edit(base+'instance.rs','        cmd.process_group(0);','''        cmd.process_group(0);
        cmd.env_remove("IDAX_CONTROL_SOCKET").env_remove("IDAX_REQUIRE_KVM_SOURCE");
        if let Some(require_source) = self.idax {
            cmd.env("IDAX_CONTROL_SOCKET", self.work_dir.join("idax.sock"));
            if require_source { cmd.env("IDAX_REQUIRE_KVM_SOURCE","1"); }
        }''')
    edit(base+'sandbox.rs','    rootfs_runtime: Option<OverlaybdRuntimeHandle>,','''    rootfs_runtime: Option<OverlaybdRuntimeHandle>,
    idax_runtime: Option<super::idax::Runtime>,
    idax_capture: Option<serde_json::Value>,''')
    edit(base+'sandbox.rs','            rootfs_runtime: None,','            rootfs_runtime: None,\n            idax_runtime: None,\n            idax_capture: None,')
    edit(base+'sandbox.rs','        let fc_instance = FirecrackerInstance::new(work_dir.path().to_path_buf());','''        let mut fc_instance = FirecrackerInstance::new(work_dir.path().to_path_buf());
        if let Some(idax) = &launch.common().idax { fc_instance.enable_idax(idax.require_kvm_source); }''')
    start='        // ── User image: overlaybd via ublk, writable, per-sandbox ──'
    end='        // ── Boot args: init=/init (tools drive has init baked in) ──'
    # Prime this file through a preceding edit, then wrap the existing path.
    text=edits[base+'sandbox.rs'];a=text.index(start);b=text.index(end,a)
    old=text[a:b]
    new='''        if let Some(idax) = &config.common.idax {
            let source=config.common.rootfs_image_config.as_ref().context("IDAX image config")?;
            anyhow::ensure!(!source.read_only,"M1 requires a writable native upper");
            let runtime=super::idax::Runtime::start(idax,work_dir,&source.image_config_path,
                &global_config.ublk.overlaybd.global_config_path,config.common.rootfs_virtual_size,None).await?;
            std::os::unix::fs::symlink(&runtime.device,work_dir.join(USER_ROOTFS_DRIVE_PATH))?;
            self.current_rootfs_virtual_size=Some(runtime.size);
            self.rootfs_image_config_path=Some(work_dir.join("native/image.json"));
            self.idax_runtime=Some(runtime);
        } else {
'''+old+'''        }

'''
    edit(base+'sandbox.rs',old,new)
    edit(base+'sandbox.rs','''        self.fc_instance.start().await?;
        debug!("fresh sandbox started");''','''        if self.idax_runtime.is_some() { self.fc_instance.configure_idax_vsock().await?; }
        self.fc_instance.start().await?;
        if let Some(idax)=&self.idax_runtime { idax.call(serde_json::json!({"op":"fresh"})).await?; }
        debug!("fresh sandbox started");''')
    edit(base+'sandbox.rs','''        self.fc_instance.pause().await?;

        tokio::fs::create_dir_all(snapshot_dir)''','''        tokio::fs::create_dir_all(snapshot_dir).await?;
        self.idax_capture=None;
        let preparation=async {
            if let Some(idax)=&self.idax_runtime {
                self.idax_capture=Some(idax.call(serde_json::json!({"op":"capture","destination":snapshot_dir})).await?);
            }
            self.fc_instance.pause().await
        }.await;
        if let Err(error)=preparation {
            Self::cleanup_failed_snapshot_dir(snapshot_dir).await;
            return Err(error);
        }

        tokio::fs::create_dir_all(snapshot_dir)''')
    edit(base+'sandbox.rs','        let (base_rootfs_path, rootfs_virtual_size) = if self.uses_overlaybd_ublk() {','''        let (base_rootfs_path, rootfs_virtual_size) = if let Some(capture)=&self.idax_capture {
            (PathBuf::from(capture["image"].as_str().context("captured IDAX root")?),self.snapshot_rootfs_virtual_size()?)
        } else if self.uses_overlaybd_ublk() {''')
    edit(base+'sandbox.rs','        let mut snapshot_common = self.launch.common().clone();','''        let mut snapshot_common = self.launch.common().clone();
        if let Some(capture)=&self.idax_capture {
            snapshot_common.idax_metadata=Some(PathBuf::from(capture["metadata"].as_str().context("captured IDAX metadata")?));
        }''')
    edit(base+'sandbox.rs','        manifest.volume_drive_slots = snapshot_common.volume_drive_slots;','        manifest.idax_metadata=snapshot_common.idax_metadata.clone();\n        manifest.volume_drive_slots = snapshot_common.volume_drive_slots;')
    edit(base+'sandbox.rs','''        debug!("resuming paused sandbox in-place");
        self.fc_instance.resume().await''','''        debug!("resuming paused sandbox in-place");
        self.fc_instance.resume().await?;
        if let Some(idax)=&self.idax_runtime { idax.call(serde_json::json!({"op":"thaw"})).await?; }
        Ok(())''')
    edit(base+'sandbox.rs','''        // Clear envd instance
''','''        if let Some(idax)=self.idax_runtime.take() { idax.stop().await?; }

        // Clear envd instance
''')
    edit(base+'sandbox.rs','''        let capture_error = SandboxCaptureError::from(error);''','''        if self.idax_runtime.is_some() {
            let stop=self.stop().await;
            return Err(SandboxCaptureError::terminal(anyhow::anyhow!("IDAX {operation} invalidated; VM stopped: {error:#}; cleanup={stop:?}")));
        }
        let capture_error = SandboxCaptureError::from(error);''')
    edit(base+'sandbox.rs','''        // ── User image: restore overlaybd via ublk ──
        if config.common.ublk_config.is_some() {''','''        // ── User image: restore native upper or OverlayBD ──
        if let Some(idax)=&config.common.idax {
            let metadata=config.common.idax_metadata.as_deref().context("IDAX snapshot metadata missing")?;
            let runtime=super::idax::Runtime::start(idax,fc_cwd,&rootfs_image_config.image_config_path,
                &global_config.ublk.overlaybd.global_config_path,Some(rootfs_virtual_size),Some(metadata)).await?;
            std::os::unix::fs::symlink(&runtime.device,fc_cwd.join(USER_ROOTFS_DRIVE_PATH))?;
            self.rootfs_image_config_path=Some(fc_cwd.join("native/image.json"));
            self.idax_runtime=Some(runtime);
        } else if config.common.ublk_config.is_some() {''')
    edit(base+'sandbox.rs','''        self.fc_instance.resume().await?;

        debug!("sandbox restored from snapshot config");''','''        if let Some(idax)=&self.idax_runtime { idax.call(serde_json::json!({"op":"restore-ready"})).await?; }
        self.fc_instance.resume().await?;
        if let Some(idax)=&self.idax_runtime { idax.call(serde_json::json!({"op":"thaw"})).await?; }

        debug!("sandbox restored from snapshot config");''')
    install_p3(edit, edits)
    install_timing(edit)
    edit(base+'sandbox.rs','        snapshot.managed_snapshot_root = Some(snapshot_root);','''        snapshot.native_bundle = super::native_gc::BundleGuard::new(snapshot.common.idax_metadata.as_deref());
        snapshot.managed_snapshot_root = Some(snapshot_root);''')
    edit(base+'sandbox.rs','    _snapshot_root: Arc<PersistentSnapshotRootGuard>,','''    _snapshot_root: Arc<PersistentSnapshotRootGuard>,
    _native_bundle: Option<Arc<super::native_gc::BundleGuard>>,''')
    edit(base+'sandbox.rs','''            manifest,
            _snapshot_root: snapshot_root,''','''            _native_bundle: super::native_gc::BundleGuard::new(manifest.idax_metadata.as_deref()),
            manifest,
            _snapshot_root: snapshot_root,''')
    for name in (base+'config.rs',base+'sandbox.rs'):
        # All internal constructors (including fixtures) start without a managed
        # native bundle; pause() attaches its ownership guard after capture.
        edits[name]=edits[name].replace('managed_snapshot_root: None,','managed_snapshot_root: None,\n            native_bundle: None,')
    patches=[]
    for name,changed in edits.items():
        if (TREE/name).read_text() != changed:
            (TREE/name).write_text(changed)
        last=LAST/name;last.parent.mkdir(parents=True,exist_ok=True);last.write_text(changed)
        original=(BASE/name).read_text()
        patches.extend(difflib.unified_diff(original.splitlines(True),changed.splitlines(True),fromfile='a/'+name,tofile='b/'+name))
    shutil.copy2(ROOT/'src/agentenv/idax.rs',TREE/base/'idax.rs')
    shutil.copy2(ROOT/'src/agentenv/native_gc.rs',TREE/base/'native_gc.rs')
    shutil.copy2(ROOT/'src/agentenv/fork_timing.rs',TREE/base/'fork_timing.rs')
    for name in ('broker.rs','broker_io.rs','broker_capture.rs','broker_tests.rs','static_upper.rs'):
        shutil.copy2(ROOT/'src/agentenv'/name,TREE/base/name)
    (ROOT/'build/integrated/patches/agentenv.patch').write_text(''.join(patches))


if __name__=='__main__':main()
