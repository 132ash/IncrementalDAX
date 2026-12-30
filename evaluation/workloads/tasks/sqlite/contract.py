from evaluation.workloads.tasks.sqlite.reference import _SOURCE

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
