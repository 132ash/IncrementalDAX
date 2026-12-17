use super::*;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};

#[test]
fn base_only_dax_follows_inodes_through_hardlinks_and_recycled_slots() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let initial = dir.path().join("base");
    let alias = dir.path().join("restored");
    fs::write(&initial, b"base")?;
    fs::hard_link(&initial, &alias)?;
    let root = json!({"generation":0,"sources":[{"path":initial}]});
    let scope = DaxScope::new(&root, None, false)?;
    let saved = json!({"metrics":{"guest_root":{"generation":2,"incremental_dax":false,
        "base_identity":scope.base}}});
    let mut restored = json!({"generation":2,"sources":[{"path":alias},null]});
    let child = DaxScope::new(&restored, Some(&saved), false)?;
    let binding = |path: &Path| -> Result<_> {
        let st = path.metadata()?;
        Ok(json!({"device":st.dev(),"inode":st.ino()}))
    };
    assert_eq!(child.body_kind(&binding(&alias)?)?, 0);
    assert!(DaxScope::new(&restored, Some(&saved), true).is_err());
    let full = DaxScope::new(&root, None, true)?;
    for name in ["incremental", "compacted"] {
        let path = dir.path().join(name);
        fs::write(&path, b"changed")?;
        let b = binding(&path)?;
        assert_eq!(child.body_kind(&b)?, 2);
        assert_eq!(full.body_kind(&b)?, 0);
        restored["sources"][0]["path"] = json!(path);
        assert!(DaxScope::new(&restored, Some(&saved), false).is_err());
    }
    Ok(())
}

#[test]
fn cloned_bundles_keep_canonical_paths_and_source_inode_through_directory_aliases() -> Result<()> {
    let temp = tempfile::tempdir()?;
    let alias = temp.path().join("alias");
    let real = temp.path().join("real"); fs::create_dir(&real)?;
    std::os::unix::fs::symlink(&real, &alias)?;
    let source = real.join("source"); fs::write(&source, b"sealed source")?;
    let st = source.metadata()?;
    let root = real.join("root.json");
    let mut metadata = real.join("idax.json");
    publish_json(&[
        (root.clone(), json!({"sources":[{"path":source}],"nodes":[]})),
        (metadata.clone(), json!({"root":root,"bindings":[{"path":source,
            "device":st.dev(),"inode":st.ino(),"file_size":st.len()}]})),
    ])?;
    for generation in 1..=2 {
        let saved = clone_bundle(&metadata, &alias.join(format!("child-{generation}")))?;
        let root = path(&saved,"root")?;
        assert_eq!(root, fs::canonicalize(&root)?);
        let root = read_json(&root)?;
        let body = path(&root["sources"][0],"path")?;
        assert_eq!(body, fs::canonicalize(&body)?);
        assert_eq!(saved["bindings"][0]["path"], json!(body));
        assert_eq!((body.metadata()?.dev(),body.metadata()?.ino()), (st.dev(),st.ino()));
        metadata = path(&saved,"image")?.with_file_name("idax.json");
    }
    Ok(())
}

#[test]
fn ready_pipe_is_bounded_and_inherited_only_via_child_stdio() -> Result<()> {
    let (reader, writer) = ready_pipe()?;
    assert_ne!(
        unsafe { libc::fcntl(writer.as_raw_fd(), libc::F_GETFD) } & libc::FD_CLOEXEC,
        0
    );
    let mut child = std::process::Command::new("/bin/sh")
        .arg("-c")
        .arg("printf '%s\\n' '{\"device\":\"/dev/ublkb1\",\"id\":1}' >&0")
        .stdin(Stdio::from(writer))
        .spawn()?;
    assert_eq!(read_ready(reader, Duration::from_secs(2))?["id"], 1);
    assert!(child.wait()?.success());
    let (reader, writer) = ready_pipe()?;
    drop(writer);
    assert!(read_ready(reader, Duration::from_millis(10))
        .unwrap_err()
        .to_string()
        .contains("before readiness"));
    let (reader, writer) = ready_pipe()?;
    assert!(read_ready(reader, Duration::from_millis(1))
        .unwrap_err()
        .to_string()
        .contains("timeout"));
    drop(writer);
    Ok(())
}

