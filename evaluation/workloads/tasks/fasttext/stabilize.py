"""Display edits for the pinned g2Yrob4q tool prefix. Leave raw logs intact."""

import re
import shlex

NOTE = """The model file must be reproducible byte for byte. Use deterministic input order,
explicit random seeds and fastText -thread 1 with an explicit -seed for training and quantization.
Do not use wall-clock autotuning. Keep progress redraws, PIDs, rates, timing and live resource readings out of displayed output.
Use -verbose 0 or keep full logs in the guest. Report actual errors, exit codes, file sizes and
validation scores. The private test set is unavailable during development. Submit your best
candidate when further experiments cease to be productive, even if accuracy is uncertain."""


_ADDRESS = (r"s@^(<pyarrow\._parquet\.ParquetSchema object at )0x[0-9a-f]+>$@"
            r"\1<address>>@")
_MEMORY = r"s@^(MemFree|MemAvailable|Buffers|Cached): +[0-9]+ kB$@\1: <live> kB@"
# Bash also prints the PID of the other end of an aborted pipeline.
_PID = (r"s@^((/bin/)?bash: line [0-9]+:) +[0-9]+ (Aborted|Floating point exception)@\1 <pid> \3@;"
        r"s@^ +[0-9]+ (Done +\|)@ <pid> \1@")

# A terminal redraw overwrites the preceding frame on the same line. Keep
# the last frame, including percentage, learning rate and average loss.
_FRAME = (r"Progress: +[0-9]+\.[0-9]+% words/sec/thread: +[0-9]+ lr: +[0-9.]+"
          r" avg\.loss: +[0-9.]+ ETA: +[0-9]+h +[0-9]+m +[0-9]+s *")
_DISPLAY = (
    rf"s@(\r{_FRAME})+\r({_FRAME})$@\r\2@;"
    r"s@(^|\r)(Progress: +[0-9]+\.[0-9]+% words/sec/thread:) +[0-9]+"
    r"( lr: +[0-9.]+ avg\.loss: +[0-9.]+ ETA:) +[0-9]+h +[0-9]+m +[0-9]+s *$@"
    r"\1\2 <rate>\3 <eta>@"
)
_READER = re.compile(r"tr '\\r' '\\n' < (\S+) (?=\| grep )")


def _replace(command, old, new):
    if command.count(old) != 1:
        raise ValueError("unexpected fastText diagnostic")
    return command.replace(old, new)


def _filter(pattern):
    return "sed -E " + shlex.quote(pattern)


def edit(index, command):
    if index == 1:
        command = _replace(command, "ls -la ", "ls -lA --time-style='+<mtime>' ")
        # Check the actual training space without reporting live free blocks.
        space = """df -B1 --output=avail /app | awk 'NR==2 { print "available >= 3 GiB:", ($1 >= 3221225472) }'"""
        return _replace(command, "df -h /app", space)
    if index == 2:
        return "{\n" + command + "\n} | " + _filter(_ADDRESS)
    if index == 3:
        reader = "cat /proc/meminfo | head -5"
        # MemTotal excludes kernel reservations. Report capacity in whole GiB.
        capacity = """awk '$1=="MemTotal:" {printf "MemTotal: %.0f GiB\\n", $2/1048576; next} {print}'"""
        return _replace(command, reader, reader + " | " + _filter(_MEMORY) + " | " + capacity)
    if index in (10, 14, 16):
        # Collapse terminal redraws before tr turns them into separate rows
        # that could push real diagnostics out of the original grep/tail.
        match, = _READER.finditer(command)
        reader = _filter(_DISPLAY) + " < " + match[1] + r" | tr '\r' '\n' "
        command = _replace(command, match[0], reader)
    if index in (4, 7, 8, 11, 13, 14):
        # The guest uses bash -o pipefail. Route only stderr to this filter
        # and keep the original command's status, including T4's exit 134.
        command = "{\n{\n" + command + "\n} 2>&1 >&3 | " + _filter(_PID) + " >&2\n} 3>&1"
    if index in (5, 8, 11, 13, 14, 15):
        command = "{\n" + command + "\n} | " + _filter(_DISPLAY)
    return command


FIT_NOTE = NOTE + """
Use this final selection phase to deliver the best viable model you can within limited disk space.
Check the inherited candidates on raw held-out text, as the evaluator uses raw text. If a full-data
candidate is already available, select and validate a submission without training more models.
Otherwise you may train one full-data candidate with conservative dimensions (at most 3 epochs)
or quantize an existing candidate. Avoid parameter sweeps, multiple copies and new corpora.
Use at most four further shell calls. Check the size and predictions of /app/model.bin, then submit
even if you expect to miss the accuracy goal. Never display live disk usage or training progress."""


def fit_edit(index, command):
    if index != 17:
        return command
    # The source's %d clips available bytes at INT_MAX. Keep both tests on
    # actual df counters, without displaying changing allocation totals.
    before = r"""df -B1 --output=avail,used /app | awk 'NR==2 {printf "avail_bytes=%d avail_GiB=%.2f used_GiB=%.2f\n",$1,$1/1073741824,$2/1073741824}'"""
    after = """df -B1 --output=avail,used /app | awk 'NR==2 {print "available >= 4 GiB:", ($1 >= 4294967296), "used >= 1 GiB:", ($2 >= 1073741824)}'"""
    return _replace(command, before, after)
