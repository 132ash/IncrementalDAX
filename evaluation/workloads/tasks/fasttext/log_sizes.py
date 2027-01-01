"""Five verbose quantization logs have already been checked at their producer TOOL."""
import re

from evaluation.workloads.runner.events import check, identity

GRAPH = "c312499ef2496b99a9d313bf17e61277c6f986200c90f4ab01d9d28067cb3cc1"
READER = "fasttext-quantize-log-size-v1"
COMMAND = "a941c055c29b7258666193e638c81e5f5a0cdf1ba1ee5da1001a682c2f3f921f"
FEEDBACK = "4e9ec4a812268751af2e3829ef2b21c92b93958d3bcd35b5d9398c12a7386f9a"
SIZES = {"qtoy2_q.log": 240, "qtoy2_q500.log": 240, "qtoy_q.log": 240,
         "sub_punct_q100k.log": 239, "toyq.log": 239}
LINE = re.compile(r"(?m)^       (239|240) ([a-z0-9_]+\.log)$")
POLICY = dict(reader=READER, command=COMMAND, feedback=FEEDBACK, sizes=SIZES, pattern=identity(LINE.pattern))


def selected(source, op):
    donor = source.get("strategy") == "rollout-tvcache" and source.get("continued_from") == GRAPH
    return ((donor or source.get("digests_only") and source.get("digest") == GRAPH)
            and source.get("task") == "fasttext" and op.get("kind") == "TOOL"
            and op.get("expected") == FEEDBACK and identity(op["command"]) == COMMAND)


def restore(view):
    check(not view["stdout_truncated"] and "stdout_sha256" not in view and view["exit_code"] == 0,
          "unexpected fastText capture")
    # T17 lists file sizes. Accept only the two observed widths, on exactly
    # the five named logs. All model, text and other log sizes stay literal.
    text = view["stdout"]
    check([m[2] for m in LINE.finditer(text)] == list(SIZES), "changed quantization log inventory")
    out = dict(view, stdout=LINE.sub(lambda m: f"       {SIZES[m[2]]} {m[2]}", text))
    check(identity(out) == FEEDBACK, "different fastText inventory")
    return out
