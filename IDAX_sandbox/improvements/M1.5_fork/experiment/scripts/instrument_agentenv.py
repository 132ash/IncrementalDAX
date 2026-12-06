"""Timing-only integration; never changes fork ordering or retry policy."""


def install(edit):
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
