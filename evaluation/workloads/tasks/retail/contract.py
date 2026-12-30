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
