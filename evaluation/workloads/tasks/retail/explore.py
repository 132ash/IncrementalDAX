"""Export the dbt retail warehouse and tune schema discovery on each release.

The four layers are SAP, other raw sources, operational tables, and analytics
marts. Each is an immutable NDJSON stream with a table and row-range index.
Only the leading sample of each table is available to the schema estimator.
Tail rows test the inferred non-null constraints.
"""
from evaluation.workloads.tasks.c4.reference import _command


def prepare(stage):
    return _command(f"stage = {stage}\n" + r"""
import duckdb
db = duckdb.connect('/app/database/retail.duckdb', read_only=True, config={'threads': 1})
tables = db.execute('SELECT schema_name, table_name FROM duckdb_tables() WHERE NOT internal ORDER BY 1,2').fetchall()
def release(schema):
    if schema == 'RAW_SAP':
        return 0
    if schema.startswith('RAW_'):
        return 1
    return 3 if schema == 'main' else 2

def identifier(name):
    return '"' + name.replace('"', '""') + '"'

index = []
prefix = f'catalog-{stage}'
digest = sha256()
with open(prefix+'.jsonl', 'xb') as out:
    for schema, name in tables:
        if release(schema) != stage:
            continue
        source = identifier(schema) + '.' + identifier(name)
        rows = db.execute(f'SELECT to_json(t) FROM {source} AS t ORDER BY t.rowid').fetchall()
        if not rows:
            continue
        # Reserve up to 16 unseen records for a compatibility check.
        held = min(16, len(rows) // 4)
        start = out.tell()
        for part in (rows[:len(rows)-held], rows[len(rows)-held:]):
            pos = out.tell()
            data = ''.join(row[0]+'\n' for row in part).encode()
            out.write(data)
            digest.update(data)
        index.append([source, start, len(rows)-held, pos, held])
    size = out.tell()
assert index and size
Path(prefix+'.json').write_text(json.dumps(dict(size=size, tables=index)))
print(stage, len(index), sum(row[2]+row[4] for row in index), size, digest.hexdigest())
""")


_SAMPLE = r"""
previous = Path(f'sample-{stage-1}.txt')
base = int(previous.read_text()) if previous.exists() else 40
step = 24 >> stage
limit = max(4, base + (step if choice else -step))
def tables(holdout):
    for j in range(stage+1):
        index = json.loads(Path(f'catalog-{j}.json').read_bytes())
        path = Path(f'catalog-{j}.jsonl')
        assert path.stat().st_size == index['size']
        with path.open('rb') as stream:
            for table, start, length, tail, held in index['tables']:
                stream.seek(tail if holdout else start)
                n = held if holdout else min(limit, length)
                rows = [json.loads(stream.readline()) for _ in range(n)]
                assert holdout or stream.tell() <= tail
                yield table, rows
"""


def solve(stage, i):
    return _command(f"stage, choice = {stage}, {i}\n" + _SAMPLE + """
schema = {}
cost = 0
for name, rows in tables(False):
    required = set(rows[0])
    for row in rows:
        required.difference_update(k for k, v in row.items() if v is None)
    schema[name] = sorted(required)
    cost += len(rows)
Path('constraints.json').write_text(json.dumps(dict(schema=schema, cost=cost, limit=limit)))
print(limit, len(schema), cost, sum(map(len, schema.values())))
""")


_VALIDATE = """
plan = json.loads(Path('constraints.json').read_bytes())
assert plan['limit'] == limit
violations = 0
for name, rows in tables(True):
    violations += sum(row[key] is None for row in rows for key in plan['schema'][name])
"""


def score(stage, i):
    # Prefer fewer constraint violations, then lower sampling cost.
    return _command(f"stage, choice = {stage}, {i}\n" + _SAMPLE + _VALIDATE + """
Path(f'sample-{stage}.txt').write_text(str(limit))
print(1000000000 - 100000 * violations - plan['cost'])
""")


def artifact():
    return _command("print(sha256(Path('constraints.json').read_bytes()).hexdigest())")


def verify(stage, i):
    return _command(f"stage, choice = {stage}, {i}\n" + _SAMPLE + _VALIDATE + """
count = cost = 0
for name, rows in tables(False):
    expected = sorted(key for key in rows[0] if all(row[key] is not None for row in rows))
    assert plan['schema'][name] == expected
    cost += len(rows)
    count += 1
assert count == len(plan['schema']) and cost == plan['cost']
print(count, cost, violations)
""")