#[test]
fn diagnostic_parse_failure_is_json_terminal_and_socket_stops() -> Result<()> {
    let executor = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?;
    let dir = tempfile::tempdir()?;
    let mut state = broker(dir.path(), executor.handle().clone());
    state.tx = Some("frozen".into());
    let socket = dir.path().join("idax-broker.sock");
    let mut runtime = RustRuntime {
        device: PathBuf::new(),
        service: Service {
            broker: Arc::new(Mutex::new(state)),
            gc: Arc::new(super::super::native_gc::Registration::new(dir.path())?),
            refresh: |_| Ok(()),
        },
        listener: None,
        socket: socket.clone(),
        handle: executor.handle().clone(),
        stopping: false,
        stopped: false,
    };
    executor.block_on(async {
        use tokio::io::{AsyncBufReadExt, AsyncWriteExt};
        runtime.listen()?;
        let mut stream = tokio::net::UnixStream::connect(&socket).await?;
        stream.write_all(b"invalid JSON\n").await?;
        let mut line = String::new();
        tokio::io::BufReader::new(stream)
            .read_line(&mut line)
            .await?;
        let reply: Value = serde_json::from_str(&line)?;
        assert!(reply.get("error").is_some());
        assert_eq!(reply["terminal"], true);
        runtime.stop().await?;
        assert!(!socket.exists());
        Ok::<_, anyhow::Error>(())
    })?;
    Ok(())
}

fn file_fds(path: &Path) -> usize {
    fs::read_dir("/proc/self/fd")
        .unwrap()
        .filter_map(|r| fs::read_link(r.ok()?.path()).ok())
        .filter(|p| p == path)
        .count()
}

#[test]
fn scm_rights_roundtrip_and_error_paths_close_every_fd() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let source = dir.path().join("source");
    fs::write(&source, b"immutable source")?;
    let file = File::open(&source)?;
    let baseline = file_fds(&source);
    let (mut sender, receiver) = UnixStream::pair()?;
    send_fds(&mut sender, &json!({"ok":true}), &[file.as_raw_fd()])?;
    let (value, files) = recv_native(&receiver, 253)?;
    assert_eq!(value, json!({"ok":true}));
    assert_eq!(files.len(), 1);
    assert_ne!(
        unsafe { libc::fcntl(files[0].as_raw_fd(), libc::F_GETFD) } & libc::FD_CLOEXEC,
        0
    );
    assert_eq!(file_fds(&source), baseline + 1);
    drop(files);
    assert_eq!(file_fds(&source), baseline);
    send_fds(
        &mut sender,
        &json!({"error":"injected"}),
        &[file.as_raw_fd()],
    )?;
    assert!(recv_native(&receiver, 253).is_err());
    assert_eq!(file_fds(&source), baseline);
    send_fds(&mut sender, &json!({"ok":true}), &[file.as_raw_fd(); 8])?;
    assert!(recv_native(&receiver, 1)
        .unwrap_err()
        .to_string()
        .contains("truncated"));
    assert_eq!(file_fds(&source), baseline);
    // VMM direction: caller retains only its own descriptor after sendmsg.
    let socket = dir.path().join("vmm.sock");
    let listener = UnixListener::bind(&socket)?;
    let task = std::thread::spawn(move || -> Result<()> {
        let (mut stream, _) = listener.accept()?;
        let (request, files) = recv_native(&stream, 253)?;
        assert_eq!(request["op"], "bind");
        assert_eq!(files.len(), 1);
        stream.write_all(b"{\"bound\":true}\n")?;
        Ok(())
    });
    assert_eq!(
        vmm_command(&socket, json!({"op":"bind"}), Some(file.as_raw_fd()))?["bound"],
        true
    );
    task.join().unwrap()?;
    assert_eq!(file_fds(&source), baseline);
    Ok(())
}

