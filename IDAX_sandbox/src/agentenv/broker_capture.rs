//! Freeze, seal, handoff and bundle publication; invoked under the GC hold.
use super::*;

// The measurement builds distinguish successful installs by source. This
// changes the ioctl grouping of mixed batches and is excluded by default.
const COUNT_ORIGINS: bool = false;

#[derive(Default)]
pub(super) struct Handoff {
    pub(super) batch: bool,
    pub(super) compact: bool,
    pub(super) budget_us: u64,
    pub(super) root_generation: u64,
}

fn threshold(name: &str) -> Result<u64> {
    match std::env::var(name) {
        Ok(value) => value
            .parse::<u64>()
            .with_context(|| format!("invalid {name}")),
        Err(std::env::VarError::NotPresent) => Ok(0),
        Err(err) => Err(err.into()),
    }
}

fn hints_for(hints: &mut Vec<Value>, detail: &mut Value, source: [u64; 4]) -> Result<()> {
    let [index, generation, offset, length] = source;
    // The frozen catalog emits complete pages in runs no longer than 64 MiB.
    ensure!(
        length > 0 && length <= 64 << 20 && length % 4096 == 0,
        "invalid source hint length"
    );
    offset.checked_add(length).context("source hint overflow")?;
    add(detail, "candidate_pages", length / 4096);
    for delta in (0..length).step_by(16 << 20) {
        hints.push(json!({"index":index,"generation":generation,
            "offset":offset+delta,"length":(length-delta).min(16<<20)}));
    }
    Ok(())
}

fn prepare(device: PathBuf, hints: Vec<Value>, batch: bool) -> Result<Value> {
    let mut measured = json!({"prepare_source_rpc_ns":0,"prepare_source_calls":0,"source_ioctl_ns":0,"hints_update_ns":0,"source_ioctl_count":0});
    for group in hints.chunks(if batch { 1024 } else { 1 }) {
        let request = if batch {
            json!({"op":"prepare-source-batch","hints":group})
        } else {
            let mut request = group[0].clone();
            request["op"] = json!("prepare-source");
            request
        };
        let tick = Instant::now();
        let reply = vmm_command(&device, request, None)?;
        add(&mut measured, "prepare_source_rpc_ns", ns(tick));
        add(&mut measured, "prepare_source_calls", 1);
        for (key, field) in [
            ("source_ioctl_ns", "ioctl_ns"),
            ("hints_update_ns", "hints_update_ns"),
            ("source_ioctl_count", "ioctl_count"),
        ] {
            add(&mut measured, key, reply[field].as_u64().unwrap_or(0));
        }
    }
    Ok(measured)
}

impl Broker {
    fn base_binding(&self) -> Result<Option<(u64, u64)>> {
        if !COUNT_ORIGINS {
            return Ok(None);
        }
        let scope = self.dax_scope.context("missing measurement scope")?;
        for b in &self.bindings {
            if (number(b, "device")?, number(b, "inode")?) == scope.base {
                return Ok(Some((number(b, "index")?, number(b, "generation")?)));
            }
        }
        bail!("missing base binding")
    }

    fn handoff_rpc(
        &mut self,
        detail: &mut Value,
        op: &str,
        mut args: Value,
        compact: bool,
    ) -> Result<Value> {
        args["tx"] = json!(self.tx);
        let method = if compact {
            format!("{op}-compact")
        } else {
            op.into()
        };
        self.guest
            .as_mut()
            .context("guest not connected")?
            .call_measured(&method, args, Some((detail, op)))
    }

