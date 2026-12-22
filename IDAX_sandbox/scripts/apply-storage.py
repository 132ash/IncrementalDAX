#!/usr/bin/env python3
"""Apply sandbox extensions after the locked IDAX storage patch."""
from pathlib import Path
import difflib
import shutil
from native_runtime import install as install_native_runtime

ROOT=Path(__file__).resolve().parents[1]
TREE=ROOT/'vendor/agentenv/storage/overlaybd/src'
BASE=ROOT/'build/integrated/storage-integration-base'
LAST=ROOT/'build/integrated/storage-integration-last'
edits={}

def edit(name,old,new):
    if name not in edits:
        path=TREE/name;base=BASE/name;last=LAST/name
        current=path.read_text()
        if not base.exists():
            base.parent.mkdir(parents=True,exist_ok=True)
            original=current.replace('\n#[path = "materialize.rs"]\nmod materialize;\n','') if name=='image/image_file.rs' else current
            base.write_text(original)
            last.parent.mkdir(parents=True,exist_ok=True);last.write_text(current)
        if current!=base.read_text() and (not last.exists() or current!=last.read_text()):
            raise SystemExit('Unrecognized storage source edits: '+name)
        edits[name]=base.read_text()
    if edits[name].count(old)!=1:raise SystemExit('Non-unique storage anchor: '+name+': '+old[:100])
    edits[name]=edits[name].replace(old,new)

# Use a unique end-of-file anchor without assuming the preserved source's tail.
name='image/image_file.rs'
original=(TREE/name).read_text().replace('\n#[path = "materialize.rs"]\nmod materialize;\n','')
if (BASE/name).exists():original=(BASE/name).read_text()
edit(name,original,original+'\n#[path = "materialize.rs"]\nmod materialize;\n')
edit('lsmt/shared_index.rs','const PAGE: usize = 4096;','''#[path = "shared_compact.rs"]
mod compact;
pub use compact::{CompactOptions, CompactPolicy, CompactPlan, CompactStats, Compacted};

const PAGE: usize = 4096;''')
edit('lsmt/shared_index.rs','''pub struct Root {
    pub version: u32,''','''pub struct Root {
    pub version: u32,
    // Missing in old roots: conservatively preserve the base identity.
    #[serde(default = "protected_prefix_default")]
    pub protected_prefix: bool,''')
edit('lsmt/shared_index.rs','''impl Root {
''','''fn protected_prefix_default() -> bool { true }

impl Root {
''')
edit('lsmt/shared_index.rs','''        let empty = Self { root: Root { version: 1, generation: 0, image_bytes, level, entry: 0,''','''        let protected_prefix = sources.iter().any(Option::is_some);
        let empty = Self { root: Root { version: 1, protected_prefix, generation: 0, image_bytes, level, entry: 0,''')
edit('lsmt/shared_index.rs','''        let id = self.source_sectors.iter().position(|n| *n == 0)
            .unwrap_or(self.sources.len());''','''        // Slot zero is the immutable base identity, even after its last live
        // sector disappears. Empty disks have no base identity to preserve.
        let prefix = usize::from(self.protected_prefix);
        let id = self.source_sectors.iter().enumerate().skip(prefix).find(|(_,n)| **n == 0)
            .map(|(id,_)|id).unwrap_or(self.sources.len().max(prefix));''')
edit('lsmt/shared_index.rs','''        let id = root.nodes.iter().position(Option::is_none).unwrap_or(root.nodes.len());''','''        let prefix = usize::from(base.root.generation != 0 && base.root.protected_prefix);
        let id = root.nodes.iter().enumerate().skip(prefix).find(|(_,n)| n.is_none())
            .map(|(id,_)|id).unwrap_or(root.nodes.len().max(prefix));''')