#[test]
fn bundle_publication_modes_and_failed_pending_cleanup() -> Result<()> {
    for batch in [false, true] {
        let dir = tempfile::tempdir()?;
        let entries = ["root.json", "image.json", "idax.json"]
            .map(|name| (dir.path().join(name), json!({"name":name})));
        publish_json_mode(&entries, batch)?;
        for (path, value) in &entries {
            assert_eq!(&read_json(path)?, value);
            assert!(!path.with_extension("pending").exists());
        }
        // Failure during rename: commit marker is never published; temporaries
        // from both fsync modes are removed, even after an earlier rename.
        fs::remove_file(&entries[1].0)?;
        fs::create_dir(&entries[1].0)?;
        fs::remove_file(&entries[2].0)?;
        assert!(publish_json_mode(&entries, batch).is_err());
        assert!(!entries[2].0.exists());
        for (path, _) in &entries {
            assert!(!path.with_extension("pending").exists());
        }
    }
    Ok(())
}

#[test]
fn preparation_failure_is_joined_and_propagated() -> Result<()> {
    let done = Arc::new(AtomicBool::new(false));
    let worker_done = done.clone();
    let mut preparation = Preparation(Some(std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(10));
        worker_done.store(true, Ordering::Release);
        bail!("injected preparation failure")
    })));
    assert!(preparation.finish(&mut json!({})).is_err());
    assert!(done.load(Ordering::Acquire));
    assert!(preparation.0.is_none());
    Ok(())
}

fn broker(work: &Path, handle: Handle) -> Broker {
    Broker {
        config: StartConfig {
            work: work.into(),
            image: work.join("image.json"),
            global: work.join("global.json"),
            native: work.join("native-binary"),
            cache: work.join("cache"),
            size: 4096,
            restore: None,
        },
        handle,
        native_dir: work.join("native"),
        child: None,
        ublk: Value::Null,
        device_identity: None,
        guest: None,
        tx: None,
        bindings: Vec::new(),
        binding_generations: BTreeMap::new(),
        dax_scope: None,
        last_root: work.join("root.json"),
        saved: None,
        captured: None,
        terminal: false,
    }
}

fn request(stream: &UnixStream) -> Value {
    let mut line = String::new();
    BufReader::new(stream).read_line(&mut line).unwrap();
    serde_json::from_str(&line).unwrap()
}
fn reply(stream: &mut UnixStream, value: Value) {
    writeln!(stream, "{value}").unwrap();
}

#[test]
fn post_freeze_failure_invalidates_and_blocks_future_requests() -> Result<()> {
    let runtime = tokio::runtime::Runtime::new()?;
    let dir = tempfile::tempdir()?;
    let listener = UnixListener::bind(dir.path().join("idax.vsock"))?;
    fs::write(dir.path().join("idax-fault"), "seal")?;
    let server = std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut handshake = String::new();
        BufReader::new(&stream).read_line(&mut handshake).unwrap();
        assert_eq!(handshake, "CONNECT 10555\n");
        stream.write_all(b"OK 1\n").unwrap();
        assert_eq!(request(&stream)["op"], "status");
        reply(&mut stream, json!({"frozen":false}));
        let freeze = request(&stream);
        assert_eq!(freeze["op"], "freeze");
        reply(&mut stream, json!({"frozen":true}));
        let invalid = request(&stream);
        assert_eq!(invalid["op"], "invalidate");
        assert_eq!(invalid["tx"], freeze["tx"]);
        reply(&mut stream, json!({"invalidated":true}));
    });
    let mut b = broker(dir.path(), runtime.handle().clone());
    assert!(b
        .dispatch(json!({"op":"capture","destination":dir.path().join("capture")}))
        .is_err());
    assert!(b.terminal);
    assert!(b.captured.is_none());
    assert!(b
        .dispatch(json!({"op":"metrics"}))
        .unwrap_err()
        .to_string()
        .contains("terminal"));
    server.join().unwrap();
    Ok(())
}