    pub(super) fn handoff(
        &mut self,
        detail: &mut Value,
        handoff: bool,
        policy: Handoff,
    ) -> Result<u64> {
        let Handoff {
            batch,
            compact,
            budget_us,
            root_generation,
        } = policy;
        let base = self.base_binding()?;
        let counters = ["base_installed_pages", "incremental_installed_pages"];
        if base.is_some() {
            for counter in counters {
                detail[counter] = json!(0);
            }
        }
        detail["handoff_budget_us"] = json!(budget_us);
        detail["handoff_budget_exhausted"] = json!(false);
        detail["handoff_compact"] = json!(compact);
        detail["handoff_batch"] = json!(batch);
        let start = Instant::now();
        self.device(json!({"op":"eager","enabled":false}), None)?;
        let mut pending = Preparation::default();
        let result = (|| -> Result<u64> {
            let (mut installed, mut ino, mut page) = (0, 0, 0);
            while handoff && ino != u64::MAX {
                // Stop only between complete batches. The last batch and the
                // in-flight prepare may overrun this soft time budget. The root
                // is already committed, so untouched folios remain demand-safe.
                if budget_us != 0
                    && (ino, page) != (0, 0)
                    && start.elapsed() >= Duration::from_micros(budget_us)
                {
                    detail["handoff_budget_exhausted"] = json!(true);
                    break;
                }
                let tick = Instant::now();
                let mut request = json!({"ino":ino,"page":page,"limit":if batch {1024} else {256}});
                if compact {
                    request["root_generation"] = json!(root_generation);
                }
                let mut reply = self.handoff_rpc(detail, "ranges", request, compact)?;
                add(detail, "ranges_vsock_ns", ns(tick));
                add(detail, "ranges_calls", 1);
                add(
                    detail,
                    "visited_inodes",
                    reply["visited"].as_u64().unwrap_or(0),
                );
                add(
                    detail,
                    "ranges_ioctl_ns",
                    reply["ioctl_ns"].as_u64().unwrap_or(0),
                );
                let next = (number(&reply, "ino")?, number(&reply, "page")?);
                ensure!(next != (ino, page), "range cursor stalled");
                let epoch = number(&reply, "epoch")?;
                let mut hints = Vec::new();
                let mut commands = Vec::new();
                if compact {
                    // Logical extents never leave the guest. The second RPC
                    // consumes exactly this transaction, root, epoch and cursor.
                    ensure!(
                        number(&reply, "root_generation")? == root_generation
                            && number(&reply, "start_ino")? == ino
                            && number(&reply, "start_page")? == page,
                        "unexpected compact range batch"
                    );
                    let sources = rows(&reply, "hints")?;
                    ensure!(sources.len() <= 1024, "compact hint bound");
                    add(detail, "range_rows", sources.len() as u64);
                    if !sources.is_empty() {
                        commands.push((
                            0,
                            json!({"ino":ino,"page":page,"root_generation":root_generation,
                                                "epoch":epoch,"base":base}),
                        ));
                    }
                    for hint in reply["hints"].as_array_mut().unwrap() {
                        hints_for(&mut hints, detail, serde_json::from_value(hint.take())?)?;
                    }
                } else {
                    let mut batches = [Vec::<Value>::new(), Vec::new()];
                    let mut positions = BTreeMap::new();
                    add(detail, "range_rows", rows(&reply, "rows")?.len() as u64);
                    for row in rows(&reply, "rows")? {
                        let key = (
                            number(row, "ino")?,
                            number(row, "generation")?,
                            number(row, "size")?,
                        );
                        let extent = &row["extent"];
                        let binding = (number(extent, "binding")?, number(extent, "generation")?);
                        let class = usize::from(base.is_some_and(|b| b != binding));
                        let groups = &mut batches[class];
                        let pos = *positions.entry((class, key)).or_insert_with(|| {
                            groups.push(
                                json!({"ino":key.0,"generation":key.1,"size":key.2,"extents":[]}),
                            );
                            groups.len() - 1
                        });
                        groups[pos]["extents"]
                            .as_array_mut()
                            .unwrap()
                            .push(extent.clone());
                        hints_for(
                            &mut hints,
                            detail,
                            [
                                binding.0,
                                binding.1,
                                number(extent, "offset")?,
                                number(extent, "length")?,
                            ],
                        )?;
                    }
                    for (class, groups) in batches.into_iter().enumerate() {
                        if !groups.is_empty() {
                            commands.push((class, json!({"rows":groups,"epoch":epoch})));
                        }
                    }
                }
                pending.finish(detail)?;
                if !hints.is_empty() {
                    let device = self.config.work.join("idax.sock");
                    if batch {
                        pending.0 = Some(
                            std::thread::Builder::new()
                                .name("idax-prepare".into())
                                .spawn(move || prepare(device, hints, true))?,
                        );
                    } else {
                        accumulate(detail, prepare(device, hints, false)?)?;
                    }
                }
                for (class, command) in commands {
                    let tick = Instant::now();
                    let handed = self.handoff_rpc(detail, "handoff", command, compact)?;
                    let count = number(&handed, "installed")?;
                    if base.is_some() {
                        if compact {
                            let by_origin: [u64; 2] =
                                serde_json::from_value(handed["by_origin"].clone())?;
                            ensure!(
                                by_origin[0].checked_add(by_origin[1]) == Some(count),
                                "invalid compact install counts"
                            );
                            for (counter, pages) in counters.into_iter().zip(by_origin) {
                                add(detail, counter, pages);
                            }
                        } else {
                            add(detail, counters[class], count);
                        }
                    }
                    installed += count;
                    add(detail, "handoff_calls", 1);
                    add(detail, "guest_handoff_ns", ns(tick));
                    add(
                        detail,
                        "guest_handoff_ioctl_ns",
                        handed["ioctl_ns"].as_u64().unwrap_or(0),
                    );
                }
                (ino, page) = next;
            }
            Ok(installed)
        })();
        // Evaluate both even on failure; joining always precedes eager=true.
        let joined = pending.finish(detail);
        let eager = self.device(json!({"op":"eager","enabled":true}), None);
        let installed = result?;
        joined?;
        eager?;
        Ok(installed)
    }
    fn drain(&mut self, detail: &mut Value) -> Result<()> {
        merge(detail, self.retire_bindings()?)?;
        if rows(detail, "pinned_retired_bindings")?.is_empty()
            || !enabled("IDAX_BINDING_DRAIN", true)?
        {
            return Ok(());
        }
        let tick = Instant::now();
        let fields = [
            "drain_visited",
            "drain_evicted_pages",
            "drain_skipped_pinned",
            "drain_skipped_dirty",
            "drain_catalogs",
            "drain_ioctl_ns",
            "drain_skipped_mlocked_mappings",
        ];
        for key in fields {
            detail[key] = json!(0);
        }
        detail["drain_passes"] = json!(0);
        for _ in 0..3 {
            let mut cursor = 0;
            add(detail, "drain_passes", 1);
            while cursor != u64::MAX {
                let reply = self.guest("drain-retired", json!({"cursor":cursor}))?;
                for key in fields {
                    add(detail, key, reply[key].as_u64().unwrap_or(0));
                }
                let next = number(&reply, "cursor")?;
                ensure!(next != cursor, "drain cursor stalled");
                cursor = next;
            }
            let retired = self.retire_bindings()?;
            add(
                detail,
                "retired_bindings_released",
                number(&retired, "retired_bindings_released")?,
            );
            detail["pinned_retired_bindings"] = retired["pinned_retired_bindings"].clone();
            if rows(&retired, "pinned_retired_bindings")?.is_empty() {
                break;
            }
        }
        detail["drain_ns"] = json!(ns(tick));
        Ok(())
    }
    pub(super) fn capture(&mut self, destination: &Path) -> Result<Value> {
        let tick = Instant::now();
        // Parse before freeze. A zero floor restores unconditional handoff.
        let floor = threshold("IDAX_HANDOFF_MIN_BYTES")?;
        let mut policy = Handoff {
            batch: enabled("IDAX_HANDOFF_BATCH", true)?,
            compact: enabled("IDAX_HANDOFF_COMPACT", false)?,
            budget_us: threshold("IDAX_HANDOFF_BUDGET_US")?,
            ..Default::default()
        };
        self.connect(false)?;
        self.tx = Some(uuid::Uuid::now_v7().to_string());
        self.captured = None;
        let mut detail = json!({"pre_freeze_connect_ns":ns(tick)});
        fs::create_dir_all(destination)?;
        let observing = self.dax_scope.is_some()
            || std::env::var_os("IDAX_FORK_TIMELINE").is_some_and(|s| !s.is_empty());
        if observing {
            detail["native_before_freeze"] = self.native("metrics", json!({}))?.0;
        }
        let started = Instant::now();
        merge(
            &mut detail,
            self.guest(
                "freeze",
                json!({"pre_sync":enabled("IDAX_PRE_FREEZE_SYNC",false)?}),
            )?,
        )?;
        let frozen = Instant::now();
        if observing {
            detail["native_after_freeze"] = self.native("metrics", json!({}))?.0;
        }
        self.fault("seal")?;
        if self.dax_scope.is_some() {
            let image = read_json(&self.native_dir.join("image.json"))?;
            for key in ["data", "index"] {
                let st = path(&image["upper"], key)?.metadata()?;
                detail["previous_upper"][key] =
                    json!({"identity":[st.dev(),st.ino()],"bytes":st.len()});
            }
        }
        let tick = Instant::now();
        let incremental = enabled("IDAX_INCREMENTAL_SEAL", true)?;
        let sealed = self
            .native(if incremental { "checkpoint" } else { "flush" }, json!({}))?
            .0;
        detail["incremental_seal"] = json!(incremental);
        detail["native_checkpoint_ns"] = json!(ns(tick));
        if self.dax_scope.is_some() {
            let st = path(&sealed, "sealed_data")?.metadata()?;
            ensure!(
                json!([st.dev(), st.ino()]) == detail["previous_upper"]["data"]["identity"]
                    && st.mode() & 0o222 == 0
                    && number(&sealed, "payload_copy_bytes")? == 0,
                "native seal changed the body inode or copied payload"
            );
            detail["sealed_bytes"] = json!(st.len());
        }
        let tick = Instant::now();
        let root = self.root()?;
        detail["broker_root_ns"] = json!(ns(tick));
        if let Some(scope) = self.dax_scope {
            detail["guest_root"] = json!({
                "incremental_dax":scope.incremental, "base_identity":scope.base,
                "generation":root["root"]["generation"], "resources":root["sources"]
            });
        }
        let tick = Instant::now();
        if policy.compact {
            policy.root_generation = number(&root["root"], "generation")?;
        }
        let ack = self.guest("root", root)?;
        detail["guest_root_ns"] = json!(ns(tick));
        if self.dax_scope.is_some() {
            ensure!(
                ack["ok"] == true && ack["tx"] == json!(self.tx) && ack["frozen"] == true,
                "guest rejected DAX root"
            );
            detail["guest_root"]["ack"] = ack;
        }
        self.fault("root")?;
        let rooted = Instant::now();
        let handoff = incremental && enabled("IDAX_CAPTURE_HANDOFF", true)?;
        // A small new upper rarely justifies walking the entire resident
        // catalog. Keep ordinary folios in RAM and the acknowledged root
        // available for demand faults. Never reuse an old mapping decision.
        let deferred =
            handoff && floor != 0 && path(&sealed, "sealed_data")?.metadata()?.len() < floor;
        detail["handoff_min_bytes"] = json!(floor);
        detail["handoff_deferred"] = json!(deferred);
        for key in [
            "ranges_tx_bytes",
            "ranges_rx_bytes",
            "ranges_encode_ns",
            "ranges_decode_ns",
            "ranges_exchange_ns",
            "handoff_tx_bytes",
            "handoff_rx_bytes",
            "handoff_encode_ns",
            "handoff_decode_ns",
            "handoff_exchange_ns",
            "ranges_vsock_ns",
            "ranges_calls",
            "visited_inodes",
            "candidate_pages",
            "range_rows",
            "ranges_ioctl_ns",
            "prepare_source_rpc_ns",
            "prepare_source_calls",
            "source_ioctl_ns",
            "hints_update_ns",
            "source_ioctl_count",
            "guest_handoff_ns",
            "guest_handoff_ioctl_ns",
            "handoff_calls",
        ] {
            detail[key] = json!(0);
        }
        let installed = self.handoff(&mut detail, handoff && !deferred, policy)?;
        let handed = Instant::now();
        self.drain(&mut detail)?;
        let marker = self.config.work.join("idax-capture-probe");
        let reuse = if marker.exists() {
            let probe = read_json(&marker)?;
            self.guest(
                "prepare-reuse",
                json!({"bytes":64<<20,"warm_allocations":3}),
            )?;
            Some(probe)
        } else {
            None
        };
        let tick = Instant::now();
        merge(&mut detail, self.guest("report-free", json!({}))?)?;
        detail["report_free_ns"] = json!(ns(tick));
        let reuse_result = if let Some(reuse) = reuse {
            self.guest("reuse", json!({"bytes":reuse["bytes"]}))?
        } else {
            Value::Null
        };
        let publish_started = Instant::now();
        let bundle = destination.join("idax");
        fs::create_dir(&bundle)?;
        let bundle = fs::canonicalize(bundle)?;
        let mut links = BTreeMap::new();
        let mut bindings = self.bindings.clone();
        for b in &mut bindings {
            let source = path(b, "path")?;
            let target = bundle.join(format!(
                "source-{}-{}",
                number(b, "device")?,
                number(b, "inode")?
            ));
            fs::hard_link(&source, &target)?;
            let st = target.metadata()?;
            ensure!(
                (st.dev(), st.ino(), st.len())
                    == (
                        number(b, "device")?,
                        number(b, "inode")?,
                        number(b, "file_size")?
                    ),
                "hardlink identity mismatch"
            );
            b["path"] = json!(target);
            links.insert(source, target);
        }
        let mut root = read_json(&self.last_root)?;
        rewrite_root(&mut root, &links)?;
        let root_path = bundle.join("root.json");
        let image = bundle.join("image.json");
        let output = bundle.join("idax.json");
        merge(
            &mut detail,
            json!({"freeze_ns":frozen.duration_since(started).as_nanos() as u64,
            "seal_root_ns":rooted.duration_since(frozen).as_nanos() as u64,"handoff_ns":handed.duration_since(rooted).as_nanos() as u64,
            "installed_pages":installed,"handoff_enabled":handoff}),
        )?;
        let mut metadata = json!({"version":1,"root":root_path,"bindings":bindings,"tx":self.tx,
            "binding_generations":self.binding_generations,"image":image,"image_bytes":self.config.size,
            "sealed":sealed,"reuse_probe":reuse_result,"metrics":detail});
        let upper = if incremental {
            json!({})
        } else {
            let config = read_json(&self.native_dir.join("image.json"))?;
            ensure!(
                rows(&root, "sources")?.iter().skip(1).all(Value::is_null),
                "Static-DAX permits only base source slot 0"
            );
            let (upper, stats) = static_upper::copy_upper_measured(&config["upper"], &bundle)?;
            metadata["upper_copies"] = json!({"capture":stats});
            metadata["private_upper"] = upper.clone();
            upper
        };
        publish_json(&[
            (root_path.clone(), root),
            (
                image.clone(),
                json!({"lowers":[],"upper":upper,"nativeIndex":root_path,"idaxMetadata":output}),
            ),
            (output.clone(), metadata.clone()),
        ])?;
        detail["bundle_publish_ns"] = json!(ns(publish_started));
        detail["bundle_fsync_count"] = json!(if enabled("IDAX_BUNDLE_BATCH_SYNC", true)? {
            4
        } else {
            6
        });
        metadata["metrics"] = detail.clone();
        self.captured = Some(metadata);
        merge(
            &mut detail,
            json!({"metadata":output,"image":image,"live_bindings":self.bindings}),
        )?;
        Ok(detail)
    }
}
