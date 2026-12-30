"""Forecast match outcomes from prior-season lineups on the SQLite_494 input.

Each two-season release contains an intact match archive and an appearance
table for the forecast. Fit on the first season and test on the following
season. Both candidates consume all released season pairs.
"""
from evaluation.workloads.tasks.sqlite.reference import _SOURCE, _python

_COUNTS = (6556, 6480, 6292, 6651)


def prepare(stage):
    return _python(_SOURCE + f"stage, count = {stage}, {_COUNTS[stage]}\n" + """
year = 2008 + 2 * stage
train, test = [f'{n}/{n+1}' for n in (year, year+1)]
name = f'league-{stage}.sqlite'
assert not Path(name).exists()
db = sqlite3.connect(name, uri=True)
db.execute('ATTACH DATABASE ? AS src', (template,))
db.execute('CREATE TABLE archive AS SELECT * FROM src."Match" WHERE season IN (?, ?)', (train, test))
assert db.execute('SELECT count(*) FROM archive').fetchone()[0] == count
db.execute('CREATE TABLE starts(test INTEGER, game INTEGER, player INTEGER, side INTEGER, margin INTEGER)')
columns = [f'{s}_player_{n}' for s in ('home', 'away') for n in range(1, 12)]
rows = db.execute('SELECT season, id, home_team_goal-away_team_goal, ' + ','.join(columns) + ' FROM archive')
def appearances():
    for season, game, margin, *players in rows:
        for index, player in enumerate(players):
            if player is not None:
                yield season == test, game, player, 1 if index < 11 else -1, margin
db.executemany('INSERT INTO starts VALUES (?,?,?,?,?)', appearances())
db.commit()
print(train, test, count, db.total_changes)
db.close()
""")


def _open(stage, i):
    return _SOURCE + f"stage, candidate = {stage}, {i}\n" + """
previous = Path(f'prior-{stage-1}.txt')
if previous.exists():
    prior = max(1, int(previous.read_text()) + (-2, 2)[candidate])
else:
    prior = (2, 12)[candidate]
def connect(n):
    return sqlite3.connect(f'file:league-{n}.sqlite?immutable=1', uri=True)
"""


def solve(stage, i):
    # The prior represents pseudo-starts with a goal difference of zero.
    # Both teams' known starters vote. A difference of less than half a
    # goal per eleven starters is called a draw. Units are milligoals.
    return _python(_open(stage, i) + """
report = []
for n in range(stage + 1):
    db = connect(n)
    rows = db.execute('''
        WITH form AS (
            SELECT player, 1000 * sum(side * margin) / (count(*) + ?) AS rating
            FROM starts WHERE NOT test GROUP BY player
        )
        SELECT game, margin, sum(side * coalesce(rating, 0))
        FROM starts LEFT JOIN form USING(player) WHERE test GROUP BY game ORDER BY game
    ''', (prior,))
    for game, margin, forecast in rows:
        label = (forecast >= 5500) - (forecast <= -5500)
        report.append([game, label, (margin > 0) - (margin < 0)])
    db.close()
Path('forecast.json').write_text(json.dumps([prior, report]))
print(prior, len(report))
""")


def score(stage, i):
    return _python(_open(stage, i) + """
value, report = json.loads(Path('forecast.json').read_text())
assert prior == value
Path(f'prior-{stage}.txt').write_text(str(prior))
print(sum(a == b for _, a, b in report))
""")


def artifact():
    return _python("""from pathlib import Path
from hashlib import sha256
print(sha256(Path('forecast.json').read_bytes()).hexdigest())
""")


def verify(stage, i):
    # Independently refit per-player ratings and recompute every prediction.
    return _python(_open(stage, i) + """
from collections import Counter
expected = []
for n in range(stage + 1):
    db = connect(n)
    form = {p: int(1000 * diff / (games + prior)) for p, diff, games in
            db.execute('SELECT player, sum(margin*side), count(*) FROM starts WHERE test=0 GROUP BY player')}
    estimates, actual = Counter(), {}
    for game, p, side, diff in db.execute('SELECT game, player, side, margin FROM starts WHERE test=1'):
        estimates[game] += side * form.get(p, 0)
        actual[game] = 0 if not diff else (1 if diff > 0 else -1)
    db.close()
    assert estimates
    for game in sorted(estimates):
        value = estimates[game]
        expected.append([game, 0 if abs(value) < 5500 else (1 if value > 0 else -1), actual[game]])
assert json.loads(Path('forecast.json').read_text()) == [prior, expected]
print(len(expected))
""")
