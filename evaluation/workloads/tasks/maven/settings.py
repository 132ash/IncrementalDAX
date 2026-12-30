"""Pinned Maven shell defaults and response limits."""
from evaluation.workloads.runner.events import identity

MAVEN_SCHEDULE = "maven-frontier-v1"
MAVEN_CAPTURE = 512 << 10

MAVEN_NOTE = """Your commands will run again on a smaller offline VM. Make each observation reproducible.
Inspect project and tool paths with compact, sorted names. Never inventory /, runtime services,
hardware, resource limits, kernel or disk usage. Avoid ls -l, unstable file metadata, benchmarking
and pipe-to-head. For version checks show only the version, without the OS or host information.
Use predictable work paths. For Maven, Java and compiler diagnostics, redirect combined logs to a
named file, retain the exit status, then report the actual outcome and concise stable error lines.
Do not print build tails, progress, JVM identities, temporary names, warning lists, time measurements
or counts of bytes in changing logs. Keep the real exit code. Inspect files further if needed.
The delivered program must still produce its exact required output. Test it directly. Work offline,
use the installed sources and caches. If offered a relevant next command you may adopt it.
Use prepare for setting up the toolchain, attempt for builds, repairs and experiments. Prefer a
focused workflow with meaningful checks. Do not rerun an already established check without cause."""


def maven_settings():
    """Both sample and replay use the same process defaults, including restored children."""
    return dict(maven_note_sha256=identity(MAVEN_NOTE), process_limit=8192,
                shell_env=dict(MAVEN_OPTS="-XX:ActiveProcessorCount=1 -XX:+UseSerialGC -Xmx1024m",
                               SOURCE_DATE_EPOCH="1704067200", PYTHONHASHSEED="0"))
