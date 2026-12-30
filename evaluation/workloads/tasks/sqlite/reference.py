"""Offline SQLite_494, BIRD-CRITIC-1.0-SQLite revision af2b1c3e2f8b3480e5569212198761c770df06d0.

Adapt the keyed rating repair and full Player_Attributes oracle from
4285065a^:evaluation/workloads/tasks/SQLite_494 to a compact deployment.
The seasonal reports are a downstream workload added for this experiment.
"""

import shlex

_SOURCE = """import sqlite3, json
from pathlib import Path
template = 'file:/opt/db/european_football_2_template.sqlite?immutable=1'
"""
_OPEN = _SOURCE + """db = sqlite3.connect('file:football.sqlite?mode=rw', uri=True)
updates = [(11, 505942, '2016-02-18 00:00:00'), (20, 155782, '2015-10-16 00:00:00')]
"""


def _python(code):
    return "python3 -c " + shlex.quote(code)


def setup():
    # Deploy the live rows and indexes. VACUUM drops the template's free pages.
    return _python(_SOURCE + """assert not Path('football.sqlite').exists()
source = sqlite3.connect(template, uri=True)
source.execute("VACUUM INTO 'football.sqlite'")
source.close()
db = sqlite3.connect('football.sqlite')
assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
print(db.execute('SELECT count(*) FROM Player_Attributes').fetchone()[0])
db.close()
""")


def refine():
    return _python(_OPEN + """for rating, player, date in updates:
    rows = db.execute('SELECT id, overall_rating FROM Player_Attributes WHERE player_api_id=? AND date=?',
                      (player, date)).fetchall()
    assert len(rows) == 1
    print(rows[0][0], rows[0][1], rating)
""")


# For each competition season compare all recorded ratings (July through June)
# with the ratings of actual starters on match day. Keep integer numerators
# and denominators. Count logged XML entries, which have incomplete coverage.
_REPORT = r"""
import re
from bisect import bisect_right
from collections import defaultdict
history = defaultdict(list)
observations = defaultdict(list)
for player, date, row_id, rating in db.execute('''SELECT player_api_id, date, id, overall_rating
FROM Player_Attributes WHERE overall_rating IS NOT NULL ORDER BY date, id'''):
    history[player].append((date, row_id, rating))
    year = int(date[:4]) - (date[5:7] < '07')
    observations[f'{year}/{year+1}'].append(rating)

players = [f'{side}_player_{n}' for side in ('home', 'away') for n in range(1, 12)]
events = 'goal shoton shotoff foulcommit card cross corner possession'.split()
entry = re.compile(r'<value>\s*<')
query = 'SELECT season, date, ' + ', '.join(players + events) + ' FROM "Match"'
seasons = {}
for season, date, *data in db.execute(query):
    if season not in seasons:
        ratings = observations[season]
        seasons[season] = dict(matches=0, observations=len(ratings), rating_sum=sum(ratings),
                               starts=0, rated_starts=0, starter_rating_sum=0,
                               logged=dict.fromkeys(events, 0))
    report = seasons[season]
    report['matches'] += 1
    for player in data[:22]:
        if player is None:
            continue
        report['starts'] += 1
        records = history[player]
        pos = bisect_right(records, (date, float('inf')))
        if pos:
            report['rated_starts'] += 1
            report['starter_rating_sum'] += records[pos-1][2]
    for event, xml in zip(events, data[22:]):
        if xml:
            # In this export event records contain child tags. The numeric
            # <value> elements inside <coordinates> are not further events.
            report['logged'][event] += len(entry.findall(xml))
Path('seasons.json').write_text(json.dumps(seasons, sort_keys=True))
db.close()
"""


