"""Bind npm and test build timing fields to the original PDF.js feedback."""
import re

from evaluation.workloads.runner.events import check, identity
from . import jasmine, loopback


READER = "pdf-build-times-v1"
REGISTRATION = "6dcf29b3f39896845f418fd9392b6ff82b84b6a418bb03d40e51000dd7d245ad"
PATR = "ea326de2007e9c2bb3aedad4334d13bbe661591234500d18d2814ff546d82928"
INSPECTION = dict(
    branch="g1p1", operation=17,
    command_sha256="1b471fd2ea4e9272ece4cbc6300bfccd8906a6b28139098169397df07f353987",
    op_sha256="8120334324fbfea44196cee127bd1ec7dc8e6b60287912045f672050214bfe6b",
    observations=[
        dict(status=141, feedback="03c749963fb498f668d28619e1f99f3a466d6608984fcf437a73ed94998136db"),
        dict(status=0, feedback="58f5fb92b858f31907340c35908a1fa33bc0f862fe8741e368e822b215d79bbf"),
    ],
)
NEGATIVE = "959221c4492bb3e1e543ff49533b228dfb431162735de10a894ad47a749eedcd"
# The entire command and feedback must match after restoring the reviewed fields.
RECORDS = {
    NEGATIVE: ("f73d1a02bdcf46e3e8773c7a96c1ee7f0f275986d337cd509c7c97b601ad5137", []),
    "f49ed9c59065ee809bba58681111401f76c261f0603c8f13095ce62508598c4c":
        ("82cd2c3c984abc6454eebb2b0b6daf9a7541238d800937cb1f050229e9dd7b1d", []),
    "3ac5fab7d2cfd74d163ccc73675b091f22723b6e3760c3d0848a6def6b302366":
        ("6270f814f9219989a72390a8955595e17b39873ef189243a54bf3a39835acdca",
         ["2027-01-01T14_12_02_284Z"]),
    "699e980fdf374e16038113000b8313a939e720fc040e6f30791f89fd5487aa36":
        ("3dda1ab99502f8e738fac25a5b11fcf41f06291189f61de73f7cb251cbdc8b3b",
         ["2027-01-01T14_12_04_190Z"]),
    "10ed1679007cbac65c710ee6bb3420185e3a697a6e07b277594d5f9388490001":
        ("611e7f9e51961f19c1ac29afeb829d0774653b8d7217c9f7fdaf865688cadb4d",
         ["2027-01-01T14_12_04_645Z"]),
    "08838030ac26fde6d68bf8faa8d42b8d6480ccf491eb5e00f65da9e930b1c46a":
        ("3f572425c4af0fa15eb9423cc3264a47b20b3ea8573d5669086b660f9ed720c2",
         ["2027-01-01T14_12_23_969Z"]),
    "72d8bbd3679a393f322949abf477740c6bbc9bc402dda397fa79a28fd62ac778":
        ("2b0f19fcec45487b8e782425e1f35d21ac2a14f89d776b0b226d3bd5658b31d0",
         ["6s"]),
    "b53a5b19670009fa7421713718f53dbf8ef5b1e98e289f2e65688f3158be9f64":
        ("2e0c6921802832790b572b50c835a4498aec6fdd61666b00af736a8e0d94eadc",
         ["6s"]),
    "541140af12e1ceaee024be760ad338d05a8c8423e484feb27a78c7be463cf440":
        ("9a0a880c28c30e40b01b5309e6dfa56b2ef386d65ac03e25aa0ab83e1ac9bc95",
         ["6s"]),
    "598fea08c7f470d522cdc922e5e69405dcb2c402a986a6654372e6b8b1dae28e":
        ("8e4d49abcce5b183f708eccf405a9bb605aeb26be7f2edc2501122e511144588",
         ["14:13:53", "14:13:53", "14:13:53", "474 \u03bcs", "14:13:53", "14:13:53", "14:13:53", "19 ms",
          "14:13:53", "14:13:53", "117 ms", "14:13:53", "14:13:55", "2.01 s", "14:13:55", "14:14:09", "13 s",
          "14:14:09", "15 s", "14:14:09", "14:14:09", "14:14:09", "11 ms", "14:14:09", "14:14:09", "657 ms",
          "14:14:09", "14:14:24", "15 s", "14:14:24", "15 s", "14:14:24", "31.85", "14:14:57", "33 s", "14:14:57",
          "1.06 min"]),
    "ba17fe3f5bc05d006b3c56a66f7276352733ce0cf0023452f5386c97e390f413":
        ("2f78614fc1f667acdbe01f395862d81031ea0b5d322bf856282a53aa08d23c4c",
         ["714", "105"]),
}
PENDING = bytes.fromhex(
    "32303133343637352728292c2b2a2d2f2e130e190a180b150f12090d100c171608070504030611141f2320222425210002011e1c1b1a1d26"
    "140e16180b0704060805030911190a33342c2b2a2827293130322d2f2e"
)
FIELDS = (
    re.compile(r"(?m)^(?:src/core/evaluator|test/unit/evaluator_spec)\.js (\d+)ms \(unchanged\)$"),
    re.compile(r"(?m)^npm error A complete log of this run can be found in: /opt/offline-cache/npm-cache/_logs/"
               r"(\d{4}-\d\d-\d\dT\d\d_\d\d_\d\d_\d{3}Z)-debug-0\.log$"),
    re.compile(r"(?m)^added 905 packages in (\d+(?:\.\d+)?(?:ms|s|m))$"),
    re.compile(r"(?m)^(?:\d+:)?\[((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)\] (?:Starting|Finished) '[\w-]+'"),
    re.compile(r"(?m)^(?:\d+:)?\[\d\d:\d\d:\d\d\] Finished '[\w-]+' after (\d+(?:\.\d+)? (?:μs|ms|s|min))$"),
    re.compile(r"(?m)^(?:\d+:)?Finished in (\d+(?:\.\d+)?) seconds?$"),
)
POLICY = dict(reader=READER, records=identity(RECORDS), pending=PENDING.hex(), jasmine=jasmine.DIGEST,
              fields=[r.pattern for r in FIELDS])


