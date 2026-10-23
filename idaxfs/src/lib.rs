//! Incremental block-addressed storage. Linux filesystem integration is separate.
pub mod background;
pub mod branch;
pub mod catalog;
pub mod checkpoint;
mod durable;
pub mod export;
mod index_store;
pub mod instance;
pub mod repository;
pub mod shared_pages;
pub mod sources;
pub mod view;
pub mod writable;

pub const PAGE_SIZE: u64 = 4096;
