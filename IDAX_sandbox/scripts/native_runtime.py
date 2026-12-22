"""Generate the optional combined native launcher without editing idaxfs."""
import difflib


def install(root):
    original=(root.parent/'idaxfs/src/bin/support/native.rs').read_text()
    source=original
    def edit(old,new):
        nonlocal source
        if source.count(old)!=1:raise SystemExit('Non-unique native runtime anchor: '+old[:100])
        source=source.replace(old,new)
    edit('#[path = "native_sources.rs"]','#[path = "../../../../idaxfs/src/bin/support/native_sources.rs"]')
    edit('''                            Some("checkpoint") => runtime.block_on(async {''','''                            Some("flush") => runtime.block_on(async {
                                let _guard = target.barrier.write().await;
                                target.check_upper()?;
                                target.image.sync().await?;
                                Ok(json!({"private_upper_flushed":true,"incremental_seal":false}).into())
                            }),
                            Some("checkpoint") => runtime.block_on(async {''')
    signature='fn initialize_mode(directory: &Path, length: u64, lowers: &[String], mode: UpperMode) -> Result<()> {'
    edit(signature,signature+'''
    initialize_mode_engine(directory,length,lowers,mode,0)
}
fn initialize_mode_engine(directory: &Path, length: u64, lowers: &[String], mode: UpperMode, engine: u32) -> Result<()> {''')
    edit('&json!({"ioEngine":0, "registryFsVersion":"v2",','&json!({"ioEngine":engine, "registryFsVersion":"v2",')
    edit('pub fn main(args: &[String]) -> Result<()> {','''pub fn main(args: &[String]) -> Result<()> {
    main_inner(args,None)
}
pub fn serve_hybrid(start: crate::combined::HybridStart) -> Result<()> {
    let args=vec!["native-serve".to_owned(),start.directory.clone(),start.queues.to_string()];
    main_inner(&args,Some(start))
}
fn main_inner(args: &[String], mut combined: Option<crate::combined::HybridStart>) -> Result<()> {''')
    edit('''    if matches!(args[0].as_str(), "native-init" | "native-init-hybrid") {
        fs::create_dir_all(directory)?;
    }''','''    if combined.is_some() || matches!(args[0].as_str(), "native-init" | "native-init-hybrid") {
        fs::create_dir_all(directory)?;
    }''')
    edit('''    if matches!(args[0].as_str(), "native-init" | "native-init-hybrid") {
        ensure!(args.len() >= 3, "native-init needs image size");''','''    if let Some(start)=combined.as_mut() {
        let tick=Instant::now();
        initialize_mode_engine(directory,start.size,&["--block-root".to_owned(),start.root.clone()],UpperMode::HybridLogStructured,2)?;
        start.init_ns=tick.elapsed().as_nanos() as u64;
    }
    if matches!(args[0].as_str(), "native-init" | "native-init-hybrid") {
        ensure!(args.len() >= 3, "native-init needs image size");''')
    edit('''                for stream in listener.incoming() {''','''                if let Some(start)=combined.as_mut() {
                    if let Some(ready)=start.ready.take() {
                        crate::combined::notify_ready(ready,&json!({"device":device.device_path(),
                            "id":device.dev_id(),"queues":queues,"native_init_ns":start.init_ns}))?;
                    }
                }
                for stream in listener.incoming() {''')
    generated=root/'build/integrated/native-support/native.rs'
    source+='\n#[cfg(test)]\n#[path = "../../../src/storage/native_combined_tests.rs"]\nmod combined_tests;\n'
    generated.parent.mkdir(parents=True,exist_ok=True)
    if not generated.is_file() or generated.read_text() != source:
        generated.write_text(source)
    return ''.join(difflib.unified_diff(original.splitlines(True),source.splitlines(True),
        fromfile='a/native-support/native.rs',tofile='b/native-support/native.rs'))
