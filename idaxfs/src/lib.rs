//! Incremental block-addressed storage. Linux filesystem integration is separate.
pub mod background;
pub mod branch;
pub mod catalog;
pub mod checkpoint;
pub mod durable;
pub mod export;
mod index_store;
pub mod instance;
#[cfg(feature = "overlaybd")]
pub mod overlay_upper;
pub mod prepared;
pub mod publication;
pub mod repository;
#[cfg(feature = "overlaybd")]
pub mod runtime_layers;
pub mod shared_pages;
pub mod sources;
pub mod view;
pub mod writable;

pub const PAGE_SIZE: u64 = 4096;
