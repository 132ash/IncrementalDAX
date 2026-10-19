//! Incremental block-addressed storage. Linux filesystem integration is separate.
pub mod catalog;
pub mod view;
mod durable;

pub const PAGE_SIZE: u64 = 4096;
