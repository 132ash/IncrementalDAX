//! Incremental block-addressed storage. Linux filesystem integration is separate.
pub mod catalog;
pub mod view;
pub mod sources;
mod durable;

pub const PAGE_SIZE: u64 = 4096;
