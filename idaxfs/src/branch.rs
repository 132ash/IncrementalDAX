//! Fork only an immutable view, never a live mutable upper.
use crate::{instance::Instance, shared_pages::SharedPageStore, view::ViewIndex};
use anyhow::Result;
use std::path::Path;

/// The view and page store must belong to the same catalog. Cloning a view
/// clones its Arc root; allocating an empty upper copies no layer data.
pub fn fork(
    view: &ViewIndex,
    store: SharedPageStore,
    directory: impl AsRef<Path>,
) -> Result<Instance> {
    Instance::create(directory, view.clone(), store)
}
