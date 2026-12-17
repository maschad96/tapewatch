"""SQLite WAL ring-buffer persistence for recent shares and options tape prints."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tapewatch.models import OptionPrint, SharePrint


class TapeStorage:
    """Lightweight SQLite store that preserves recent tape prints across restarts."""

    def __init__(self, path: Path, max_per_table: int = 1000) -> None:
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

    def save_shares(self, prints: list[SharePrint]) -> None:
        if not prints:
            return
        rows = [(p.id, p.symbol, p.timestamp.isoformat(), p.model_dump_json()) for p in prints]
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO share_prints (id, symbol, ts, payload) VALUES (?, ?, ?, ?)",
                rows,
            )
            self._conn.execute(
                """
                DELETE FROM share_prints WHERE id NOT IN (
                    SELECT id FROM share_prints ORDER BY ts DESC LIMIT ?
                )
                """,
                (self.max_per_table,),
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
            self._conn.execute(
                """
                DELETE FROM option_prints WHERE id NOT IN (
                    SELECT id FROM option_prints ORDER BY ts DESC LIMIT ?
                )
                """,
                (self.max_per_table,),
            )

    def load_shares(self, symbols: list[str] | None = None, limit: int = 300) -> list[SharePrint]:
        if symbols:
            placeholders = ",".join("?" for _ in symbols)
            cur = self._conn.execute(
                f"SELECT payload FROM share_prints WHERE symbol IN ({placeholders}) "
                "ORDER BY ts DESC LIMIT ?",
                (*symbols, limit),
            )
        else:
            cur = self._conn.execute(
                "SELECT payload FROM share_prints ORDER BY ts DESC LIMIT ?", (limit,)
            )
        out: list[SharePrint] = []
        for (payload,) in cur.fetchall():
            try:
                out.append(SharePrint.model_validate_json(payload))
            except Exception:
                continue
        return out

    def load_options(self, symbols: list[str] | None = None, limit: int = 300) -> list[OptionPrint]:
        if symbols:
            placeholders = ",".join("?" for _ in symbols)
            cur = self._conn.execute(
                f"SELECT payload FROM option_prints WHERE symbol IN ({placeholders}) "
                "ORDER BY ts DESC LIMIT ?",
                (*symbols, limit),
            )
        else:
            cur = self._conn.execute(
                "SELECT payload FROM option_prints ORDER BY ts DESC LIMIT ?", (limit,)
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