def selected(source, op):
    if not (loopback.inherited(source) and source.get("registration_digest") == REGISTRATION
            and op.get("kind") == "TOOL"):
        return False
    if source["strategy"] == "rollout-tvcache":
        return jasmine.number(op) is not None
    record = RECORDS.get(op["expected"])
    return bool(record and record[0] == identity(op["command"]))


def positions(text):
    return sorted(match.span(1) for field in FIELDS for match in field.finditer(text))


def pending_names(text):
    """grep -n before and after the fix. The second pipeline prints only tail -30."""
    lines = text.split("\n")
    check(len(lines) >= 99, "short Jasmine report")
    # grep -n includes the line number of each expectation. Node can add
    # one scheduling frame to each of the nine assertion stacks.
    step = int(lines[4].partition(":")[0]) - 69
    check(step in (5, 6), "unexpected Jasmine assertion spacing")
    for n in range(9):
        prefix = f"{69 + step*n}:"
        check(lines[n+3].startswith(prefix), "unexpected assertion number")
        lines[n+3] = f"{69 + 6*n}:" + lines[n+3][len(prefix):]
    names, prefixes = [], []
    for start, count, offset, rank in ((12, 56, 70 + 9*step, 1), (69, 29, 176, 28)):
        for i in range(count):
            prefix = f"{offset + 4*i}:{rank + i}) "
            index = start + i
            check(len(lines) > index and lines[index].startswith(prefix), "wrong pending test index")
            names.append(lines[index][len(prefix):])
            prefixes.append((index, f"{124+4*i}:{1+i}) " if start == 12 else prefix))
    choices = sorted(names[:56])
    check(len(set(choices)) == 56 and len(set(names[56:])) == 29 and set(names[56:]) <= set(choices),
          "different pending tests")
    for (index, prefix), n in zip(prefixes, PENDING, strict=True):
        lines[index] = prefix + choices[n]
    return "\n".join(lines)


def restore(op, view):
    proof = op["expected"]
    text = view["stdout"]
    spans = positions(text)
    if proof in RECORDS:
        original = RECORDS[proof][1]
    else:
        records, reasons = jasmine.references()
        i = jasmine.number(op)
        reference = records[i]["feedback"]["stdout"]
        original = [reference[a:b] for a, b in positions(reference)]
    check(not view["stdout_truncated"] and len(spans) == len(original), "different PDF.js build log")
    if proof == NEGATIVE:
        # The six assertion stacks either all include the Node scheduling
        # frame or all omit it. Only the grep offset of the summary moves.
        text = text.replace("\n335:1128 specs, 1 failure, 56 pending specs\n",
                            "\n329:1128 specs, 1 failure, 56 pending specs\n", 1)
    elif not original and proof in RECORDS:
        text = pending_names(text)
    for (start, end), token in reversed(list(zip(spans, original))):
        text = text[:start] + token + text[end:]
    if proof not in RECORDS:
        failed = jasmine.failures(records[78]["feedback"]["stdout"].split("\n"))
        jasmine.compare(i, text.split("\n"), reference.split("\n"), reasons, failed)
        text = reference
    result = dict(view, stdout=text)
    check(identity(result) == proof, "changed PDF.js build output")
    return result
