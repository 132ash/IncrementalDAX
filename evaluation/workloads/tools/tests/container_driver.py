"""Historical v1 offline regression fixtures. No default execution transport."""
from __future__ import annotations

import base64
import copy
import json
import re
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from common import sha256

STATE_DIR = "/tmp/.idax-live-shell"
SAVE_SHELL = r'''
__idax_save() {
    __idax_rc=$?
    trap - EXIT
    builtin set +o > /tmp/.idax-live-shell/options
    builtin shopt -p > /tmp/.idax-live-shell/shopt || :
    set +e +u
    builtin pwd -P > /tmp/.idax-live-shell/cwd
    {
        while IFS= read -r __idax_name; do
            case "$__idax_name" in
                __idax_*|BASH*|EUID|UID|PPID|SHELLOPTS|FUNCNAME|GROUPS|DIRSTACK|PIPESTATUS|LINENO|RANDOM|SRANDOM|SECONDS|EPOCH*|_|PWD) continue ;;
            esac
            __idax_decl=$(builtin declare -p "$__idax_name" 2>/dev/null) || continue
            builtin printf '%s\n' "$__idax_decl"
        done < <(builtin compgen -v)
        builtin unset -f __idax_save
        builtin declare -f
        builtin alias -p
        builtin umask -p
        builtin printf 'set --'
        for __idax_arg in "$@"; do builtin printf ' %q' "$__idax_arg"; done
        builtin printf '\n'
        /bin/cat /tmp/.idax-live-shell/options /tmp/.idax-live-shell/shopt
    } > /tmp/.idax-live-shell/state.tmp
    /bin/mv /tmp/.idax-live-shell/state.tmp /tmp/.idax-live-shell/state.bash
    builtin exit "$__idax_rc"
}
trap '__idax_save "$@"' EXIT
'''


from live_records import observation


def execution(cwd, code, stdout=b"", stderr=b"", *, latency=0, timed_out=False, dirty=None):
    return {"cwd": cwd, "exit_code": code, "stdout_b64": base64.b64encode(stdout).decode(),
            "stderr_b64": base64.b64encode(stderr).decode(), "stdout_bytes": len(stdout), "stderr_bytes": len(stderr),
            "stdout_sha256": sha256(stdout), "stderr_sha256": sha256(stderr), "exec_latency_ms": latency,
            "timed_out": timed_out, "workspace_dirty_files_hint": dirty}


