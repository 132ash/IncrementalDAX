use anyhow::Result;
use incremental_dax::{
    catalog::{LayerCatalog, LayerId},
    publication::{branch_base, prepare_base},
    repository::ViewRepository,
    view::{Address, ViewIndex},
    PAGE_SIZE as PAGE,
};
use std::{
    collections::BTreeSet,
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::Path,
};

fn layer(catalog: &LayerCatalog, path: &Path, byte: u8, length: u64) -> Result<LayerId> {
    fs::write(path, vec![byte; length as usize])?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_owned_layer(path)?.record().id;
    fs::remove_file(path)?;
    Ok(id)
}

fn base(directory: &Path, length: u64) -> Result<LayerCatalog> {
    let catalog = LayerCatalog::new(directory.join("base"))?;
    let id = layer(&catalog, &directory.join("input"), b'Q', length)?;
    let view = ViewIndex::chunked(length).apply(0, length, Address::Layer { id, offset: 0 })?;
    ViewRepository::new(catalog.clone())?.save_view("base", &view)?;
    prepare_base(catalog.root(), "base")?;
    Ok(catalog)
}

fn read(catalog: &LayerCatalog, view: &ViewIndex, page: u64) -> Result<Vec<u8>> {
    let mut result = Vec::new();
    for span in view.lookup(page * PAGE, PAGE)? {
        match span.address {
            Address::Zero => result.extend(vec![0; span.length as usize]),
            Address::Layer { id, offset } => {
                result.extend(catalog.open_layer(id)?.read(offset, span.length as usize)?)
            }
        }
    }
    Ok(result)
}

fn path_nodes(chunks: &[u64]) -> usize {
    chunks
        .iter()
        .flat_map(|chunk| (0..=46).map(move |shift| (shift, chunk >> shift)))
        .collect::<BTreeSet<_>>()
        .len()
}

#[test]
fn lazy_branches_append_exactly_changed_paths_and_repeat_without_appending() -> Result<()> {
    let temporary = tempfile::tempdir()?;
    let source = base(temporary.path(), 256 * 64 * PAGE)?;
    let source_stores: Vec<_> = fs::read_dir(source.root().join("stores"))?
        .map(|entry| entry.unwrap().path())
        .collect();
    assert_eq!(source_stores.len(), 1);
    let source_before = fs::read(&source_stores[0])?;
    for count in [1, 16] {
        let directory = temporary.path().join(format!("branch-{count}"));
        let receipt = branch_base(source.root(), "base", &directory)?;
        assert_eq!(receipt["base_index_copy_bytes"], 0);
        assert_eq!(fs::metadata(directory.join("nodes.data"))?.len(), 0);
        for path in &source_stores {
            let linked = directory.join("stores").join(path.file_name().unwrap());
            assert_eq!(fs::metadata(path)?.ino(), fs::metadata(linked)?.ino());
        }
        let catalog = LayerCatalog::new(&directory)?;
        let repo = ViewRepository::new(catalog.clone())?;
        let handle = repo.load_view("base")?;
        assert_eq!(handle.view().loaded_node_count(), 1);
        let (_, pin) = repo.pin_counted(handle.view())?;
        assert_eq!(handle.view().loaded_node_count(), 1);
        assert_eq!(pin.visited_nodes, 1);
        let id = layer(&catalog, &directory.join("input"), 7, count * PAGE)?;
        let chunks: Vec<_> = (0..count).map(|number| number * 16).collect();
        let changes: Vec<_> = chunks
            .iter()
            .enumerate()
            .map(|(number, chunk)| {
                (
                    chunk * 64 * PAGE,
                    Address::Layer {
                        id,
                        offset: number as u64 * PAGE,
                    },
                )
            })
            .collect();
        let changed = handle.view().apply_pages(&changes)?;
        let (published, _, stats) = repo.save_view_profiled("changed", &changed)?;
        assert_eq!(stats.index.appended_nodes, path_nodes(&chunks));
        assert!(stats.index.reused_nodes > 0);
        let (_, _, repeated) = repo.save_view_profiled("repeated", published.view())?;
        assert_eq!(repeated.index.appended_nodes, 0);
        assert_eq!(repeated.index.appended_bytes, 0);
        drop(published);
        let reopened = repo.load_view("changed")?;
        for chunk in chunks {
            assert_eq!(
                read(&catalog, reopened.view(), chunk * 64)?,
                vec![7; PAGE as usize]
            );
            assert_eq!(
                read(&catalog, reopened.view(), chunk * 64 + 1)?,
                vec![b'Q'; PAGE as usize]
            );
        }
        println!(
            "chunks={count} appended_nodes={} appended_bytes={} reused_nodes={}",
            stats.index.appended_nodes, stats.index.appended_bytes, stats.index.reused_nodes
        );
    }
    assert_eq!(fs::read(&source_stores[0])?, source_before);
    Ok(())
}

