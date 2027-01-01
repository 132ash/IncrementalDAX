"""Compare three training displays and a read-only usage pipeline against the full captures."""
import re

from evaluation.workloads.runner.events import check, identity
from .log_sizes import GRAPH

READER = "fasttext-training-display-v2"
USAGE = "b2092d92922352442b5c623c2e04c61ba390659fa4903a930c6686162b5c2993"
SIGPIPE = "a165c24b227b367b5c2d18838f81a9c80b6279f78a35b1d9c2da0e593d759253"
ABORT = "495b42f2569982bbb0f45306c004707ec339e86f412f70f4ad7ef4c14a6e2d66"
SUMMARY = "44ba0ac975cb0d5004b10c078c5d65a9368df57f58040e5654ecbffecfaf0ca3"
COMMANDS = {
    USAGE: "fe4b8aaab9cdecaa14df246385828b3f087da61864775a60a2d28fefd68c637f",
    ABORT: "bc550bfa885e5490aa99bd995761f91c87ad2c334c96e5f7180b27ab3a1d0f7b",
    "5e9ec5675ef2107d7e82a4c9c770ad77ceff9ac8af02d8fe89251ef981f3a17f":
        "838ac20ff2f0ed100f8a157818ed0242b426fbebbc8a15e41ce8ba8a29fc8b6b",
    SUMMARY: "6da9000a98e85d39d6372369a9e793169403c21953731a759c747a68137a3795",
}
PID = re.compile(r"^/bin/bash: line 94: +[1-9][0-9]* Aborted ")
RATE = re.compile(r"\rProgress: 100\.0% words/sec/thread: +[1-9][0-9]*(?= lr: )")
POLICY = dict(reader=READER, commands=COMMANDS, sigpipe=SIGPIPE, pid=PID.pattern, rate=RATE.pattern)


def selected(source, op):
    proof = op.get("expected")
    return (source.get("continued_from") == GRAPH and source.get("task") == "fasttext"
            and (source.get("strategy") == "rollout-patr"
                 or source.get("strategy") == "rollout-tvcache" and proof == SUMMARY)
            and op.get("kind") == "TOOL" and proof in COMMANDS and identity(op["command"]) == COMMANDS[proof])


def restore(op, view):
    proof = op["expected"]
    if proof == USAGE:
        # head can close after the first five lines of the 19-line help text.
        # This is the printed pipeline status, never the TOOL exit code.
        check(identity(view) in (USAGE, SIGPIPE), "different fastText help inspection")
        result = dict(view, stdout=view["stdout"].replace("status=141\n", "status=1\n"))
        check(identity(result) == USAGE, "changed fastText help or shell")
        return result
    if proof == ABORT:
        key, rule, value = "stderr", PID, "/bin/bash: line 94:   616 Aborted "
    else:
        key, rule, value = "stdout", RATE, "\rProgress: 100.0% words/sec/thread: 2548872"
    text, count = rule.subn(lambda _: value, view[key])
    result = dict(view, **{key: text})
    check(count == 1 and identity(result) == proof, "changed fastText training output")
    return result
