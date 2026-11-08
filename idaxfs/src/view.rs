//! Persistent radix index over logical pages. No parent-view chain in lookup.
use crate::{catalog::LayerId, durable::range, PAGE_SIZE};
use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    path::PathBuf,
    sync::{Arc, Mutex, Weak},
};

// u64 byte addresses contain 52 page-number bits.
const BITS: u32 = 52;
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum Address {
    Zero,
    Layer { id: LayerId, offset: u64 },
}
impl Address {
    pub fn advance(self, delta: u64) -> Self {
        match self {
            Self::Zero => self,
            Self::Layer { id, offset } => Self::Layer {
                id,
                offset: offset + delta,
            },
        }
    }
}
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Extent {
    pub offset: u64,
    pub length: u64,
    pub address: Address,
}

#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Node {
    pub(crate) left: Option<Arc<Node>>,
    pub(crate) right: Option<Arc<Node>>,
    // Only leaves contain spans; coordinates are page-relative.
    pub(crate) spans: Vec<Extent>,
    #[serde(skip)]
    pub(crate) saved: Arc<Mutex<BTreeMap<PathBuf, u64>>>,
    // Weak entries never extend layer lifetime. A ViewHandle owns the lease
    // tree; unchanged radix subtrees can share that exact ownership.
    #[serde(skip)]
    pub(crate) leases: Mutex<BTreeMap<PathBuf, Weak<crate::repository::NodeLease>>>,
}
impl Clone for Node {
    fn clone(&self) -> Self {
        Self {
            left: self.left.clone(),
            right: self.right.clone(),
            spans: self.spans.clone(),
            saved: self.saved.clone(),
            leases: Default::default(),
        }
    }
}
#[derive(Clone, Serialize, Deserialize)]
pub struct ViewIndex {
    pub(crate) length: u64,
    pub(crate) root: Option<Arc<Node>>,
    #[serde(default)]
    pub(crate) chunk_bits: u32,
}
impl ViewIndex {
    pub fn empty(length: u64) -> Self {
        Self {
            length,
            root: None,
            chunk_bits: 0,
        }
    }
    /// Range leaves keep at most 64 pages of spans in each radix leaf.
    pub fn chunked(length: u64) -> Self {
        Self {
            length,
            root: None,
            chunk_bits: 6,
        }
    }
    pub fn to_chunked(&self) -> Result<Self> {
        if self.chunk_bits == 6 {
            return Ok(self.clone());
        }
        fn visit(
            node: &Option<Arc<Node>>,
            bits: u32,
            base: u64,
            runs: &mut Vec<Extent>,
        ) -> Result<()> {
            if let Some(n) = node {
                if bits == 0 {
                    for span in &n.spans {
                        let offset = base * PAGE_SIZE + span.offset;
                        if let Some(last) = runs.last_mut().filter(|last| {
                            last.offset + last.length == offset
                                && last.address.advance(last.length) == span.address
                        }) {
                            last.length += span.length;
                        } else {
                            runs.push(Extent {
                                offset,
                                length: span.length,
                                address: span.address,
                            });
                        }
                    }
                } else {
                    visit(&n.left, bits - 1, base, runs)?;
                    visit(&n.right, bits - 1, base | (1 << (bits - 1)), runs)?;
                }
            }
            Ok(())
        }
        let mut out = Self::chunked(self.length);
        let mut runs = Vec::new();
        visit(&self.root, BITS, 0, &mut runs)?;
        if runs
            .iter()
            .all(|r| r.offset % PAGE_SIZE == 0 && r.length % PAGE_SIZE == 0)
        {
            let pages: Vec<_> = runs
                .iter()
                .flat_map(|r| {
                    (0..r.length)
                        .step_by(PAGE_SIZE as usize)
                        .map(move |delta| (r.offset + delta, r.address.advance(delta)))
                })
                .collect();
            return out.apply_pages(&pages);
        }
        for run in runs {
            out = out.apply(run.offset, run.length, run.address)?;
        }
        Ok(out)
    }
    pub fn len(&self) -> u64 {
        self.length
    }
    pub fn is_empty(&self) -> bool {
        self.length == 0
    }
    pub fn apply(&self, offset: u64, length: u64, address: Address) -> Result<Self> {
        range(self.length, offset, length)?;
        if let Address::Layer { offset, .. } = address {
            range(u64::MAX, offset, length)?;
        }
        let mut next = self.clone();
        let block = PAGE_SIZE << self.chunk_bits;
        let mut cursor = offset;
        while cursor < offset + length {
            let page = cursor / block;
            let start = cursor % block;
            let count = (offset + length - cursor).min(block - start);
            let (old, _) = leaf(&next.root, page, BITS - self.chunk_bits);
            let mut spans = Vec::new();
            for span in old.into_iter().flat_map(|n| n.spans.iter()) {
                if span.offset < start {
                    push(
                        &mut spans,
                        Extent {
                            offset: span.offset,
                            length: span.length.min(start - span.offset),
                            address: span.address,
                        },
                    );
                }
                if span.offset + span.length > start + count {
                    let begin = span.offset.max(start + count);
                    push(
                        &mut spans,
                        Extent {
                            offset: begin,
                            length: span.offset + span.length - begin,
                            address: span.address.advance(begin - span.offset),
                        },
                    );
                }
            }
            spans.push(Extent {
                offset: start,
                length: count,
                address: address.advance(cursor - offset),
            });
            spans.sort_by_key(|s| s.offset);
            let mut merged = Vec::new();
            for s in spans {
                if s.address != Address::Zero {
                    push(&mut merged, s);
                }
            }
            next.root = replace(&next.root, page, BITS - self.chunk_bits, merged);
            cursor += count;
        }
        Ok(next)
    }
    /// Replace sorted, distinct full pages in one tree walk. Shared ancestors
    /// are copied once for the batch; unrelated subtrees retain their IDs.
    pub fn apply_pages(&self, changes: &[(u64, Address)]) -> Result<Self> {
        let mut previous = None;
        for &(logical, address) in changes {
            ensure!(
                logical % PAGE_SIZE == 0 && previous.is_none_or(|p| p < logical),
                "page changes must be aligned, sorted and distinct"
            );
            range(self.length, logical, PAGE_SIZE)?;
            if let Address::Layer { offset, .. } = address {
                range(u64::MAX, offset, PAGE_SIZE)?;
            }
            previous = Some(logical);
        }
        Ok(Self {
            length: self.length,
            root: replace_pages(&self.root, BITS - self.chunk_bits, self.chunk_bits, changes),
            chunk_bits: self.chunk_bits,
        })
    }
    pub fn lookup(&self, offset: u64, length: u64) -> Result<Vec<Extent>> {
        Ok(self.lookup_counted(offset, length)?.0)
    }
    /// Node visits make history-independent lookup testable without wall-clock noise.
    pub fn lookup_counted(&self, offset: u64, length: u64) -> Result<(Vec<Extent>, usize)> {
        range(self.length, offset, length)?;
        let mut result = Vec::new();
        let mut visits = 0;
        let block = PAGE_SIZE << self.chunk_bits;
        let mut cursor = offset;
        while cursor < offset + length {
            let base = cursor / block * block;
            let end = (offset + length - base).min(block);
            let (node, count) = leaf(&self.root, cursor / block, BITS - self.chunk_bits);
            visits += count;
            let mut pos = cursor - base;
            for span in node.into_iter().flat_map(|n| n.spans.iter()) {
                let begin = pos.max(span.offset);
                let stop = end.min(span.offset + span.length);
                if begin >= stop {
                    continue;
                }
                if pos < begin {
                    push(
                        &mut result,
                        Extent {
                            offset: base + pos,
                            length: begin - pos,
                            address: Address::Zero,
                        },
                    );
                }
                push(
                    &mut result,
                    Extent {
                        offset: base + begin,
                        length: stop - begin,
                        address: span.address.advance(begin - span.offset),
                    },
                );
                pos = stop;
            }
            if pos < end {
                push(
                    &mut result,
                    Extent {
                        offset: base + pos,
                        length: end - pos,
                        address: Address::Zero,
                    },
                );
            }
            cursor = base + end;
        }
        Ok((result, visits))
    }
    pub fn node_count(&self) -> usize {
        count_nodes(&self.root)
    }
    pub fn layer_ids(&self) -> std::collections::BTreeSet<LayerId> {
        fn visit(node: &Option<Arc<Node>>, ids: &mut std::collections::BTreeSet<LayerId>) {
            if let Some(node) = node {
                for span in &node.spans {
                    if let Address::Layer { id, .. } = span.address {
                        ids.insert(id);
                    }
                }
                visit(&node.left, ids);
                visit(&node.right, ids);
            }
        }
        let mut ids = std::collections::BTreeSet::new();
        visit(&self.root, &mut ids);
        ids
    }
    pub fn shares_page_index(&self, other: &Self, page: u64) -> bool {
        match (
            leaf(&self.root, page >> self.chunk_bits, BITS - self.chunk_bits).0,
            leaf(
                &other.root,
                page >> other.chunk_bits,
                BITS - other.chunk_bits,
            )
            .0,
        ) {
            (Some(a), Some(b)) => std::ptr::eq(a, b),
            (None, None) => true,
            _ => false,
        }
    }
}
fn leaf(root: &Option<Arc<Node>>, page: u64, bits: u32) -> (Option<&Node>, usize) {
    let mut current = root.as_deref();
    let mut visits = 0;
    for bit in (0..bits).rev() {
        match current {
            Some(n) => {
                visits += 1;
                current = if (page >> bit) & 1 == 0 {
                    n.left.as_deref()
                } else {
                    n.right.as_deref()
                };
            }
            None => return (None, visits),
        }
    }
    if current.is_some() {
        visits += 1;
    }
    (current, visits)
}
fn replace(
    root: &Option<Arc<Node>>,
    page: u64,
    bits: u32,
    spans: Vec<Extent>,
) -> Option<Arc<Node>> {
    if bits == 0 {
        return if spans.is_empty() {
            None
        } else {
            Some(Arc::new(Node {
                spans,
                ..Node::default()
            }))
        };
    }
    let mut next = root.as_deref().cloned().unwrap_or_default();
    next.saved = Default::default();
    if (page >> (bits - 1)) & 1 == 0 {
        next.left = replace(&next.left, page, bits - 1, spans);
    } else {
        next.right = replace(&next.right, page, bits - 1, spans);
    }
    if next.left.is_none() && next.right.is_none() {
        None
    } else {
        Some(Arc::new(next))
    }
}
fn replace_pages(
    root: &Option<Arc<Node>>,
    bits: u32,
    chunk_bits: u32,
    changes: &[(u64, Address)],
) -> Option<Arc<Node>> {
    if changes.is_empty() {
        return root.clone();
    }
    if bits == 0 {
        let block = PAGE_SIZE << chunk_bits;
        let mut spans = root.as_ref().map_or_else(Vec::new, |n| n.spans.clone());
        for &(logical, address) in changes {
            let start = logical % block;
            let end = start + PAGE_SIZE;
            let mut next = Vec::new();
            for span in spans {
                let stop = span.offset + span.length;
                if span.offset < start {
                    push(
                        &mut next,
                        Extent {
                            length: span.length.min(start - span.offset),
                            ..span.clone()
                        },
                    );
                }
                if stop > end {
                    let first = span.offset.max(end);
                    push(
                        &mut next,
                        Extent {
                            offset: first,
                            length: stop - first,
                            address: span.address.advance(first - span.offset),
                        },
                    );
                }
            }
            if address != Address::Zero {
                next.push(Extent {
                    offset: start,
                    length: PAGE_SIZE,
                    address,
                });
            }
            next.sort_by_key(|s| s.offset);
            spans = Vec::new();
            for span in next {
                push(&mut spans, span);
            }
        }
        return (!spans.is_empty()).then(|| {
            Arc::new(Node {
                spans,
                ..Node::default()
            })
        });
    }
    let split = changes
        .partition_point(|(logical, _)| (logical / PAGE_SIZE >> (chunk_bits + bits - 1)) & 1 == 0);
    let mut next = root.as_deref().cloned().unwrap_or_default();
    next.saved = Default::default();
    next.left = replace_pages(&next.left, bits - 1, chunk_bits, &changes[..split]);
    next.right = replace_pages(&next.right, bits - 1, chunk_bits, &changes[split..]);
    (next.left.is_some() || next.right.is_some()).then(|| Arc::new(next))
}
fn push(out: &mut Vec<Extent>, span: Extent) {
    if span.length == 0 {
        return;
    }
    if let Some(last) = out.last_mut() {
        if last.offset + last.length == span.offset
            && last.address.advance(last.length) == span.address
        {
            last.length += span.length;
            return;
        }
    }
    out.push(span);
}
fn count_nodes(root: &Option<Arc<Node>>) -> usize {
    root.as_ref()
        .map_or(0, |n| 1 + count_nodes(&n.left) + count_nodes(&n.right))
}