#[test]
fn retire_keeps_pins_reuses_aperture_holes_and_advances_generation() -> Result<()> {
    let runtime = tokio::runtime::Runtime::new()?;
    let dir = tempfile::tempdir()?;
    let mut b = broker(dir.path(), runtime.handle().clone());
    for i in 0..3 {
        let path = dir.path().join(format!("source-{i}"));
        fs::write(&path, vec![i as u8; 4096])?;
        let st = path.metadata()?;
        b.bindings.push(json!({"index":i,"generation":3,"offset":i*4096,"length":4096,"file_size":4096,"file_offset":0,"device":st.dev(),"inode":st.ino(),"path":path,"refs":0}));
        b.binding_generations.insert(i, 3);
    }
    fs::write(
        &b.last_root,
        serde_json::to_vec(&json!({"sources":[b.bindings[2]],"nodes":[]}))?,
    )?;
    let mut states = b.bindings.clone();
    states[1]["refs"] = json!(1);
    let socket = UnixListener::bind(dir.path().join("idax.sock"))?;
    let server = std::thread::spawn(move || -> Result<()> {
        let (mut stream, _) = socket.accept()?;
        assert_eq!(request(&stream)["op"], "query");
        reply(&mut stream, json!({"bindings":states}));
        let (mut stream, _) = socket.accept()?;
        let r = request(&stream);
        assert_eq!(r["op"], "release");
        assert_eq!(r["index"], 0);
        reply(&mut stream, json!({"released":true}));
        let (mut stream, _) = socket.accept()?;
        let (mut r, fds) = recv_native(&stream, 253)?;
        assert_eq!(r["op"], "bind");
        assert_eq!(r["index"], 0);
        assert_eq!(r["generation"], 4);
        assert_eq!(r["offset"], 0);
        let file = File::from(fds.into_iter().next().unwrap());
        let st = file.metadata()?;
        r["device"] = json!(st.dev());
        r["inode"] = json!(st.ino());
        r["file_size"] = json!(st.len());
        r["refs"] = json!(0);
        reply(&mut stream, r);
        Ok(())
    });
    let retired = b.retire_bindings()?;
    assert_eq!(retired["retired_bindings_released"], 1);
    assert_eq!(retired["pinned_retired_bindings"][0]["index"], 1);
    assert_eq!(b.bindings.len(), 2);
    let path = dir.path().join("replacement");
    fs::write(&path, vec![9u8; 4096])?;
    let file = File::open(&path)?;
    let bound = b.bind(file.as_raw_fd(), path)?;
    assert_eq!(bound["generation"], 4);
    assert_eq!(b.binding_generations[&0], 4);
    server.join().unwrap()?;
    Ok(())
}

