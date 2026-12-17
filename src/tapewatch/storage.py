"""SQLite WAL persistence for full current trading day shares and options tape prints."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from tapewatch.models import ET, OptionPrint, SharePrint


class TapeStorage:
    """SQLite store preserving all current trading day prints per symbol across restarts."""

    def __init__(self, path: Path, max_per_table: int = 200_000) -> None:
        self.path = path
        self.max_per_table = max_per_table
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._migrate()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                version INTEGER PRIMARY KEY
            );
            INSERT OR IGNORE INTO schema_meta (version) VALUES (1);

            CREATE TABLE IF NOT EXISTS share_prints (
                id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                ts TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_share_ts ON share_prints (ts DESC);
            CREATE INDEX IF NOT EXISTS idx_share_sym ON share_prints (symbol, ts DESC);

            CREATE TABLE IF NOT EXISTS option_prints (
                id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                ts TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_opt_ts ON option_prints (ts DESC);
            CREATE INDEX IF NOT EXISTS idx_opt_sym ON option_prints (symbol, ts DESC);
            """
        )
        self._conn.commit()

    def prune_older_than(self, keep_days: int = 3) -> None:
        """Delete stale prints older than ``keep_days`` days without touching today's tape."""
        cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat()
        with self._conn:
            self._conn.execute("DELETE FROM share_prints WHERE ts < ?", (cutoff,))
            self._conn.execute("DELETE FROM option_prints WHERE ts < ?", (cutoff,))

    def save_shares(self, prints: list[SharePrint]) -> None:
        if not prints:
            return
        rows = [(p.id, p.symbol, p.timestamp.isoformat(), p.model_dump_json()) for p in prints]
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO share_prints (id, symbol, ts, payload) VALUES (?, ?, ?, ?)",
                rows,
            )

    def save_options(self, prints: list[OptionPrint]) -> None:
        if not prints:
            return
        rows = [(p.id, p.symbol, p.timestamp.isoformat(), p.model_dump_json()) for p in prints]
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO option_prints (id, symbol, ts, payload) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def load_shares(
        self,
        symbols: list[str] | None = None,
        limit: int = 50_000,
        since_day: date | None = None,
    ) -> list[SharePrint]:
        clauses: list[str] = []
        params: list[object] = []
        if symbols:
            placeholders = ",".join("?" for _ in symbols)
            clauses.append(f"symbol IN ({placeholders})")
            params.extend(symbols)
        if since_day is not None:
            start_utc = datetime.combine(since_day, time.min, tzinfo=ET).astimezone(UTC).isoformat()
            clauses.append("ts >= ?")
            params.append(start_utc)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(limit)
        cur = self._conn.execute(
            f"SELECT payload FROM share_prints {where}ORDER BY ts DESC LIMIT ?",
            tuple(params),
        )
        out: list[SharePrint] = []
        for (payload,) in cur.fetchall():
            try:
                out.append(SharePrint.model_validate_json(payload))
            except Exception:
                continue
        return out

    def load_options(
        self,
        symbols: list[str] | None = None,
        limit: int = 50_000,
        since_day: date | None = None,
    ) -> list[OptionPrint]:
        clauses: list[str] = []
        params: list[object] = []
        if symbols:
            placeholders = ",".join("?" for _ in symbols)
            clauses.append(f"symbol IN ({placeholders})")
            params.extend(symbols)
        if since_day is not None:
            start_utc = datetime.combine(since_day, time.min, tzinfo=ET).astimezone(UTC).isoformat()
            clauses.append("ts >= ?")
            params.append(start_utc)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(limit)
        cur = self._conn.execute(
            f"SELECT payload FROM option_prints {where}ORDER BY ts DESC LIMIT ?",
            tuple(params),
        )
        out: list[OptionPrint] = []
        for (payload,) in cur.fetchall():
            try:
                out.append(OptionPrint.model_validate_json(payload))
            except Exception:
                continue
        return out

    def purge_symbol(self, symbol: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM share_prints WHERE symbol = ?", (symbol,))
            self._conn.execute("DELETE FROM option_prints WHERE symbol = ?", (symbol,))

    def close(self) -> None:
        self._conn.close()
