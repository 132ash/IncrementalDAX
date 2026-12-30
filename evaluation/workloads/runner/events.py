"""Stable IDs, bounded feedback and validation shared by the active graph reader and writer."""
from hashlib import sha256
import json
import re


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode()


def identity(value):
    """Small stable identifier for input pairing and resume, outside the timed path."""
    return sha256(canonical(value)).hexdigest()


def feedback_bytes(result):
    return (f"exit_code={result['exit_code']}\nstdout:\n{result['stdout']}\nstderr:\n{result['stderr']}").encode()


MARKER = b"\n...[truncated]...\n"


def visible_ranges(size, limit):
    n = min(size, max(0, limit - len(MARKER)))
    return n // 2, size - (n - n // 2)


def feedback(result, limit=4096):
    """Exactly the bounded UTF-8 observation sent to the next model request."""
    data = feedback_bytes(result)
    if len(data) <= limit and not any(result.get(k + "_truncated") for k in ("stdout", "stderr")):
        return data.decode()
    head, tail = visible_ranges(len(data), limit)
    return (data[:head] + MARKER[:limit] + data[tail:]).decode("utf8", "ignore")


def observation(result):
    """Compare the model-visible bytes, status and original lengths without saving output."""
    evidence = dict(exit_code=result["exit_code"], signal=result.get("signal"),
                    timed_out=result.get("timed_out", False))
    if "shell_state_id" in result:
        state = result["shell_state_id"]
        check(isinstance(state, str) and re.fullmatch("[a-f0-9]{64}", state), "invalid shell state")
        evidence["shell_state_id"] = state
    for stream in ("stdout", "stderr"):
        data = result[stream].encode()
        evidence[stream + "_bytes"] = result.get(stream + "_bytes", len(data))
        evidence[stream + "_truncated"] = result.get(stream + "_truncated", False)
        evidence[stream + "_visible"] = sha256(data).hexdigest()
    return evidence


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def number(value, name):
    check(type(value) is int and value >= 0, "invalid or missing " + name)
    return value


def wait(meta, index):
    return dict(kind="WAIT", ns=meta["observed_wait_ns"], request_id=meta["request_id"], turn=index)
