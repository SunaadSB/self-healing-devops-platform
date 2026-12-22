"""Durable local service records for one worker per service."""

import json
import sqlite3
from collections.abc import MutableMapping
from contextlib import closing


class SQLiteRecords(MutableMapping):
    def __init__(self, path, *, ephemeral_processing=False):
        self.path = path
        self.ephemeral_processing = ephemeral_processing
        self.pending = {}
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS records (key TEXT PRIMARY KEY, data TEXT NOT NULL)"
            )

    def __getitem__(self, key):
        if key in self.pending:
            return self.pending[key]
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute("SELECT data FROM records WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        return json.loads(row[0])

    def __setitem__(self, key, value):
        if self.ephemeral_processing and value.get("status") == "processing":
            self.pending[key] = value
            return
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "INSERT INTO records (key, data) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET data = excluded.data",
                (key, json.dumps(value)),
            )
        self.pending.pop(key, None)

    def __delitem__(self, key):
        if key in self.pending:
            del self.pending[key]
            return
        with closing(sqlite3.connect(self.path)) as connection, connection:
            cursor = connection.execute("DELETE FROM records WHERE key = ?", (key,))
            if not cursor.rowcount:
                raise KeyError(key)

    def __iter__(self):
        with closing(sqlite3.connect(self.path)) as connection:
            keys = {key for (key,) in connection.execute("SELECT key FROM records")}
        return iter(keys | self.pending.keys())

    def __len__(self):
        return sum(1 for _ in self)
