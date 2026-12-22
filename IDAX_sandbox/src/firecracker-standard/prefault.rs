// SPDX-License-Identifier: Apache-2.0
// Standard KVM experiment. Only vCPU PREPARE exits can submit advice.
// The controller's prepare-source and restore-ready paths are unchanged.

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
enum PrefaultMode {
    Off,
    Hints,
    Read,
    Mmap,
    Both,
}

impl PrefaultMode {
    fn parse(private: bool, value: Option<&str>) -> io::Result<Self> {
        match (private, value) {
            (false, Some("off")) => Ok(Self::Off),
            (false, Some("hints")) => Ok(Self::Hints),
            (false, Some("read")) => Ok(Self::Read),
            (false, Some("mmap")) => Ok(Self::Mmap),
            (false, Some("both")) => Ok(Self::Both),
            _ => Err(invalid(
                "expected explicit standard prefault mode and host source off",
            )),
        }
    }

    fn boot_arg(self) -> &'static str {
        match self {
            Self::Off | Self::Hints => "",
            Self::Read => " native_cache.standard_prefault=1",
            Self::Mmap => " native_cache.standard_prefault=2",
            Self::Both => " native_cache.standard_prefault=3",
        }
    }

    fn accepts(self, op: u64) -> bool {
        match op {
            0..=4 => true,
            5 => matches!(self, Self::Read | Self::Both),
            6 => matches!(self, Self::Mmap | Self::Both),
            _ => false,
        }
    }
}

#[derive(Debug, Default, Serialize)]
struct AdviceTotals {
    requests: u64,
    requested: u64,
    skipped: u64,
    clipped: u64,
    submitted: u64,
    standard: u64,
    bytes: u64,
    interrupted: u64,
    failed: u64,
    stalled: u64,
    partial: u64,
    aborted: u64,
    ns: u64,
}

#[derive(Debug, Default, Serialize)]
struct AdviceStats {
    hints: AdviceTotals,
    read: AdviceTotals,
    mmap: AdviceTotals,
}

#[derive(Debug, Serialize)]
struct AdviceEvent {
    op: u64,
    index: u64,
    generation: u64,
    offset: u64,
    length: u64,
    skip: u64,
    submitted: u64,
    bytes: u64,
    ioctls: u64,
    failed: bool,
    ns: u64,
}

#[derive(Debug, Default, Serialize)]
struct AdviceTrace {
    events: Vec<AdviceEvent>,
    lost: u64,
}

#[derive(Debug, Default)]
struct Advice {
    stats: AdviceStats,
    trace: Option<AdviceTrace>,
    previous: Option<(u64, Hint)>,
}

impl Advice {
    fn trace_control(&mut self, action: &str) -> io::Result<Value> {
        match action {
            "begin" if self.trace.is_none() => {
                self.trace = Some(AdviceTrace::default());
                Ok(json!({"tracing": true}))
            }
            "end" if self.trace.is_some() => Ok(json!(self.trace.take())),
            _ => Err(invalid("invalid or overlapping advice trace")),
        }
    }

    // Coalesce just the advancing overlap of two consecutive legacy hints.
    // Reopens, backward seeks and retries must be able to rebuild lost EPTs.
    // New read/mmap windows are already coalesced by each file/VMA in guest.
    fn overlap(&self, r: &[u64; 8]) -> u64 {
        if let Some((seq, prev)) = &self.previous {
            let end = prev.offset + prev.length;
            if seq.checked_add(2) == Some(r[6])
                && (prev.index, prev.generation) == (r[0], r[1])
                && prev.offset < r[2]
                && r[2] < end
                && end < r[2] + r[3]
            {
                return end - r[2];
            }
        }
        0
    }
}

