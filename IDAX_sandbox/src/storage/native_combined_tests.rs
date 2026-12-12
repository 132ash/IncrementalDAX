use super::*;

#[test]
fn combined_initializer_persists_direct_io_and_refuses_existing_upper() -> Result<()> {
    let dir = tempfile::tempdir()?;
    initialize_mode_engine(dir.path(), 4096, &[], UpperMode::HybridLogStructured, 2)?;
    let global: Value = serde_json::from_slice(&fs::read(dir.path().join("global.json"))?)?;
    assert_eq!(global["ioEngine"], 2);
    let before = fs::read(dir.path().join("upper.index"))?;
    assert!(
        initialize_mode_engine(dir.path(), 4096, &[], UpperMode::HybridLogStructured, 2).is_err()
    );
    assert_eq!(fs::read(dir.path().join("upper.index"))?, before);
    Ok(())
}

#[tokio::test(flavor = "current_thread")]
async fn both_writable_targets_flush_hybrid_index_before_reopen() -> Result<()> {
    use std::future::poll_fn;
    use storage_util::io_ring::AsyncIoRingBuilder;
    use uvm_ublk::{OverlaybdTarget, UserBuffer};

    async fn issue<T: UVMUblkTarget>(target: Arc<T>) -> Result<()> {
        let params = target.ublk_dev_params(&ublk_sys::ublksrv_ctrl_dev_info {
            max_io_buf_bytes: 4096,
            ..Default::default()
        });
        assert_ne!(params.basic.attrs & ublk_sys::UBLK_ATTR_VOLATILE_CACHE, 0);
        let ring = AsyncIoRingBuilder::new()
            .nr_sparse_buffer(4)
            .nr_sparse_file(4)
            .sqe_entries(8)
            .cqe_entries(16)
            .build()?;
        let data = UserBuffer::new(ring.clone(), 4096, 512).await?;
        data.subslice_mut(0, 4096).fill(0x62);
        let mut buf = IOBuffer::User(data);
        for (op_flags, expected) in [
            (ublk_sys::UBLK_IO_OP_WRITE, 4096),
            (ublk_sys::UBLK_IO_OP_FLUSH, 0),
        ] {
            let desc = ublk_sys::ublksrv_io_desc {
                op_flags,
                start_sector: 8,
                nr_sectors: if expected == 0 { 0 } else { 8 },
                ..Default::default()
            };
            // The real ublk queue submits pending SQEs before its runtime
            // parks and runs a completion task on the same thread.
            let mut request = target.handle_io_request(0, 0, desc, &mut buf, None, &ring);
            let result = tokio::select! {
                result = poll_fn(|cx| {
                    let status = request.as_mut().poll(cx);
                    ring.ring.borrow().submit().expect("submit test I/O");
                    status
                }) => result,
                done = ring.handle_completion() => panic!("ring exited early: {done:?}"),
                _ = tokio::time::sleep(std::time::Duration::from_secs(10)) => panic!("ublk request stalled"),
            };
            assert_eq!(result, expected);
        }
        Ok(())
    }

    for native in [false, true] {
        let dir = tempfile::tempdir()?;
        initialize_mode_engine(dir.path(), 16384, &[], UpperMode::HybridLogStructured, 2)?;
        let image = open(dir.path()).await?;
        if native {
            issue(Arc::new(Target {
                image: image.clone(),
                barrier: Arc::new(RwLock::new(())),
                stats: Arc::new(Counters::default()),
            }))
            .await?;
        } else {
            issue(Arc::new(OverlaybdTarget::from_opened_image(
                dir.path().join("image.json"),
                image.clone(),
                true,
            )?))
            .await?;
        }
        // Keep the original image open to exclude close-time flushes.
        let recovered = open(dir.path()).await?;
        assert_eq!(&recovered.read_at(4096, 4096).await?[..], &[0x62; 4096]);
    }
    Ok(())
}
