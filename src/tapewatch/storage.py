"""SQLite WAL storage, session reads, and cumulative volume reconciliation."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from pydantic import ValidationError

from tapewatch.models import ET, OptionPrint, SharePrint
from tapewatch.replay import Entry, Event, RecordingRef


def _day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, tzinfo=ET)
    end = start + timedelta(days=1)
    return start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()


class TapeStorage:
    """Local tape recordings shared by live capture, drilldown and replay."""

    def __init__(self, path: Path, max_per_table: int = 200_000) -> None:
        self.path = path
        self.max_per_table = max_per_table
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA wal_autocheckpoint=1000;")
        self._conn.execute("PRAGMA journal_size_limit=33554432;")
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

    def prune_older_than(self, keep_days: int = 2) -> None:
        """Delete stale prints older than ``keep_days`` days and checkpoint WAL cleanly."""
        cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat()
        with self._conn:
            self._conn.execute("DELETE FROM share_prints WHERE ts < ?", (cutoff,))
            self._conn.execute("DELETE FROM option_prints WHERE ts < ?", (cutoff,))
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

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

    def load_recent_per_symbol(
        self,
        table: str,
        symbols: list[str],
        *,
        per_symbol: int = 2000,
        since_day: date | None = None,
    ) -> list[str]:
        """Load up to ``per_symbol`` most recent payloads for EVERY symbol fairly."""
        if not symbols or table not in ("share_prints", "option_prints"):
            return []
        placeholders = ",".join("?" for _ in symbols)
        params: list[object] = list(symbols)
        since_clause = ""
        if since_day is not None:
            start_utc = datetime.combine(since_day, time.min, tzinfo=ET).astimezone(UTC).isoformat()
            since_clause = " AND ts >= ?"
            params.append(start_utc)
        params.append(per_symbol)
        cur = self._conn.execute(
            f"""
            SELECT payload FROM (
                SELECT payload, ts,
                       ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY ts DESC) AS rn
                FROM {table}
                WHERE symbol IN ({placeholders}){since_clause}
            )
            WHERE rn <= ?
            ORDER BY ts DESC
            """,
            tuple(params),
        )
        return [row[0] for row in cur.fetchall()]

    def load_shares_per_symbol(
        self,
        symbols: list[str],
        *,
        per_symbol: int = 2000,
        since_day: date | None = None,
    ) -> list[SharePrint]:
        raw = self.load_recent_per_symbol(
            "share_prints", symbols, per_symbol=per_symbol, since_day=since_day
        )
        out: list[SharePrint] = []
        for payload in raw:
            try:
                out.append(SharePrint.model_validate_json(payload))
            except Exception:
                continue
        return out

    def load_options_per_symbol(
        self,
        symbols: list[str],
        *,
        per_symbol: int = 2000,
        since_day: date | None = None,
    ) -> list[OptionPrint]:
        raw = self.load_recent_per_symbol(
            "option_prints", symbols, per_symbol=per_symbol, since_day=since_day
        )
        out: list[OptionPrint] = []
        for payload in raw:
            try:
                out.append(OptionPrint.model_validate_json(payload))
            except Exception:
                continue
        return out

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        # In-memory stores have no second connection. File-backed readers can
        # use independent snapshots without taking ownership of the writer.
        if str(self.path) == ":memory:":
            yield self._conn
        else:
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                yield reader

    def recorded_days(self, symbols: list[str]) -> list[date]:
        """Distinct Eastern sessions, including overnight UTC rows and DST transitions."""
        if not symbols:
            return []
        placeholders = ",".join("?" for _ in symbols)
        days: set[date] = set()
        with self._reader() as reader:
            for table in ("share_prints", "option_prints"):
                rows = reader.execute(
                    f"SELECT DISTINCT substr(ts, 1, 13) FROM {table} "
                    f"WHERE symbol IN ({placeholders})",
                    symbols,
                )
                for (hour,) in rows:
                    days.add(datetime.fromisoformat(hour).replace(tzinfo=UTC).astimezone(ET).date())
        return sorted(days, reverse=True)

    def latest_observations(
        self, symbols: list[str], now: datetime, minutes: int
    ) -> list[OptionPrint]:
        """Only decode the window needed by the scanner, including the last close."""
        if not symbols:
            return []
        placeholders = ",".join("?" for _ in symbols)
        where = (
            f"symbol IN ({placeholders}) AND ts <= ? "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$.activity') END "
            "IN ('EXEC', 'EST')"
        )
        params = [*symbols, now.astimezone(UTC).isoformat()]
        with self._reader() as reader:
            latest = reader.execute(
                f"SELECT ts FROM option_prints WHERE {where} ORDER BY ts DESC LIMIT 1", params
            ).fetchone()
            if not latest:
                return []
            start = datetime.fromisoformat(latest[0]) - timedelta(minutes=minutes)
            result: list[OptionPrint] = []
            for (payload,) in reader.execute(
                f"SELECT payload FROM option_prints WHERE {where} AND ts > ?",
                [*params, start.isoformat()],
            ):
                try:
                    result.append(OptionPrint.model_validate_json(payload))
                except ValidationError:
                    continue
        return result

    def replay_index(self, symbols: list[str], day: date, pending: Sequence[Event]) -> list[Entry]:
        """Load timestamps and keys only, merging queued events into the same timeline."""
        if not symbols:
            return []
        local = {
            (isinstance(p, OptionPrint), p.id): p
            for p in pending
            if p.symbol in symbols and p.timestamp.astimezone(ET).date() == day
        }
        entries: list[Entry] = list(local.values())
        placeholders = ",".join("?" for _ in symbols)
        with self._reader() as reader:
            for table, option in (("share_prints", False), ("option_prints", True)):
                rows = reader.execute(
                    f"SELECT id, ts FROM {table} WHERE symbol IN ({placeholders}) "
                    "AND ts >= ? AND ts < ?",
                    [*symbols, *_day_bounds(day)],
                )
                for key, ts in rows:
                    if (option, key) not in local:
                        entries.append(RecordingRef(key, datetime.fromisoformat(ts), option))
        return entries

    def replay_page(self, entries: Sequence[Entry]) -> list[Event]:
        """Hydrate one visible slice and keep simultaneous rows in timeline order."""
        loaded: dict[tuple[bool, str], Event] = {}
        with self._reader() as reader:
            for table, option in (("share_prints", False), ("option_prints", True)):
                keys = [e.id for e in entries if isinstance(e, RecordingRef) and e.option == option]
                if not keys:
                    continue
                placeholders = ",".join("?" for _ in keys)
                rows = reader.execute(
                    f"SELECT id, payload FROM {table} WHERE id IN ({placeholders})", keys
                )
                for key, payload in rows:
                    try:
                        loaded[option, key] = (
                            OptionPrint.model_validate_json(payload)
                            if option
                            else SharePrint.model_validate_json(payload)
                        )
                    except ValidationError:
                        continue
        page: list[Event] = []
        for e in entries:
            event = loaded.get((e.option, e.id)) if isinstance(e, RecordingRef) else e
            if event is not None:
                page.append(event)
        return page

    def recording(
        self,
        symbols: list[str],
        day: date | None = None,
        *,
        contract: str | None = None,
        options_only: bool = False,
        interval: tuple[datetime, datetime] | None = None,
    ) -> tuple[list[SharePrint], list[OptionPrint]]:
        """Read an ET day, a bounded interval or the history of one exact contract."""
        if not symbols or (day is None and not contract and not interval):
            return [], []
        placeholders = ",".join("?" for _ in symbols)
        where = f"WHERE symbol IN ({placeholders})"
        params: list[object] = list(symbols)
        if day is not None:
            where += " AND ts >= ? AND ts < ?"
            params.extend(_day_bounds(day))
        if interval is not None:
            where += " AND ts >= ? AND ts < ?"
            params.extend(t.astimezone(UTC).isoformat() for t in interval)
        shares: list[SharePrint] = []
        options: list[OptionPrint] = []
        with self._reader() as reader:
            if not options_only and not contract:
                for (payload,) in reader.execute(
                    f"SELECT payload FROM share_prints {where}", params
                ):
                    try:
                        shares.append(SharePrint.model_validate_json(payload))
                    except ValidationError:
                        continue
            if contract:
                where += (
                    " AND CASE WHEN json_valid(payload) THEN "
                    "json_extract(payload, '$.contract_symbol') END = ?"
                )
                params.append(contract)
            for (payload,) in reader.execute(f"SELECT payload FROM option_prints {where}", params):
                try:
                    options.append(OptionPrint.model_validate_json(payload))
                except ValidationError:
                    continue
        return shares, options

    def volume_baselines(self, symbols: list[str], day: date) -> dict[str, int]:
        """Include active contracts outside the bounded UI cache on restart."""
        if not symbols:
            return {}
        params = [*symbols, *_day_bounds(day)]
        placeholders = ",".join("?" for _ in symbols)
        with self._reader() as reader:
            result = reader.execute(
                "SELECT json_extract(payload, '$.contract_symbol'), "
                "max(json_extract(payload, '$.volume')) FROM option_prints "
                f"WHERE symbol IN ({placeholders}) AND ts >= ? AND ts < ? "
                "AND json_valid(payload) GROUP BY 1",
                params,
            )
            return {key: vol for key, vol in result if key and isinstance(vol, int)}

    def reconcile_prior(
        self, snapshots: list[OptionPrint]
    ) -> tuple[list[OptionPrint], list[OptionPrint]]:
        """Return existing context and only the unrecorded part of a prior session total."""
        cached: list[OptionPrint] = []
        gaps: list[OptionPrint] = []
        groups: dict[tuple[str, date], dict[str, OptionPrint]] = {}
        for op in snapshots:
            key = op.symbol, op.timestamp.astimezone(ET).date()
            groups.setdefault(key, {})[op.contract_symbol] = op
        with self._reader() as reader:
            for (symbol, day), contracts in groups.items():
                # SQLite's single MAX aggregate selects the payload of a row at that
                # high-water mark, including an already reconciled end-of-day gap.
                rows = reader.execute(
                    "SELECT json_extract(payload, '$.contract_symbol'), payload, "
                    "max(json_extract(payload, '$.volume')) FROM option_prints "
                    "WHERE symbol = ? AND ts >= ? AND ts < ? AND json_valid(payload) "
                    "GROUP BY 1",
                    (symbol, *_day_bounds(day)),
                )
                for contract, payload, volume in rows:
                    if contract not in contracts or not isinstance(volume, int):
                        continue
                    try:
                        previous = OptionPrint.model_validate_json(payload)
                    except ValidationError:
                        continue
                    cached.append(previous)
                    incoming = contracts.pop(contract)
                    size = min(incoming.size, incoming.volume - volume)
                    if size > 0:
                        gaps.append(
                            incoming.model_copy(
                                update={
                                    "size": size,
                                    "premium": round(size * incoming.price * 100, 2),
                                }
                            )
                        )
                gaps.extend(contracts.values())
        return cached, gaps

    def purge_symbol(self, symbol: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM share_prints WHERE symbol = ?", (symbol,))
            self._conn.execute("DELETE FROM option_prints WHERE symbol = ?", (symbol,))

    def close(self) -> None:
        self._conn.close()
