use incremental_dax::{
    catalog::LayerId,
    view::{Address, ViewIndex},
    PAGE_SIZE as P,
};
fn layer(id: u64, offset: u64) -> Address {
    Address::Layer {
        id: LayerId(id),
        offset,
    }
}
fn bytes(view: &ViewIndex, offset: u64, length: u64) -> Vec<u8> {
    view.lookup(offset, length)
        .unwrap()
        .into_iter()
        .flat_map(|s| {
            (0..s.length).map(move |i| match s.address {
                Address::Zero => 0,
                Address::Layer { id, offset } => ((id.0 * 31 + offset + i) % 251 + 1) as u8,
            })
        })
        .collect()
}
#[test]
fn three_page_example_and_structural_sharing() -> anyhow::Result<()> {
    let v0 = ViewIndex::empty(3 * P).apply(0, 3 * P, layer(1, 0))?;
    let v1 = v0.apply(P, P, layer(2, 0))?;
    let v2 = v1.apply(2 * P, P, layer(3, 0))?;
    assert_eq!(v0.lookup(P, P)?[0].address, layer(1, P));
    assert_eq!(v1.lookup(P, P)?[0].address, layer(2, 0));
    assert_eq!(v2.lookup(P, P)?[0].address, layer(2, 0));
    assert!(v0.shares_page_index(&v1, 0)?);
    assert!(v0.shares_page_index(&v1, 2)?);
    assert!(!v0.shares_page_index(&v1, 1)?);
    assert!(v1.shares_page_index(&v2, 1)?);
    assert_eq!(v2.lookup(0, 3 * P)?.len(), 3);
    Ok(())
}
#[test]
fn randomized_partial_overlap_zero_and_holes() -> anyhow::Result<()> {
    let mut view = ViewIndex::empty(3 * P + 17);
    let mut model = vec![0; view.len() as usize];
    let mut seed = 719u64;
    for turn in 0..2000 {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
        let start = seed % view.len();
        let length = ((seed >> 17) % 5000).min(view.len() - start);
        let address = if turn % 4 == 0 {
            Address::Zero
        } else {
            layer(turn + 1, seed % 9000)
        };
        view = view.apply(start, length, address)?;
        for i in 0..length {
            model[(start + i) as usize] = match address {
                Address::Zero => 0,
                Address::Layer { id, offset } => ((id.0 * 31 + offset + i) % 251 + 1) as u8,
            };
        }
        assert_eq!(bytes(&view, 0, view.len()), model, "turn {turn}");
        assert_eq!(
            bytes(&view, start, length),
            model[start as usize..(start + length) as usize]
        );
    }
    assert!(view.lookup(u64::MAX, 1).is_err());
    assert!(view.apply(0, 2, layer(1, u64::MAX)).is_err());
    Ok(())
}
#[test]
fn deep_history_has_bounded_queries_and_index() -> anyhow::Result<()> {
    let mut view = ViewIndex::empty(3 * P).apply(0, 3 * P, layer(1, 0))?;
    let count = view.node_count()?;
    let original = view.clone();
    for round in 0..10000 {
        view = view.apply(P, P, layer(round + 2, 0))?;
    }
    assert_eq!(view.node_count()?, count);
    assert_eq!(view.lookup_counted(P, 1)?.1, 53);
    assert!(view.shares_page_index(&original, 0)?);
    assert_eq!(bytes(&view, 0, P), bytes(&original, 0, P));
    println!("history=10000, current nodes={count}, one-page node visits=53");
    Ok(())
}

#[test]
fn batched_pages_match_individual_updates_and_retain_unmodified_nodes() -> anyhow::Result<()> {
    let base = ViewIndex::empty(1024 * P)
        .apply(0, 1024 * P, layer(1, 0))?
        .apply(5 * P + 17, 29, layer(3, 0))?;
    let changes = (0..1024)
        .filter(|page| page % 7 == 0 || *page == 5)
        .map(|page| {
            (
                page * P,
                if page % 3 == 0 {
                    Address::Zero
                } else {
                    layer(2, page * P)
                },
            )
        })
        .collect::<Vec<_>>();
    let batch = base.apply_pages(&changes)?;
    let mut individual = base.clone();
    for &(offset, address) in &changes {
        individual = individual.apply(offset, P, address)?;
    }
    assert_eq!(batch.lookup(0, 1024 * P)?, individual.lookup(0, 1024 * P)?);
    assert!(base.shares_page_index(&batch, 1)?);
    assert!(base.shares_page_index(&base.apply_pages(&[])?, 0)?);
    assert!(base
        .apply_pages(&[(P, Address::Zero), (P, Address::Zero)])
        .is_err());
    assert!(base
        .apply_pages(&[(P, Address::Zero), (0, Address::Zero)])
        .is_err());
    assert!(base.apply_pages(&[(1, Address::Zero)]).is_err());
    assert!(base.apply_pages(&[(1024 * P, Address::Zero)]).is_err());
    assert!(base.apply_pages(&[(0, layer(1, u64::MAX))]).is_err());
    Ok(())
}
