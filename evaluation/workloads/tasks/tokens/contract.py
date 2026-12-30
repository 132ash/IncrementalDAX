# Independently enumerated on the pinned Parquet file; no sample text is published.
PROBES = [
    ([0, 0, 16], []), ([3, 0, 16], []), ([4, 0, 16], []),
    ([9, 0, 16], [194]), ([10, 0, 16], [481, 721]),
    ([11, 0, 16], [11, 177, 563, 585, 677, 827, 854]), ([13, 17, 24], [13]),
    ([14, 0, 16], [184, 255, 444, 515, 588, 739]), ([19, 0, 16], [110]),
    ([20, 0, 16], [892]), ([22, 17, 24], [22]),
    ([23, 825, 16], [109, 134, 264, 318, 810]), ([24, 945, 16], [24]),
    ([44, 17, 24], [44, 135, 272, 287, 513]),
    ([115, 359, 12], [232, 942]), ([122, 25, 12], [122]),
]

TOKENS = dict(
    prompt=r"""Implement reproducible literal overlap search over the 1,000 rows in
/opt/offline-cache/train-00000-of-00001.parquet. Offline wheels are under
/opt/offline-cache/wheels. Deliver python3 search.py in /app. Read a JSON
array of queries [row,start,length] on stdin. Extract that valid non-empty
range of UTF-8 bytes from the row's ground_truth_solution. Find every row
whose UTF-8 text deepseek_reasoning + "\n" + deepseek_solution contains this
exact byte string. Print one JSON array of sorted lists of distinct matching
row numbers, in query order. Use zero-based file order and byte offsets.
Return [] for a miss. Avoid both false positives and missed matches.""",
    files=["search.py"],
    checks="script interface " + " ".join(f"query{i}" for i in range(len(PROBES))),
    body=f"""
passed['script'] = nonempty(Path('search.py'))
if passed['script']:
    probes = {PROBES!r}
    result = run('python3', 'search.py', data=json.dumps([q for q, _ in probes]).encode())
    rows = json.loads(result.stdout)
    passed['interface'] = result.returncode == 0 and type(rows) is list and len(rows) == len(probes)
    if passed['interface']:
        for i, (matches, (_, expected)) in enumerate(zip(rows, probes)):
            passed['query' + str(i)] = (matches == expected and all(type(x) is int for x in matches))
""",
)

# Exact canonical digest computed with a read-only DuckDB connection. This keeps the
# independent grader from rescanning the warehouse in every scoring round.