#[test]
fn handoff_worker_failure_joins_before_enabling_eager() -> Result<()> {
    let runtime = tokio::runtime::Runtime::new()?;
    let dir = tempfile::tempdir()?;
    let listener = UnixListener::bind(dir.path().join("idax.sock"))?;
    let prepared = Arc::new(AtomicBool::new(false));
    let done = prepared.clone();
    let device = std::thread::spawn(move || -> Result<()> {
        let (mut stream, _) = listener.accept()?;
        assert_eq!(request(&stream), json!({"op":"eager","enabled":false}));
        reply(&mut stream, json!({}));
        let (mut stream, _) = listener.accept()?;
        assert_eq!(request(&stream)["op"], "prepare-source-batch");
        std::thread::sleep(Duration::from_millis(20));
        done.store(true, Ordering::Release);
        reply(&mut stream, json!({"error":"injected source failure"}));
        let (mut stream, _) = listener.accept()?;
        assert!(done.load(Ordering::Acquire));
        assert_eq!(request(&stream), json!({"op":"eager","enabled":true}));
        reply(&mut stream, json!({}));
        Ok(())
    });
    let listener = UnixListener::bind(dir.path().join("idax.vsock"))?;
    let guest = std::thread::spawn(move || -> Result<()> {
        let (mut stream, _) = listener.accept()?;
        let mut line = String::new();
        BufReader::new(&stream).read_line(&mut line)?;
        stream.write_all(b"OK 1\n")?;
        assert_eq!(request(&stream)["op"], "ranges");
        reply(
            &mut stream,
            json!({"ino":u64::MAX,"page":0,"epoch":1,"rows":[{"ino":1,"generation":1,"size":4096,"extent":{"binding":0,"generation":1,"offset":0,"length":4096}}]}),
        );
        assert_eq!(request(&stream)["op"], "handoff");
        reply(&mut stream, json!({"installed":1}));
        Ok(())
    });
    let mut b = broker(dir.path(), runtime.handle().clone());
    b.dax_scope = Some(DaxScope { base: (1, 2), incremental: true });
    b.bindings.push(json!({"device":1,"inode":2,"index":0,"generation":1}));
    b.guest = Some(GuestClient::connect(
        &dir.path().join("idax.vsock"),
        Duration::from_secs(1),
    )?);
    assert!(b
        .handoff(&mut json!({}), true, capture::Handoff { batch: true, ..Default::default() })
        .unwrap_err()
        .to_string()
        .contains("injected source failure"));
    assert!(prepared.load(Ordering::Acquire));
    guest.join().unwrap()?;
    device.join().unwrap()?;
    Ok(())
}

#[test]
fn compact_handoff_budgets_only_between_batches_and_rejects_stale_replies() -> Result<()> {
    let runtime = tokio::runtime::Runtime::new()?;
    for (budget_us, stale) in [(0, false), (1, false), (0, true)] {
        let dir = tempfile::tempdir()?;
        let listener = UnixListener::bind(dir.path().join("idax.sock"))?;
        let device = std::thread::spawn(move || -> Result<()> {
            let (mut stream, _) = listener.accept()?;
            assert_eq!(request(&stream), json!({"op":"eager","enabled":false}));
            reply(&mut stream, json!({}));
            if !stale {
                let (mut stream, _) = listener.accept()?;
                assert_eq!(request(&stream), json!({"op":"prepare-source-batch","hints":[
                    {"index":0,"generation":1,"offset":0,"length":4096},
                    {"index":7,"generation":9,"offset":4096,"length":16<<20},
                    {"index":7,"generation":9,"offset":4096+(16<<20),"length":4<<20}
                ]}));
                reply(&mut stream, json!({"ioctl_count":3}));
            }
            let (mut stream, _) = listener.accept()?;
            assert_eq!(request(&stream), json!({"op":"eager","enabled":true}));
            reply(&mut stream, json!({}));
            Ok(())
        });
        let listener = UnixListener::bind(dir.path().join("idax.vsock"))?;
        let guest = std::thread::spawn(move || -> Result<()> {
            let (mut stream, _) = listener.accept()?;
            let mut line = String::new();
            BufReader::new(&stream).read_line(&mut line)?;
            stream.write_all(b"OK 1\n")?;
            let query = request(&stream);
            assert_eq!(query["op"], "ranges-compact");
            assert_eq!(query["root_generation"], 5);
            assert_eq!(query["tx"], "test-tx");
            reply(&mut stream, json!({"ino":2,"page":3,"epoch":4,"root_generation":5,
                "start_ino":0,"start_page":u64::from(stale),"hints":[[0,1,0,4096],[7,9,4096,20<<20]]}));
            if !stale {
                let commit = request(&stream);
                assert_eq!(commit["op"], "handoff-compact");
                assert!(commit.get("rows").is_none());
                for key in ["tx", "root_generation", "ino", "page"] {
                    assert_eq!(commit[key], query[key]);
                }
                assert_eq!(commit["epoch"], 4);
                reply(&mut stream, json!({"installed":7,"by_origin":[1,6]}));
                if budget_us == 0 {
                    let next = request(&stream);
                    assert_eq!(next["ino"], 2);
                    assert_eq!(next["page"], 3);
                    reply(&mut stream, json!({"ino":u64::MAX,"page":0,"epoch":4,
                        "root_generation":5,"start_ino":2,"start_page":3,"hints":[]}));
                }
            }
            Ok(())
        });
        let mut b = broker(dir.path(), runtime.handle().clone());
        b.dax_scope = Some(DaxScope { base: (1, 2), incremental: true });
        b.bindings.push(json!({"device":1,"inode":2,"index":0,"generation":1}));
        b.tx = Some("test-tx".into());
        b.guest = Some(GuestClient::connect(
            &dir.path().join("idax.vsock"),
            Duration::from_secs(1),
        )?);
        let mut detail = json!({});
        let outcome = b.handoff(&mut detail, true, capture::Handoff {
            batch: true, compact: true, budget_us, root_generation: 5,
        });
        if stale {
            assert!(outcome.unwrap_err().to_string().contains("unexpected compact range batch"));
        } else {
            assert_eq!(outcome?, 7);
            assert_eq!(detail["candidate_pages"], 5121);
            assert_eq!(detail["range_rows"], 2);
            assert_eq!(detail["handoff_calls"], 1);
            assert_eq!(detail["handoff_budget_exhausted"], budget_us != 0);
            assert_eq!(detail["ranges_calls"], if budget_us == 0 { 2 } else { 1 });
            for key in ["ranges_tx_bytes", "ranges_rx_bytes", "handoff_tx_bytes", "handoff_rx_bytes"] {
                assert!(number(&detail, key)? > 0);
            }
            if detail.get("base_installed_pages").is_some() {
                assert_eq!(detail["base_installed_pages"], 1);
                assert_eq!(detail["incremental_installed_pages"], 6);
            }
        }
        guest.join().unwrap()?;
        device.join().unwrap()?;
    }
    Ok(())
}

