"""Display-only edits to the authenticated GcojkpiB pyknotid commands."""

import re
import shlex


# pip reports the compressed size and checksum of a temporary wheel built
# from a random working directory. Keep the full log and the installed files.
_WHEEL = (
    r"s@^(  Created wheel for planarity: filename=planarity-1\.0\.0-cp313-cp313-linux_x86_64\.whl) "
    r"size=[0-9]+ sha256=[a-f0-9]{64}$@\1 size=<build> sha256=<build>@"
)
_EGG = r"s@(/tmp/pip-pip-egg-info-)[a-z0-9_]{8}(/pyknotid\.egg-info)@\1<tmp>\2@g"
_FUNCTION = re.compile(r"(?m)^([ ]+print\((\w+), )(getattr\(planarity, \2, '<\w+>'\))\)$")


def _replace(command, old, new, count=1):
    if command.count(old) != count:
        raise ValueError("unexpected Cython diagnostic")
    return command.replace(old, new)


def edit(index, command):
    if index == 5:
        # Upstream and the replay guests have different kernels and hostnames.
        return _replace(command, "uname -a;", "uname -smo;")
    if index == 15:
        reader = re.findall(r"tail -\d+ /app/logs/pip-deps\.log(?=;)", command)
        tail, = reader
        return _replace(command, tail, tail + " | sed -E " + shlex.quote(_WHEEL))
    if index == 20:
        # This display exceeds the capture limit. Dates in the omitted middle
        # still change its full-stream digest, unlike complete ls summaries.
        command = _replace(command, "ls -la pyknotid/", "ls -la --time-style='+<mtime>' pyknotid/")
        source = ".log | sed -n '1,160p'"
        return _replace(command, source, ".log | sed -En -e " + shlex.quote(_EGG)
                        + " -e '1,160p'", 2)
    if index == 28:
        # Keep the actual attribute lookup, names and missing-attribute result.
        match, = _FUNCTION.finditer(command)
        display = "(lambda v: f'<function {v.__qualname__}>' if inspect.isfunction(v) else v)"
        return _replace(command, match[0], f"{match[1]}{display}({match[3]}))")
    return command
