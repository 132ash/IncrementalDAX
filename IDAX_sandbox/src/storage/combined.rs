//! Optional one-process initialization and serving, with an owned ready pipe.
use anyhow::{ensure, Context, Result};
use serde_json::Value;
use std::{fs::File, io::Write, os::fd::FromRawFd};

pub(crate) struct HybridStart {
    pub directory: String,
    pub size: u64,
    pub root: String,
    pub queues: u16,
    pub ready: Option<File>,
    pub init_ns: u64,
}
pub(crate) fn parse(args: &[String]) -> Result<HybridStart> {
    ensure!(
        args.len() >= 5 && args[3] == "--block-root",
        "native-serve-hybrid DIR SIZE --block-root ROOT [QUEUES] [--ready-fd FD]"
    );
    let size = args[2].parse()?;
    ensure!(
        size > 0 && size % 4096 == 0,
        "image size must be page aligned"
    );
    let mut cursor = 5;
    let queues = if args.get(cursor).is_some_and(|s| s != "--ready-fd") {
        cursor += 1;
        args[cursor - 1].parse()?
    } else {
        1
    };
    ensure!(matches!(queues, 1 | 2 | 4), "queue count must be 1, 2 or 4");
    let ready = if cursor < args.len() {
        ensure!(
            args.len() == cursor + 2 && args[cursor] == "--ready-fd",
            "expected --ready-fd FD"
        );
        let fd: i32 = args[cursor + 1].parse()?;
        // The broker maps its CLOEXEC pipe to stdin with posix_spawn's stdio
        // actions. Native has no stdin protocol; stdout/stderr remain logs.
        ensure!(fd == 0 || fd > 2, "ready fd must not replace stdout/stderr");
        ensure!(
            unsafe { libc::fcntl(fd, libc::F_GETFD) } >= 0,
            "invalid ready fd"
        );
        let file = unsafe { File::from_raw_fd(fd) };
        // Keep it private if native initialization ever launches another child.
        ensure!(
            unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } == 0,
            "ready CLOEXEC"
        );
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
        ensure!(
            flags >= 0 && flags & libc::O_ACCMODE == libc::O_WRONLY,
            "ready fd must be write-only"
        );
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        ensure!(
            unsafe { libc::fstat(fd, &mut st) } == 0 && st.st_mode & libc::S_IFMT == libc::S_IFIFO,
            "ready fd must be a pipe"
        );
        Some(file)
    } else {
        None
    };
    Ok(HybridStart {
        directory: args[1].clone(),
        size,
        root: args[4].clone(),
        queues,
        ready,
        init_ns: 0,
    })
}
pub(crate) fn notify_ready(mut file: File, value: &Value) -> Result<()> {
    let mut bytes = serde_json::to_vec(value)?;
    bytes.push(b'\n');
    ensure!(bytes.len() <= 4096, "native readiness bound");
    file.write_all(&bytes).context("native readiness pipe")?;
    // Drop closes the write end: the broker requires a complete JSON + EOF.
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Read;
    use std::os::fd::AsRawFd;
    #[test]
    fn combined_arguments_are_strict_and_ready_pipe_closes() -> Result<()> {
        let args = |tail: &[&str]| -> Vec<String> {
            [
                "native-serve-hybrid",
                "/tmp/idax",
                "4096",
                "--block-root",
                "/tmp/root.json",
            ]
            .into_iter()
            .chain(tail.iter().copied())
            .map(str::to_owned)
            .collect()
        };
        assert_eq!(parse(&args(&[]))?.queues, 1);
        assert_eq!(parse(&args(&["4"]))?.queues, 4);
        assert!(parse(&args(&["3"])).is_err());
        assert!(parse(&args(&["--ready-fd", "1"])).is_err());
        assert!(parse(&args(&["--ready-fd", "999999"])).is_err());
        let mut fds = [-1; 2];
        ensure!(
            unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) } == 0,
            "pipe"
        );
        let mut reader = unsafe { File::from_raw_fd(fds[0]) };
        let fd = fds[1].to_string();
        let start = parse(&args(&["2", "--ready-fd", &fd]))?;
        assert_ne!(
            unsafe { libc::fcntl(start.ready.as_ref().unwrap().as_raw_fd(), libc::F_GETFD) }
                & libc::FD_CLOEXEC,
            0
        );
        notify_ready(
            start.ready.unwrap(),
            &serde_json::json!({"device":"/dev/ublkb1","id":1}),
        )?;
        let mut bytes = String::new();
        reader.read_to_string(&mut bytes)?;
        assert!(bytes.ends_with('\n'));
        assert_eq!(serde_json::from_str::<Value>(&bytes)?["id"], 1);
        Ok(())
    }
}
