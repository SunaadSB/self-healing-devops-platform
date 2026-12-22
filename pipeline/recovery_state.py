"""Persist pipeline recovery claims before a Kubernetes operation begins."""

import sqlite3
from contextlib import closing


class RecoveryState:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS recovery_claims "
                "(service TEXT PRIMARY KEY, recommendation REAL, started REAL, status TEXT)"
            )

    def claim(self, service, recommendation, now, cooldown_seconds):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT recommendation, started, status FROM recovery_claims WHERE service = ?",
                (service,),
            ).fetchone()
            if existing:
                previous, started, status = existing
                if status == "pending":
                    return "action_outcome_unknown"
                if recommendation <= previous or now - started < cooldown_seconds:
                    return "already_processed_or_in_cooldown"
            connection.execute(
                "INSERT INTO recovery_claims VALUES (?, ?, ?, 'pending') "
                "ON CONFLICT(service) DO UPDATE SET recommendation = excluded.recommendation, "
                "started = excluded.started, status = excluded.status",
                (service, recommendation, now),
            )
        return None

    def complete(self, service, recommendation, status):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "UPDATE recovery_claims SET status = ? WHERE service = ? AND recommendation = ?",
                (status, service, recommendation),
            )