#[test]
fn thaw_retries_only_status_after_transport_reset() -> Result<()> {
    // Exercise resets at each boundary. Only status permits a new connection.
    for failure in ["status", "restore-transaction", "thaw"] {
        let runtime = tokio::runtime::Runtime::new()?;
        let dir = tempfile::tempdir()?;
        fs::write(
            dir.path().join("root.json"),
            b"{\"generation\":7,\"sources\":[],\"nodes\":[]}",
        )?;
        let listener = UnixListener::bind(dir.path().join("idax.vsock"))?;
        let task = std::thread::spawn(move || -> Result<()> {
            let handshake = |stream: &mut UnixStream| -> Result<()> {
                let mut line = String::new();
                BufReader::new(&*stream).read_line(&mut line)?;
                assert_eq!(line, "CONNECT 10555\n");
                stream.write_all(b"OK 1\n")?;
                assert_eq!(request(stream)["op"], "status");
                reply(stream, json!({"frozen":true}));
                Ok(())
            };
            let (mut stream, _) = listener.accept()?;
            handshake(&mut stream)?;
            assert_eq!(request(&stream)["op"], "status");
            if failure == "status" {
                drop(stream);
                stream = listener.accept()?.0;
                handshake(&mut stream)?;
                assert_eq!(request(&stream)["op"], "status");
            }
            reply(&mut stream, json!({"frozen":true,"tx":"test-tx","root_generation":7,"valid":false}));
            let r = request(&stream);
            assert_eq!(r["op"], "restore-transaction");
            assert_eq!(r["root_generation"], 7);
            if failure == "restore-transaction" {
                return Ok(());
            }
            reply(&mut stream, json!({"ok":true,"frozen":true,"tx":"test-tx"}));
            assert_eq!(request(&stream)["op"], "thaw");
            if failure == "thaw" {
                return Ok(());
            }
            reply(&mut stream, json!({"ok":true,"frozen":false}));
            Ok(())
        });
        let mut b = broker(dir.path(), runtime.handle().clone());
        b.dax_scope = Some(DaxScope { base: (1, 2), incremental: false });
        b.tx = Some("test-tx".into());
        let result = b.dispatch(json!({"op":"thaw"}));
        assert_eq!(result.is_ok(), failure == "status");
        assert_eq!(b.terminal, failure != "status");
        task.join().unwrap()?;
    }
    Ok(())
}

