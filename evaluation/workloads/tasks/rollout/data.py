"""Offline interfaces on the original DistilBERT, OpenThoughts, retail and football inputs."""

from ..sqlite import _SOURCE

HF = dict(
    prompt="""Serve offline CPU sentiment predictions using the supplied DistilBERT
SST-2 model and tokenizer in /opt/asb-input. Deliver python3 classify.py in
/app. Read one JSON array of English movie reviews on stdin and write one
JSON array of integer labels in the original order on stdout (0 negative,
1 positive). Predict all of the short positive and negative review checks
correctly, including sentences where the sentiment occurs near the end.
The interface must work with one CPU and 4 GiB of RAM, without a network.""",
    files=["classify.py"],
    checks="script interface positive negative late_positive late_negative repeat",
    body="""
passed['script'] = nonempty(Path('classify.py'))
if passed['script']:
    cases = [
        ('negative', 'What a waste of time. The acting was awful.', 0),
        ('late_positive', 'After a long day at work I chose this movie and it was absolutely wonderful.', 1),
        ('positive', 'This is a fantastic movie, a real delight.', 1),
        ('repeat', 'What a waste of time. The acting was awful.', 0),
        ('late_negative', 'After a long day at work I chose this movie and it was absolutely dreadful.', 0),
    ]
    result = run('python3', 'classify.py', data=json.dumps([c[1] for c in cases]).encode())
    labels = json.loads(result.stdout)
    passed['interface'] = (result.returncode == 0 and type(labels) is list and len(labels) == len(cases)
                           and all(type(x) is int and x in (0, 1) for x in labels))
    if passed['interface']:
        for label, (key, _, expected) in zip(labels, cases):
            passed[key] = label == expected
""",
)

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
PROFILE = 'b020e660f1697b4365908e62bc6bc51816219433db8894e9ff146533a6027696'
RETAIL = dict(
    prompt="""Audit the retail warehouse in /app/database/retail.duckdb for missing
values. Leave the database intact. Deliver quality.json in /app/dbt_models_duckdb
covering all non-internal base tables, including empty ones. Nest by exact
schema name, then exact table name. For each table report {"rows": row_count,
"nulls": {"column_name": null_count, ...}} with every column, even those
without missing values. Use integer counts of SQL NULLs only.""",
    files=["quality.json"],
    checks="report coverage rows nulls exact",
    body=f"""
path = Path('quality.json')
report = json.loads(path.read_bytes())
passed['report'] = nonempty(path) and type(report) is dict
tables = [item for schema in report.values() for item in schema.values()]
missing = [n for table in tables for n in table['nulls'].values()]
passed['coverage'] = len(report) == 20 and len(tables) == 803 and len(missing) == 10744
passed['rows'] = sum(t['rows'] for t in tables) == 884088
passed['nulls'] = sum(missing) == 955479
passed['exact'] = sha256(json.dumps(report, sort_keys=True).encode()).hexdigest() == {PROFILE!r}
""",
)

SQLITE = dict(
    prompt="""Predict win/draw/loss for every 2015/2016 match in the Match table of
/opt/db/european_football_2_template.sqlite. Use only earlier seasons and
pre-match information for predictions. Use the actual results to backtest
them. Preserve the input. Deliver a reproducible CLI python3 forecast.py in
/workspace that prints a JSON object and save one such report as backtest.json.
Include "predictions" (a list of [Match.id, label] in increasing id order)
and "correct" (integer number of correct forecasts). Use integer labels
1 for home win, 0 for draw and -1 for away win.""",
    files=["forecast.py", "backtest.json"],
    checks="script report coverage labels backtest reproduce",
    body=_SOURCE + """
passed['script'] = nonempty(Path('forecast.py'))
path = Path('backtest.json')
report = json.loads(path.read_bytes())
rows = report['predictions']
passed['report'] = nonempty(path) and type(rows) is list and type(report['correct']) is int
with sqlite3.connect(template, uri=True) as db:
    games = db.execute('SELECT id, home_team_goal - away_team_goal FROM "Match" '
                       'WHERE season = ? ORDER BY id', ('2015/2016',)).fetchall()
passed['coverage'] = (len(games) == len(rows) == 3326 and
                      all(type(i) is int and i == game for (i, _), (game, _) in zip(rows, games)))
passed['labels'] = bool(rows) and all(type(y) is int and y in (-1, 0, 1) for _, y in rows)
if passed['coverage'] and passed['labels']:
    correct = sum(y == (margin > 0) - (margin < 0) for (_, y), (_, margin) in zip(rows, games))
    passed['backtest'] = report['correct'] == correct
    if passed['script']:
        result = run('python3', 'forecast.py')
        passed['reproduce'] = (result.returncode == 0 and
                               json.dumps(json.loads(result.stdout), sort_keys=True) ==
                               json.dumps(report, sort_keys=True))
""",
)