def solve(index):
    # The last two hypotheses reproduce a scalar assignment and an incomplete key.
    repair = (
        "db.executemany('UPDATE Player_Attributes SET overall_rating=? WHERE player_api_id=? AND date=?', updates)",
        """db.execute('''WITH patch(rating, player, stamp) AS (VALUES (?,?,?), (?,?,?))
UPDATE Player_Attributes AS a SET overall_rating=p.rating FROM patch AS p
WHERE a.player_api_id=p.player AND a.date=p.stamp''', updates[0] + updates[1])""",
        """db.execute('''UPDATE Player_Attributes SET overall_rating=?
WHERE player_api_id IN (?,?) AND date IN (?,?)''',
           (updates[-1][0], updates[0][1], updates[1][1], updates[0][2], updates[1][2]))""",
        """db.executemany('UPDATE Player_Attributes SET overall_rating=? WHERE player_api_id=?',
               [(rating, player) for rating, player, date in updates])""",
    )[index]
    return _python(_OPEN + repair + """
db.commit()
print(db.total_changes)
""" + _REPORT)


def score():
    return _python(_OPEN + """checks = [(1, 11), (11, 20), (2, 67)]
print(sum(db.execute('SELECT overall_rating FROM Player_Attributes WHERE id=?', (i,)).fetchone() == (r,)
          for i, r in checks))
""")


def finish(index):
    # Two independent exports of the change log, ordered by stable primary key.
    report = (
        """changes = db.execute('''SELECT a.id, b.overall_rating, a.overall_rating
FROM main.Player_Attributes a JOIN original.Player_Attributes b USING(id)
WHERE a.overall_rating IS NOT b.overall_rating ORDER BY a.id''').fetchall()""",
        """query = 'SELECT id, overall_rating FROM {}.Player_Attributes ORDER BY id'
before = dict(db.execute(query.format('original')))
changes = [(i, before[i], r) for i, r in db.execute(query.format('main')) if before[i] != r]""",
    )[index]
    return _python(_OPEN + """db.execute('ATTACH DATABASE ? AS original', (template,))
""" + report + """
Path('changes.json').write_text(json.dumps(changes))
print(len(changes))
""")


def artifact():
    # Logical digest is independent of SQLite page allocation and WAL checkpoints.
    return _python(_OPEN + """from hashlib import sha256
digest = sha256()
for row in db.execute('SELECT id, overall_rating FROM Player_Attributes ORDER BY id'):
    digest.update((json.dumps(row) + chr(10)).encode())
digest.update(Path('seasons.json').read_bytes())
if Path('changes.json').exists():
    digest.update(Path('changes.json').read_bytes())
print(digest.hexdigest())
""")


def verify():
    # Independent oracle on the immutable fixture with rows 1 and 11 corrected
    # to 11 and 20. Group ratings by July boundaries, look up starters by
    # reverse scan of (date, id), parse XML with ElementTree.findall('value').
    return _python(_OPEN + """from itertools import zip_longest
from hashlib import sha256
source = sqlite3.connect(template, uri=True)
schema = "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
assert db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
assert db.execute('PRAGMA page_size').fetchone() == (1024,)
assert db.execute(schema).fetchall() == source.execute(schema).fetchall()
query = 'SELECT * FROM Player_Attributes ORDER BY id'
original = source.execute(query)
cols = [col[0] for col in original.description]
player, date, rating = map(cols.index, ('player_api_id', 'date', 'overall_rating'))
expected = {(p,d): r for r,p,d in updates}
count = 0
valid = True
for old, new in zip_longest(original, db.execute(query)):
    if old is None or new is None:
        valid = False
        break
    count += 1
    key = old[player], old[date]
    if key in expected:
        old = old[:rating] + (expected.pop(key),) + old[rating+1:]
    valid &= old == new
report = Path('seasons.json')
valid &= report.is_file() and sha256(report.read_bytes()).hexdigest() == (
    '40f2095103c48b9783677925c8470ec42877530518a571502bad5f687e02be75')
if Path('changes.json').exists():
    valid &= json.loads(Path('changes.json').read_text()) == [[1, 67, 11], [11, 73, 20]]
print(count)
raise SystemExit(0 if valid and not expected and count == 183978 else 1)
""")
