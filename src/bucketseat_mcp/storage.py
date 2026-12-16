"""Lightweight local SQLite persistence (~/.bucketseat-mcp/state.db) for budgets and audit logs."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AuditRecord:
    ts: str
    user_id: str
    role: str
    provider_id: str
    transport: str
    outcome: str
    latency_ms: int
    cost_usd: float
    url: str
    message: str | None = None


class StateStore:
    """Thread-safe SQLite store for per-user daily budget accounting and structured audit logs."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw = str(db_path) if db_path is not None else os.getenv("BUCKETSEAT_DB_PATH", "")
        if raw == ":memory:":
            self.path = ":memory:"
        else:
            p = Path(raw).expanduser() if raw else Path.home() / ".bucketseat-mcp" / "state.db"
            p.parent.mkdir(parents=True, exist_ok=True)
            self.path = str(p)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_usage (
                    day_key TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    calls INTEGER NOT NULL DEFAULT 0,
                    browser_sessions INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (day_key, scope_key)
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    transport TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    latency_ms INTEGER NOT NULL,
                    cost_usd REAL NOT NULL,
                    url TEXT NOT NULL,
                    message TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(id DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id, id DESC);
                """
            )

    def get_usage(self, day_key: str, scope_key: str) -> tuple[int, int, float]:
        row = self._conn.execute(
            "SELECT calls, browser_sessions, cost_usd FROM daily_usage WHERE day_key = ? AND scope_key = ?",
            (day_key, scope_key),
        ).fetchone()
        if row is None:
            return 0, 0, 0.0
        return int(row["calls"]), int(row["browser_sessions"]), float(row["cost_usd"])

    def add_usage(self, day_key: str, scope_key: str, *, calls: int, browser_sessions: int, cost_usd: float) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO daily_usage (day_key, scope_key, calls, browser_sessions, cost_usd)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(day_key, scope_key) DO UPDATE SET
                    calls = calls + excluded.calls,
                    browser_sessions = browser_sessions + excluded.browser_sessions,
                    cost_usd = ROUND(cost_usd + excluded.cost_usd, 6)
                """,
                (day_key, scope_key, calls, browser_sessions, cost_usd),
            )

    def append_audit(self, record: AuditRecord) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO audit_log (ts, user_id, role, provider_id, transport, outcome, latency_ms, cost_usd, url, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.ts,
                    record.user_id,
                    record.role,
                    record.provider_id,
                    record.transport,
                    record.outcome,
                    record.latency_ms,
                    record.cost_usd,
                    record.url,
                    record.message,
                ),
            )

    def list_audit(self, *, limit: int = 25, user_id: str | None = None) -> list[dict]:
        lim = max(1, min(100, int(limit)))
        if user_id is not None:
            rows = self._conn.execute(
                "SELECT ts, user_id, role, provider_id, transport, outcome, latency_ms, cost_usd, url, message "
                "FROM audit_log WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, lim),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT ts, user_id, role, provider_id, transport, outcome, latency_ms, cost_usd, url, message "
                "FROM audit_log ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [
            {
                "ts": r["ts"],
                "userId": r["user_id"],
                "role": r["role"],
                "providerId": r["provider_id"],
                "transport": r["transport"],
                "outcome": r["outcome"],
                "latencyMs": r["latency_ms"],
                "costUsd": r["cost_usd"],
                "url": r["url"],
                "message": r["message"],
            }
            for r in rows
        ]

    def close(self) -> None:
        self._conn.close()
