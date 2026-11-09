//! Persistent radix index over logical pages. No parent-view chain in lookup.
use crate::{catalog::LayerId, durable::range, PAGE_SIZE};
use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    path::PathBuf,
    sync::{Arc, Mutex, OnceLock, Weak},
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

#[derive(Default, Clone, Serialize, Deserialize)]
pub(crate) struct NodeData {
    pub(crate) left: Option<Arc<Node>>,
    pub(crate) right: Option<Arc<Node>>,
    pub(crate) spans: Vec<Extent>,
}
pub(crate) struct Node {
    data: OnceLock<std::result::Result<NodeData, String>>,
    pub(crate) source: Option<crate::index_store::LazyNode>,
    pub(crate) saved: Mutex<BTreeMap<u64, crate::index_store::SavedNode>>,
}
impl Node {
    pub(crate) fn owned(data: NodeData) -> Self {
        Self {
            data: OnceLock::from(Ok(data)),
            source: None,
            saved: Default::default(),
        }
    }
    pub(crate) fn lazy(source: crate::index_store::LazyNode) -> Self {
        Self {
            data: OnceLock::new(),
            source: Some(source),
            saved: Default::default(),
        }
    }
    pub(crate) fn data(&self) -> Result<&NodeData> {
        self.data
            .get_or_init(|| {
                self.source
                    .as_ref()
                    .unwrap()
                    .read()
                    .map_err(|e| format!("{e:#}"))
            })
            .as_ref()
            .map_err(|error| anyhow::anyhow!("{error}"))
    }
    pub(crate) fn is_loaded(&self) -> bool {
        self.data.get().is_some()
    }
}
impl Serialize for Node {
    fn serialize<S: serde::Serializer>(
        &self,
        serializer: S,
    ) -> std::result::Result<S::Ok, S::Error> {
        self.data()
            .map_err(serde::ser::Error::custom)?
            .serialize(serializer)
    }
}
impl<'de> Deserialize<'de> for Node {
    fn deserialize<D: serde::Deserializer<'de>>(
        deserializer: D,
    ) -> std::result::Result<Self, D::Error> {
        Ok(Self::owned(NodeData::deserialize(deserializer)?))
    }
}
#[derive(Clone, Serialize, Deserialize)]
pub struct ViewIndex {
    pub(crate) length: u64,
    pub(crate) root: Option<Arc<Node>>,
    #[serde(default)]
    pub(crate) chunk_bits: u32,
    #[serde(skip)]
    pub(crate) layer_bytes: BTreeMap<LayerId, u64>,
    #[serde(skip)]
    pub(crate) native: bool,
    #[serde(skip)]
    pub(crate) stores: BTreeMap<u64, crate::index_store::StoreRecord>,
    #[serde(skip)]
    pub(crate) leases: Arc<Mutex<BTreeMap<PathBuf, Weak<crate::repository::NodeLease>>>>,
}
impl ViewIndex {
    pub fn empty(length: u64) -> Self {
        Self {
            length,
            root: None,
            chunk_bits: 0,
            native: true,
            layer_bytes: Default::default(),
            stores: Default::default(),
            leases: Default::default(),
        }
    }
    /// Range leaves keep at most 64 pages of spans in each radix leaf.
    pub fn chunked(length: u64) -> Self {
        Self {
            length,
            root: None,
            chunk_bits: 6,
            native: true,
            layer_bytes: Default::default(),
            stores: Default::default(),
            leases: Default::default(),
        }
    }
    pub fn is_prepared(&self) -> bool {
        self.native && self.is_chunked()
    }
    pub fn is_chunked(&self) -> bool {
        self.chunk_bits == 6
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
                let n = n.data()?;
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
        next.leases = Default::default();
        let block = PAGE_SIZE << self.chunk_bits;
        let mut cursor = offset;
        while cursor < offset + length {
            let page = cursor / block;
            let start = cursor % block;
            let count = (offset + length - cursor).min(block - start);
            let (old, _) = leaf(&next.root, page, BITS - self.chunk_bits)?;
            let old = old.map(Node::data).transpose()?;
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
            update_layers(
                &mut next.layer_bytes,
                old.map_or(&[], |n| n.spans.as_slice()),
                &merged,
            )?;
            next.root = replace(&next.root, page, BITS - self.chunk_bits, merged)?;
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
        if changes.is_empty() {
            return Ok(self.clone());
        }
        let mut layer_bytes = self.layer_bytes.clone();
        Ok(Self {
            length: self.length,
            root: replace_pages(
                &self.root,
                BITS - self.chunk_bits,
                self.chunk_bits,
                changes,
                &mut layer_bytes,
            )?,
            chunk_bits: self.chunk_bits,
            native: self.native,
            layer_bytes,
            stores: self.stores.clone(),
            leases: Default::default(),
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
            let (node, count) = leaf(&self.root, cursor / block, BITS - self.chunk_bits)?;
            let node = node.map(Node::data).transpose()?;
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
    pub fn node_count(&self) -> Result<usize> {
        count_nodes(&self.root)
    }
    pub fn loaded_node_count(&self) -> usize {
        fn count(node: &Option<Arc<Node>>) -> usize {
            let Some(node) = node else { return 0 };
            if !node.is_loaded() {
                return 0;
            }
            match node.data() {
                Ok(data) => 1 + count(&data.left) + count(&data.right),
                Err(_) => 1,
            }
        }
        count(&self.root)
    }
    pub fn layer_ids(&self) -> std::collections::BTreeSet<LayerId> {
        self.layer_bytes.keys().copied().collect()
    }
    pub(crate) fn rebuild_layer_summary(&mut self) -> Result<()> {
        fn visit(
            node: &Option<Arc<Node>>,
            depth: u32,
            limit: u64,
            counts: &mut BTreeMap<LayerId, u64>,
        ) -> Result<()> {
            if let Some(node) = node {
                let data = node.data()?;
                ensure!(
                    if depth == 0 {
                        data.left.is_none() && data.right.is_none()
                    } else {
                        data.spans.is_empty()
                    },
                    "invalid legacy radix shape"
                );
                let mut end = 0;
                for span in &data.spans {
                    ensure!(
                        span.length > 0
                            && span.offset >= end
                            && span
                                .offset
                                .checked_add(span.length)
                                .is_some_and(|end| end <= limit),
                        "invalid legacy leaf spans"
                    );
                    end = span.offset + span.length;
                    if let Address::Layer { offset, .. } = span.address {
                        ensure!(
                            offset.checked_add(span.length).is_some(),
                            "legacy source range overflow"
                        );
                    }
                }
                update_layers(counts, &[], &data.spans)?;
                if depth != 0 {
                    visit(&data.left, depth - 1, limit, counts)?;
                    visit(&data.right, depth - 1, limit, counts)?;
                }
            }
            Ok(())
        }
        self.layer_bytes.clear();
        visit(
            &self.root,
            BITS - self.chunk_bits,
            PAGE_SIZE << self.chunk_bits,
            &mut self.layer_bytes,
        )
    }
    pub fn shares_page_index(&self, other: &Self, page: u64) -> Result<bool> {
        Ok(
            match (
                leaf(&self.root, page >> self.chunk_bits, BITS - self.chunk_bits)?.0,
                leaf(
                    &other.root,
                    page >> other.chunk_bits,
                    BITS - other.chunk_bits,
                )?
                .0,
            ) {
                (Some(a), Some(b)) => std::ptr::eq(a, b),
                (None, None) => true,
                _ => false,
            },
        )
    }
}
fn leaf(root: &Option<Arc<Node>>, page: u64, bits: u32) -> Result<(Option<&Node>, usize)> {
    let mut current = root.as_deref();
    let mut visits = 0;
    for bit in (0..bits).rev() {
        match current {
            Some(n) => {
                visits += 1;
                let n = n.data()?;
                current = if (page >> bit) & 1 == 0 {
                    n.left.as_deref()
                } else {
                    n.right.as_deref()
                };
            }
            None => return Ok((None, visits)),
        }
    }
    if current.is_some() {
        visits += 1;
    }
    Ok((current, visits))
}
fn replace(
    root: &Option<Arc<Node>>,
    page: u64,
    bits: u32,
    spans: Vec<Extent>,
) -> Result<Option<Arc<Node>>> {
    if bits == 0 {
        return Ok(if spans.is_empty() {
            None
        } else {
            Some(Arc::new(Node::owned(NodeData {
                spans,
                ..NodeData::default()
            })))
        });
    }
    let mut next = root
        .as_ref()
        .map(|node| node.data().cloned())
        .transpose()?
        .unwrap_or_default();
    if (page >> (bits - 1)) & 1 == 0 {
        next.left = replace(&next.left, page, bits - 1, spans)?;
    } else {
        next.right = replace(&next.right, page, bits - 1, spans)?;
    }
    Ok(if next.left.is_none() && next.right.is_none() {
        None
    } else {
        Some(Arc::new(Node::owned(next)))
    })
}
fn replace_pages(
    root: &Option<Arc<Node>>,
    bits: u32,
    chunk_bits: u32,
    changes: &[(u64, Address)],
    counts: &mut BTreeMap<LayerId, u64>,
) -> Result<Option<Arc<Node>>> {
    if changes.is_empty() {
        return Ok(root.clone());
    }
    if bits == 0 {
        let block = PAGE_SIZE << chunk_bits;
        let old = root
            .as_ref()
            .map(|node| node.data().map(|data| data.spans.clone()))
            .transpose()?
            .unwrap_or_default();
        let mut spans = old.clone();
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
        update_layers(counts, &old, &spans)?;
        return Ok((!spans.is_empty()).then(|| {
            Arc::new(Node::owned(NodeData {
                spans,
                ..NodeData::default()
            }))
        }));
    }
    let split = changes
        .partition_point(|(logical, _)| (logical / PAGE_SIZE >> (chunk_bits + bits - 1)) & 1 == 0);
    let mut next = root
        .as_ref()
        .map(|node| node.data().cloned())
        .transpose()?
        .unwrap_or_default();
    next.left = replace_pages(&next.left, bits - 1, chunk_bits, &changes[..split], counts)?;
    next.right = replace_pages(&next.right, bits - 1, chunk_bits, &changes[split..], counts)?;
    Ok((next.left.is_some() || next.right.is_some()).then(|| Arc::new(Node::owned(next))))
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
fn count_nodes(root: &Option<Arc<Node>>) -> Result<usize> {
    match root {
        None => Ok(0),
        Some(node) => {
            let data = node.data()?;
            Ok(1 + count_nodes(&data.left)? + count_nodes(&data.right)?)
        }
    }
}
fn update_layers(
    counts: &mut BTreeMap<LayerId, u64>,
    old: &[Extent],
    new: &[Extent],
) -> Result<()> {
    for span in old {
        if let Address::Layer { id, .. } = span.address {
            let count = counts
                .get_mut(&id)
                .ok_or_else(|| anyhow::anyhow!("missing layer summary"))?;
            *count = count
                .checked_sub(span.length)
                .ok_or_else(|| anyhow::anyhow!("invalid layer summary"))?;
            if *count == 0 {
                counts.remove(&id);
            }
        }
    }
    for span in new {
        if let Address::Layer { id, .. } = span.address {
            let count = counts.entry(id).or_default();
            *count = count
                .checked_add(span.length)
                .ok_or_else(|| anyhow::anyhow!("layer summary overflow"))?;
        }
    }
    Ok(())
}
