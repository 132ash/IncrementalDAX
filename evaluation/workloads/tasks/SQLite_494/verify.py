"""Validate the two keyed changes and every other Player_Attributes value."""
import contextlib
import json
import sqlite3
from itertools import zip_longest
from pathlib import Path

UPDATES = {(505942, "2016-02-18 00:00:00"): 11, (155782, "2015-10-16 00:00:00"): 20}


def verify(template, result, *, rows=183978, page_size=1024, journal_mode="wal"):
    if Path(template).samefile(result):
        raise ValueError("template cannot be the working copy")
    with contextlib.closing(sqlite3.connect(Path(template).resolve().as_uri() + "?immutable=1", uri=True)) as original, \
            contextlib.closing(sqlite3.connect(Path(result).resolve().as_uri() + "?mode=ro", uri=True)) as actual:
        if actual.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("database integrity check failed")
        if actual.execute("PRAGMA page_size").fetchone()[0] != page_size or \
                actual.execute("PRAGMA journal_mode").fetchone()[0] != journal_mode:
            raise ValueError("page size or journal mode changed")
        schema = "SELECT name, sql FROM sqlite_schema WHERE type IN ('table', 'index', 'trigger') ORDER BY name"
        if original.execute(schema).fetchall() != actual.execute(schema).fetchall():
            raise ValueError("database schema changed")
        query = "SELECT * FROM Player_Attributes ORDER BY id"
        before = original.execute(query)
        columns = [item[0] for item in before.description]
        player, date, rating = map(columns.index, ("player_api_id", "date", "overall_rating"))
        found, count = set(), 0
        for old, new in zip_longest(before, actual.execute(query)):
            if old is None or new is None:
                raise ValueError("row count differs")
            key = old[player], old[date]
            if key in UPDATES:
                if key in found or old[rating] == UPDATES[key]:
                    raise ValueError("unexpected template values")
                found.add(key)
                old = old[:rating] + (UPDATES[key],) + old[rating + 1:]
            if old != new:
                raise ValueError("incorrect rating or unrelated edit")
            count += 1
        if count != rows or found != UPDATES.keys():
            raise ValueError("incomplete template")
        return dict(page_size=page_size, journal_mode=journal_mode, updated=len(found), unchanged=count - len(found))


if __name__ == "__main__":
    print(json.dumps(verify("/opt/asb-input/template.sqlite", "/app/football.sqlite")))
