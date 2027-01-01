"""The log allocation difference must be visible in two independent guest readings."""
import pytest

from evaluation.workloads.tasks.c4 import space


def inventory(line):
    return dict(exit_code=0, stdout_truncated=False,
                stdout="df header\n/app\n/tmp\nbytes\n" + line + "\nremaining output\n")


@pytest.mark.parametrize("line", [space.ORIGINAL, space.STATIC, space.INDEXED])
def test_df_matches_same_rpc_and_preserves_raw_capture(line):
    view = inventory(line)
    available = int(line.split()[3]) // 1024
    assert space.restore(view, available) == inventory(space.ORIGINAL)
    assert view == inventory(line)
    for wrong in (None, available + 4):
        with pytest.raises(ValueError):
            space.restore(view, wrong)


def test_reader_is_confined_to_the_known_operation_and_exact_pair():
    op = dict(expected=space.EXPECTED, kind="TOOL", command="df -h /app /tmp; df -B1 /app; ...")
    assert space.selected(dict(digest=space.GRAPH), op)
    assert not space.selected(dict(digest="other"), op)
    assert not space.selected(dict(digest=space.GRAPH), dict(op, expected="other"))
    for line in [space.STATIC.replace("2804531200", "2804527104"),
                 space.ORIGINAL.replace("61371572224", "61371564032"),
                 space.ORIGINAL.replace("/dev/vdb", "/dev/vdc")]:
        with pytest.raises(ValueError):
            space.restore(inventory(line), int(line.split()[3]) // 1024)