#[test]
fn cancelled_async_call_invalidates_after_blocking_worker_finishes() -> Result<()> {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?;
    let dir = tempfile::tempdir()?;
    let listener = UnixListener::bind(dir.path().join("idax.vsock"))?;
    let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let guest = std::thread::spawn(move || -> Result<()> {
        let (mut stream, _) = listener.accept()?;
        let mut line = String::new();
        BufReader::new(&stream).read_line(&mut line)?;
        stream.write_all(b"OK 1\n")?;
        assert_eq!(request(&stream)["op"], "verify-reuse");
        entered_tx.send(()).unwrap();
        release_rx.recv()?;
        reply(&mut stream, json!({"verified":true}));
        assert_eq!(request(&stream)["op"], "invalidate");
        reply(&mut stream, json!({"invalidated":true}));
        Ok(())
    });
    let mut b = broker(dir.path(), runtime.handle().clone());
    b.tx = Some("cancelled-tx".into());
    b.guest = Some(GuestClient::connect(
        &dir.path().join("idax.vsock"),
        Duration::from_secs(1),
    )?);
    let state = Arc::new(Mutex::new(b));
    let service = Service {
        broker: state.clone(),
        gc: Arc::new(super::super::native_gc::Registration::new(dir.path())?),
        refresh: |_| Ok(()),
    };
    runtime.block_on(async {
        let caller = tokio::spawn(async move { service.call(json!({"op":"verify-reuse"})).await });
        entered_rx.await.unwrap();
        caller.abort();
        let _ = caller.await;
        release_tx.send(()).unwrap();
    });
    guest.join().unwrap()?;
    assert!(state.lock().unwrap().terminal);
    Ok(())
}

#[test]
fn fast_reconnect_shares_attempt_deadline_without_cliff() -> Result<()> {
    let runtime = tokio::runtime::Runtime::new()?;
    let dir = tempfile::tempdir()?;
    let listener = UnixListener::bind(dir.path().join("idax.vsock"))?;
    let server = std::thread::spawn(move || -> Result<()> {
        // Attempt 1: handshake takes 10 ms, then status stalls beyond budget.
        let (mut s1, _) = listener.accept()?;
        let mut line = String::new();
        BufReader::new(&s1).read_line(&mut line)?;
        std::thread::sleep(Duration::from_millis(10));
        s1.write_all(b"OK 1\n")?;
        let _ = request(&s1);
        // Hold s1 open so status hits SO_RCVTIMEO instead of EOF.
        let (mut s2, _) = listener.accept()?;
        line.clear();
        BufReader::new(&s2).read_line(&mut line)?;
        s2.write_all(b"OK 2\n")?;
        assert_eq!(request(&s2)["op"], "status");
        reply(&mut s2, json!({"frozen":false}));
        drop(s1);
        Ok(())
    });
    let mut b = broker(dir.path(), runtime.handle().clone());
    let started = Instant::now();
    b.connect(true)?;
    let elapsed = started.elapsed();
    // Attempt 1 budget is 15 ms (shared across handshake+status, floor 5 ms) + 2 ms sleep.
    // Should finish well under 60 ms (never 2x budget + steep backoff).
    assert!(
        elapsed < Duration::from_millis(60),
        "fast reconnect took too long: {elapsed:?}"
    );
    server.join().unwrap()?;
    Ok(())
}