// Word 4 is either zero or a pair of page bounds for a single extent.
// Never extend the request to those bounds or follow an aperture alias.
fn direct_advice(r: &[u64; 8], b: &Binding) -> bool {
    if r[6] & 1 == 0 || r[3] < 2 * PAGE || !inside(r[2], r[3], b.offset, b.length) {
        return false;
    }
    if r[4] == 0 {
        return true;
    }
    let begin = (r[4] & 0xffff_ffff) * PAGE;
    let end = (r[4] >> 32) * PAGE;
    begin <= r[2] && r[2] + r[3] <= end
}

impl Idax {
    fn advise(&mut self, r: &[u64; 8]) -> io::Result<()> {
        let binding = self.binding(r[0], r[1])?;
        if !direct_advice(r, binding) {
            // v2 legacy hints also allow aperture aliases. Leave them alone.
            return if r[5] <= 4 {
                Ok(())
            } else {
                Err(invalid("invalid demand advice"))
            };
        }
        let legacy = r[5] <= 4;
        let skip = if legacy { self.advice.overlap(r) } else { 0 };
        let offset = r[2] + skip;
        let limit = if legacy { 16 } else { 512 };
        let submitted = (r[3] - skip).min(limit * PAGE);
        let before = self.host_stats.get();
        let start = Instant::now();
        let failed = self.prefault_limited(offset, submitted, 8).is_err();
        let ns = start.elapsed().as_nanos() as u64;
        let after = self.host_stats.get();
        self.advice.previous = if legacy && !failed {
            Some((
                r[6],
                Hint {
                    index: r[0],
                    generation: r[1],
                    offset,
                    length: submitted,
                },
            ))
        } else {
            None
        };
        let s = match r[5] {
            5 => &mut self.advice.stats.read,
            6 => &mut self.advice.stats.mmap,
            _ => &mut self.advice.stats.hints,
        };
        s.requests += 1;
        s.requested += r[3];
        s.skipped += skip;
        s.clipped += r[3] - skip - submitted;
        s.submitted += submitted;
        s.standard += after.standard - before.standard;
        s.bytes += after.bytes - before.bytes;
        s.interrupted += after.interrupted - before.interrupted;
        s.partial += after.partial - before.partial;
        s.failed += after.failed - before.failed;
        s.stalled += after.stalled - before.stalled;
        s.aborted += u64::from(failed);
        s.ns += ns;
        if let Some(trace) = &mut self.advice.trace {
            if trace.events.len() < 4096 {
                trace.events.push(AdviceEvent {
                    op: r[5],
                    index: r[0],
                    generation: r[1],
                    offset: r[2],
                    length: r[3],
                    skip,
                    submitted,
                    bytes: after.bytes - before.bytes,
                    ioctls: after.standard - before.standard,
                    failed,
                    ns,
                });
            } else {
                trace.lost += 1;
            }
        }
        // Only the optional KVM operation can fail softly. Binding errors
        // were already returned to the guest. No residency is promised.
        Ok(())
    }
}

fn prefault_loop(
    stats: &mut HostStats,
    gpa: u64,
    length: u64,
    mut attempts: u64,
    mut submit: impl FnMut(&mut [u64; 8]) -> io::Result<()>,
) -> io::Result<()> {
    let mut args = [gpa, length, 0, 0, 0, 0, 0, 0];
    while args[1] > 0 {
        if attempts == 0 {
            return Err(invalid("prefault retry budget exhausted"));
        }
        attempts -= 1;
        let previous = args;
        stats.standard += 1;
        if let Err(err) = submit(&mut args) {
            if err.raw_os_error() == Some(libc::EINTR) {
                stats.interrupted += 1;
                args = previous;
                continue;
            }
            stats.failed += 1;
            return Err(err);
        }
        // Partial completion must leave the exact page-aligned suffix.
        if args[1] >= previous[1]
            || args[1] % PAGE != 0
            || args[0].checked_add(args[1]) != Some(gpa + length)
        {
            stats.stalled += 1;
            return Err(invalid("invalid KVM prefault progress"));
        }
        stats.bytes += previous[1] - args[1];
        stats.partial += u64::from(args[1] != 0);
    }
    Ok(())
}