#[test]
fn four_branches_keep_three_generations_after_source_and_one_branch_release() -> Result<()> {
    let temporary = tempfile::tempdir()?;
    let source = base(temporary.path(), 32 * 64 * PAGE)?;
    let mut ids = BTreeSet::new();
    for child in 0..4u8 {
        let directory = temporary.path().join(format!("branch-{child}"));
        branch_base(source.root(), "base", &directory)?;
        let catalog = LayerCatalog::new(&directory)?;
        let repo = ViewRepository::new(catalog.clone())?;
        for generation in 1..=3u8 {
            let previous = if generation == 1 {
                "base".into()
            } else {
                format!("g{}", generation - 1)
            };
            let root = repo.load_view(&previous)?;
            let id = layer(
                &catalog,
                &directory.join("input"),
                child * 16 + generation,
                PAGE,
            )?;
            assert!(ids.insert(id), "branch source IDs collided");
            let page = if generation == 3 { 128 } else { 0 };
            let next = root
                .view()
                .apply(page * PAGE, PAGE, Address::Layer { id, offset: 0 })?;
            repo.save_view(&format!("g{generation}"), &next)?;
        }
    }
    // A separate history catalog keeps branch 0's roots and node/layer inodes.
    let history = temporary.path().join("history");
    let branch0 = temporary.path().join("branch-0");
    for generation in 1..=3 {
        let destination = history.join(format!("g{generation}"));
        fs::create_dir_all(&history)?;
        branch_base(&branch0, &format!("g{generation}"), &destination)?;
    }
    fs::remove_dir_all(source.root())?;
    fs::remove_dir_all(branch0)?;
    for child in 0..4u8 {
        for generation in 1..=3u8 {
            let directory = if child == 0 {
                history.join(format!("g{generation}"))
            } else {
                temporary.path().join(format!("branch-{child}"))
            };
            let catalog = LayerCatalog::new(directory)?;
            let root =
                ViewRepository::new(catalog.clone())?.load_view(&format!("g{generation}"))?;
            assert_eq!(
                read(&catalog, root.view(), 0)?,
                vec![child * 16 + generation.min(2); PAGE as usize]
            );
            assert_eq!(
                read(&catalog, root.view(), 128)?,
                vec![
                    if generation == 3 {
                        child * 16 + 3
                    } else {
                        b'Q'
                    };
                    PAGE as usize
                ]
            );
            assert_eq!(read(&catalog, root.view(), 1)?, vec![b'Q'; PAGE as usize]);
        }
    }
    Ok(())
}

#[test]
fn fully_replaced_base_store_and_layer_are_collected_after_last_root_release() -> Result<()> {
    let temporary = tempfile::tempdir()?;
    let length = 4 * 64 * PAGE;
    let source = base(temporary.path(), length)?;
    let branch_path = temporary.path().join("branch");
    branch_base(source.root(), "base", &branch_path)?;
    let catalog = LayerCatalog::new(&branch_path)?;
    let repo = ViewRepository::new(catalog.clone())?;
    let source_ids;
    {
        let base = repo.load_view("base")?;
        source_ids = base.view().layer_ids();
        let id = layer(&catalog, &branch_path.join("input"), b'R', length)?;
        let next = base
            .view()
            .apply(0, length, Address::Layer { id, offset: 0 })?;
        repo.save_view("current", &next)?;
    }
    repo.delete_view("base")?;
    let removed = repo.collect()?;
    assert!(source_ids.iter().all(|id| removed.contains(id)));
    assert_eq!(fs::read_dir(branch_path.join("stores"))?.count(), 0);
    let reopened = repo.load_view("current")?;
    assert_eq!(
        read(&catalog, reopened.view(), 0)?,
        vec![b'R'; PAGE as usize]
    );
    let original = ViewRepository::new(source.clone())?.load_view("base")?;
    assert_eq!(
        read(&source, original.view(), 0)?,
        vec![b'Q'; PAGE as usize]
    );
    Ok(())
}