edit('lsmt/file/readwrite.rs','''        if rw_tag == lower_layers.len() { lower_layers.push(rw_data_file.clone()); }
        else { lower_layers[rw_tag] = rw_data_file.clone(); }''','''        // A fully overwritten base may still reserve slot zero. Unreachable
        // holes use an existing handle, as in open_shared; no body is copied.
        if rw_tag >= lower_layers.len() {
            lower_layers.resize_with(rw_tag + 1, || rw_data_file.clone());
        } else { lower_layers[rw_tag] = rw_data_file.clone(); }''')
edit('image/native_snapshot.rs','''    pub block_index: Option<serde_json::Value>,''','''    pub block_index: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub compaction: Option<serde_json::Value>,''')
edit('image/native_snapshot.rs','''        let (next, snapshot) = next_config(&state.config, path, self.size_bytes(), generation)?;''','''        let (mut next, snapshot) = next_config(&state.config, path, self.size_bytes(), generation)?;''')
edit('image/native_snapshot.rs','''        let lower = if let Some(root_path) = &next.native_index {''','''        let mut lower = if let Some(root_path) = &next.native_index {''')
edit('image/native_snapshot.rs','''        let block_index = lower.shared_index().map(|i| serde_json::json!({''','''        let mut compacted = None;
        let mut compact_policy = serde_json::Value::Null;
        if let Some(index) = lower.shared_index() {
            let policy = crate::lsmt::shared_index::CompactPolicy::from_env()?;
            let options = crate::lsmt::shared_index::CompactOptions::from_env()?;
            let destination = path.parent().context("native directory")?
                .join(format!("index-{}-compact-{}.json", index.root.generation, Uuid::new_v4()));
            let (result, decision) = index.compact_capture(&destination,
                block_root.as_ref().map(|p| &p.root), &policy, &options, &mut boundary).await?;
            compact_policy = decision;
            if let Some(result) = result {
                lower = LSMTReadOnlyFile::open_shared(&destination, self.direct_io)?;
                next.native_index = Some(destination);
                files.extend(result.files.iter().cloned());
                compacted = Some(result);
            }
        }
        let block_index = lower.shared_index().map(|i| serde_json::json!({
            "compact_policy":compact_policy,''')
edit('image/native_snapshot.rs','''        let files_sync_ns = publish_generation(path, &next, &snapshot,''','''        // From this boundary onward image.json may already point at the new
        // files after an injected failure. Recovery, then GC, owns those files.
        if let Some(result) = &mut compacted { result.persist(); }
        let files_sync_ns = publish_generation(path, &next, &snapshot,''')
edit('image/native_snapshot.rs','''        let result = NativeSnapshot {''','''        if let Some(result) = &mut compacted { result.publish_relocation(); }
        let compaction = compacted.as_ref().map(|c| serde_json::to_value(&c.stats)).transpose()?;
        let result = NativeSnapshot {''')
edit('image/native_snapshot.rs','''            block_index,
        };''','''            block_index,
            compaction,
        };''')

from ram_pack import storage
storage(edit)

patches=[]
for name,changed in edits.items():
    if (TREE/name).read_text() != changed:
        (TREE/name).write_text(changed)
    last=LAST/name;last.parent.mkdir(parents=True,exist_ok=True);last.write_text(changed)
    patches.extend(difflib.unified_diff((BASE/name).read_text().splitlines(True),changed.splitlines(True),
        fromfile='a/storage/overlaybd/src/'+name,tofile='b/storage/overlaybd/src/'+name))
patches.append(install_native_runtime(ROOT))
(ROOT/'build/integrated/patches/storage.patch').write_text(''.join(patches))
shutil.copy2(ROOT/'src/storage/materialize.rs',TREE/'image/materialize.rs')
shutil.copy2(ROOT/'src/storage/shared_compact.rs',TREE/'lsmt/shared_compact.rs')
shutil.copy2(ROOT/'src/storage/relocation.rs',TREE/'lsmt/relocation.rs')
shutil.copy2(ROOT/'src/storage/ram_pack.rs',TREE/'lsmt/file/ram_pack.rs')