#[cfg(test)]
mod standard_prefault {
    use super::*;

    #[test]
    fn mode_and_guest_agree() {
        for (name, read, mmap) in [
            ("off", false, false),
            ("hints", false, false),
            ("read", true, false),
            ("mmap", false, true),
            ("both", true, true),
        ] {
            let mode = PrefaultMode::parse(false, Some(name)).unwrap();
            assert!(PrefaultMode::parse(true, Some(name)).is_err());
            assert_eq!(mode.accepts(5), read);
            assert_eq!(mode.accepts(6), mmap);
            assert_eq!(mode.boot_arg().is_empty(), !read && !mmap);
            assert!(mode.accepts(4) && !mode.accepts(7));
        }
        assert!(PrefaultMode::parse(false, None).is_err());
        assert!(PrefaultMode::parse(false, Some("auto")).is_err());
    }

    #[test]
    fn immutable_extent_and_advancing_overlap() {
        let b = Binding {
            index: 1,
            generation: 2,
            offset: PAGE,
            length: 8 * PAGE,
            file_offset: 0,
            layer: 1,
            device: 1,
            inode: 8,
            file_size: 8 * PAGE,
            refs: 1,
        };
        let mut r = [1, 2, 3 * PAGE, 4 * PAGE, (7 << 32) | 3, 4, 7, 0];
        assert!(direct_advice(&r, &b));
        let mut a = Advice::default();
        a.previous = Some((
            5,
            Hint {
                index: 1,
                generation: 2,
                offset: PAGE,
                length: 4 * PAGE,
            },
        ));
        assert_eq!(a.overlap(&r), 2 * PAGE);
        r[1] += 1;
        assert_eq!(a.overlap(&r), 0);
        r[1] -= 1;
        r[4] -= 1 << 32;
        assert!(!direct_advice(&r, &b));
        r[4] = 0;
        r[2] = PAGE;
        assert_eq!(a.overlap(&r), 0);
        r[2] = 8 * PAGE;
        assert!(!direct_advice(&r, &b));
    }

    #[test]
    fn interrupted_and_partial() {
        let mut s = HostStats::default();
        let mut count = 0;
        prefault_loop(&mut s, PAGE, PAGE * 2, 3, |a| {
            count += 1;
            if count == 1 {
                return Err(io::Error::from_raw_os_error(libc::EINTR));
            }
            assert_eq!(a[0], (count - 1) * PAGE);
            a[0] += PAGE;
            a[1] -= PAGE;
            Ok(())
        })
        .unwrap();
        assert_eq!(
            (s.standard, s.interrupted, s.partial, s.bytes),
            (3, 1, 1, 2 * PAGE)
        );
    }

    #[test]
    fn bounded_retries_and_no_progress() {
        let mut s = HostStats::default();
        assert!(
            prefault_loop(&mut s, PAGE, PAGE, 2, |_| Err(
                io::Error::from_raw_os_error(libc::EINTR)
            ))
            .is_err()
        );
        assert!(prefault_loop(&mut s, PAGE, PAGE, 2, |_| Ok(())).is_err());
        assert!(
            prefault_loop(&mut s, PAGE, PAGE, 2, |a| {
                a[1] = 0;
                Ok(())
            })
            .is_err()
        );
        assert!(
            prefault_loop(&mut s, PAGE, PAGE, 2, |_| Err(
                io::Error::from_raw_os_error(libc::EIO)
            ))
            .is_err()
        );
        assert_eq!(
            (s.standard, s.interrupted, s.stalled, s.failed, s.bytes),
            (5, 2, 2, 1, 0)
        );
    }

    #[test]
    fn explicit_trace_window() {
        let mut a = Advice::default();
        assert!(a.trace_control("end").is_err());
        assert_eq!(a.trace_control("begin").unwrap(), json!({"tracing":true}));
        assert!(a.trace_control("begin").is_err());
        assert_eq!(
            a.trace_control("end").unwrap(),
            json!({"events":[],"lost":0})
        );
    }
}