#[test]
fn migrated_lazy_root_reuses_its_new_store_on_repeat_publication() -> Result<()> {
    let temporary = tempfile::tempdir()?;
    let source = base(temporary.path(), 8 * 64 * PAGE)?;
    let source_repo = ViewRepository::new(source.clone())?;
    let view = source_repo.load_view("base")?;
    let target = LayerCatalog::new(temporary.path().join("target"))?;
    for id in view.view().layer_ids() {
        let file = source.open_layer(id)?;
        assert_eq!(
            target.register_layer(&file.record().source_ref, &file.record().path)?,
            id
        );
    }
    let repo = ViewRepository::new(target.clone())?;
    let (_, _, first) = repo.save_view_profiled("first", view.view())?;
    assert!(first.index.appended_nodes > 0);
    let (_, _, second) = repo.save_view_profiled("second", view.view())?;
    assert_eq!(second.index.appended_nodes, 0);
    assert_eq!(second.index.appended_bytes, 0);
    drop(view);
    drop(source_repo);
    fs::remove_dir_all(source.root())?;
    let reopened = repo.load_view("second")?;
    assert_eq!(
        read(&target, reopened.view(), 0)?,
        vec![b'Q'; PAGE as usize]
    );
    Ok(())
}

#[test]
fn snapshot_branch_seals_its_store_while_source_continues_publishing() -> Result<()> {
    let temporary = tempfile::tempdir()?;
    let source = base(temporary.path(), 8 * 64 * PAGE)?;
    let source_repo = ViewRepository::new(source.clone())?;
    let original = source_repo.load_view("base")?;
    let first_id = layer(&source, &temporary.path().join("first"), b'R', PAGE)?;
    let first = original.view().apply(
        0,
        PAGE,
        Address::Layer {
            id: first_id,
            offset: 0,
        },
    )?;
    source_repo.save_view("first", &first)?;
    let published_store = fs::metadata(source.root().join("nodes.data"))?;
    assert!(published_store.len() > 0);

    let child_path = temporary.path().join("child");
    branch_base(source.root(), "first", &child_path)?;
    let shared: Vec<_> = fs::read_dir(child_path.join("stores"))?
        .map(|entry| -> Result<_> {
            let path = entry?.path();
            let metadata = fs::metadata(&path)?;
            assert_eq!(metadata.permissions().mode() & 0o222, 0);
            let bytes = fs::read(&path)?;
            Ok((path, metadata.dev(), metadata.ino(), bytes))
        })
        .collect::<Result<_>>()?;
    assert!(shared
        .iter()
        .any(|(_, device, inode, _)| (*device, *inode)
            == (published_store.dev(), published_store.ino())));
    assert_eq!(fs::metadata(source.root().join("nodes.data"))?.len(), 0);

    // Keep the in-memory tree from before rotation: its cached refs must still resolve.
    let second_id = layer(&source, &temporary.path().join("second"), b'S', PAGE)?;
    let second = first.apply(
        0,
        PAGE,
        Address::Layer {
            id: second_id,
            offset: 0,
        },
    )?;
    source_repo.save_view("second", &second)?;
    for (path, device, inode, bytes) in shared {
        let metadata = fs::metadata(&path)?;
        assert_eq!((metadata.dev(), metadata.ino()), (device, inode));
        assert_eq!(metadata.permissions().mode() & 0o222, 0);
        assert_eq!(fs::read(path)?, bytes);
    }
    let child = LayerCatalog::new(&child_path)?;
    let child_repo = ViewRepository::new(child.clone())?;
    let child_root = child_repo.load_view("first")?;
    let source_root = source_repo.load_view("second")?;
    assert_eq!(
        read(&child, child_root.view(), 0)?,
        vec![b'R'; PAGE as usize]
    );
    assert_eq!(
        read(&source, source_root.view(), 0)?,
        vec![b'S'; PAGE as usize]
    );
    assert_eq!(
        read(&child, child_root.view(), 1)?,
        vec![b'Q'; PAGE as usize]
    );
    Ok(())
}
