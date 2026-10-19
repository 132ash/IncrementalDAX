//! Incremental block-addressed storage. Linux filesystem integration is separate.
pub mod catalog;
pub mod view;
pub mod sources;
pub mod shared_pages;
pub mod writable;
pub mod instance;
pub mod checkpoint;
pub mod branch;
mod durable;

pub const PAGE_SIZE: u64 = 4096;
