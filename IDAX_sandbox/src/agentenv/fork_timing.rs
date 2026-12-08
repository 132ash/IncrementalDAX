//! Optional, cross-process CLOCK_MONOTONIC fork diagnostics.
use std::{
    fs::OpenOptions,
    io::Write,
    path::{Path, PathBuf},
};

fn now_ns() -> u64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    unsafe {
        libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts);
    }
    ts.tv_sec as u64 * 1_000_000_000 + ts.tv_nsec as u64
}

pub(crate) struct Span {
    output: Option<PathBuf>,
    work: PathBuf,
    event: &'static str,
    start_ns: u64,
    extra: serde_json::Value,
}

pub(crate) fn span(work: &Path, event: &'static str) -> Span {
    Span {
        output: std::env::var_os("IDAX_FORK_TIMELINE").map(PathBuf::from),
        work: work.to_owned(),
        event,
        start_ns: now_ns(),
        extra: serde_json::json!({}),
    }
}

impl Span {
    pub(crate) fn set_extra(&mut self, extra: serde_json::Value) {
        if let Some(fields) = extra.as_object() {
            self.extra.as_object_mut().unwrap().extend(fields.clone());
        }
    }
}

impl Drop for Span {
    fn drop(&mut self) {
        let end_ns = now_ns();
        if let Some(path) = &self.output {
            let mut row = self.extra.clone();
            row.as_object_mut().unwrap().extend(
                serde_json::json!({"event":self.event,"work":self.work,
                "pid":std::process::id(),"start_ns":self.start_ns,"end_ns":end_ns})
                .as_object()
                .unwrap()
                .clone(),
            );
            if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) {
                let _ = file.write_all(format!("{row}\n").as_bytes());
            }
        }
    }
}