class DockerContainerDriver:
    def __init__(self, campaign_id, *, runner, process=None):
        self.process = process
        self.campaign_id, self.runner = campaign_id, runner
        self.containers, self.snapshots = set(), set()
        self.snapshot_tags = {}
        self.lock = threading.Lock()

    def _run(self, args, **kwargs):
        result = self.runner(["docker", *args], capture_output=True, **kwargs)
        if result.returncode:
            # Docker diagnostics can echo command strings or mounted host paths.
            raise RuntimeError(f"Docker {args[0]} failed (exit {result.returncode}); diagnostics withheld")
        return result.stdout

    def cwd(self, handle):
        value = self._run(["exec", handle, "cat", STATE_DIR + "/cwd"]).decode().rstrip("\n")
        if not value.startswith("/"):
            raise RuntimeError("container shell has no absolute working directory")
        return value

    def execute(self, handle, command, timeout):
        cwd = self.cwd(handle)
        # Persist variables at top level; source inside a function would make `declare` local.
        wrapper = SAVE_SHELL + f"\ncd -- {shlex.quote(cwd)} || exit\n" + (
            f"if test -f {STATE_DIR}/state.bash; then source {STATE_DIR}/state.bash; fi\n")
        wrapper += "builtin eval -- " + shlex.quote(command) + "\n"
        started = time.monotonic()
        timed_out = False
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            process = self.process(["docker", "exec", handle, "bash", "--noprofile", "--norc", "-c", wrapper],
                                       stdout=out, stderr=err)
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._run(["kill", handle])  # Kill the whole process tree, not only the docker CLI.
                try:
                    code = process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise RuntimeError("Docker exec did not acknowledge container termination") from None
                self._run(["start", handle])
            except BaseException:
                self._run(["kill", handle])
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
            out.seek(0); err.seek(0)
            stdout, stderr = out.read(), err.read()
        if code < 0:
            raise RuntimeError("Docker transport was interrupted before an exit code was recorded")
        # Side-effect-free workspace hint; it does not assert task success.
        dirty = self.runner(["docker", "exec", "-w", cwd, handle, "git", "status", "--porcelain", "-z"],
                            capture_output=True)
        hint = dirty.stdout.count(b"\x00") if dirty.returncode == 0 else None
        return execution(cwd, code, stdout, stderr, latency=(time.monotonic() - started) * 1000,
                         timed_out=timed_out, dirty=hint)

    def checkpoint(self, handle):
        tag = "idax-live-checkpoint:" + uuid.uuid4().hex
        output = self._run(["commit", "--change",
                           "LABEL idax.live_sampler.campaign=" + self.campaign_id, handle, tag]).decode()
        # Some Docker versions put deprecation notices on stdout. Only admit the
        # exact immutable image ID, never the whole human-readable CLI output.
        matches = re.findall(r"(?m)^sha256:[a-f0-9]{64}$", output)
        if len(matches) != 1:
            raise RuntimeError("Docker commit did not return one immutable image ID")
        digest = matches[0]
        with self.lock:
            self.snapshots.add(digest)
            self.snapshot_tags.setdefault(digest, set()).add(tag)
        return digest

    def release_snapshot(self, digest):
        with self.lock:
            owned = digest in self.snapshots
        if owned:
            # No global prune: only images created/loaded by this driver are eligible.
            # Retained checkpoints have tags: deleting a pruned child must not let
            # Docker implicitly garbage-collect an untagged ancestor used for backtracking.
            for tag in self.snapshot_tags.get(digest, {digest}):
                self._run(["image", "rm", tag])
            with self.lock:
                self.snapshots.discard(digest)
                self.snapshot_tags.pop(digest, None)


class MockContainerDriver:
    def __init__(self, campaign_id="offline", executor=None, hot_paths=None):
        self.campaign_id, self.executor = campaign_id, executor
        self.hot_paths = hot_paths or {}
        self.containers, self.snapshots = {}, {}
        self.created, self.removed, self.released, self.executed = [], [], [], []
        self.lock = threading.RLock()

    def inspect_image(self, image):
        return image if image.startswith("sha256:") else "sha256:" + sha256(image.encode())

    def start(self, image, **kwargs):
        with self.lock:
            handle = uuid.uuid4().hex
            self.containers[handle] = copy.deepcopy(self.snapshots.get(image, {"cwd": "/workspace", "commands": [], "files": {}}))
            self.created.append(handle)
            return handle

    def execute(self, handle, command, timeout):
        state = self.containers[handle]
        cwd = state["cwd"]
        self.executed.append(command)
        if self.executor:
            result = self.executor(state, command, timeout)
        else:
            result = execution(cwd, 1 if command == "false" else 0, (command + "\n").encode(), latency=1,
                               dirty=len(state["commands"]))
            if command.startswith("cd /"):
                state["cwd"] = command[3:]
        state["commands"].append(command)
        return result

    def probe(self, handle, paths):
        state = self.containers[handle]
        return [{"path": p, "exists": bool(self.hot_paths.get(p, len(state["commands"]))),
                 "size_bytes": self.hot_paths.get(p, len(state["commands"]))} for p in paths]

    def checkpoint(self, handle):
        with self.lock:
            data = copy.deepcopy(self.containers[handle])
            digest = "sha256:" + sha256(json.dumps(data, sort_keys=True).encode())
            self.snapshots[digest] = data
            return digest

    def remove(self, handle):
        with self.lock:
            self.containers.pop(handle, None)
            self.removed.append(handle)

    def release_snapshot(self, digest):
        with self.lock:
            self.snapshots.pop(digest, None)
            self.released.append(digest)

    def save_snapshot(self, digest, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(self.snapshots[digest]))

    def load_snapshot(self, path, digest):
        self.snapshots[digest] = json.loads(Path(path).read_text())
        return digest

    def close(self):
        for handle in list(self.containers):
            self.remove(handle)
        for digest in list(self.snapshots):
            self.release_snapshot(digest)
