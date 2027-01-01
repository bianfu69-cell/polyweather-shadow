"""Thread-safe SQLite storage ledger for PolyWeather Terminal."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from polyweather.config import DB_PATH, RiskConfig

_IDENT_RE = re.compile(r"\A[a-zA-Z_][a-zA-Z0-9_]*\Z")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def local_today_str() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


class TerminalDB:
    """Thread-safe SQLite persistence with WAL mode and reentrant transactions."""

    def __init__(self, db_path: Path | str = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA journal_size_limit=67108864;")
        self._init_schema()
        self._conn.execute("PRAGMA user_version=2;")

    # ------------------------------------------------------------------
    # Transaction Management
    # ------------------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Reentrant transaction context manager holding self._lock."""
        with self._lock:
            if self._closed:
                yield
                return
            is_outer = self._tx_depth == 0
            if is_outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                if is_outer:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            else:
                if is_outer:
                    try:
                        self._conn.execute("COMMIT")
                    except BaseException:
                        try:
                            self._conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            finally:
                self._tx_depth -= 1

    @contextmanager
    def _tx(self) -> Iterator[None]:
        with self.transaction():
            yield

    # ------------------------------------------------------------------
    # Schema & Idempotent Migrations
    # ------------------------------------------------------------------
    def _ensure_column(self, table: str, col: str, col_def: str) -> None:
        if not _IDENT_RE.match(table) or not _IDENT_RE.match(col):
            raise ValueError(f"Invalid SQL identifier: {table}.{col}")
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {row["name"] for row in rows}
        if col not in existing:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

    def _init_schema(self) -> None:
        with self.transaction():
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    event_slug TEXT NOT NULL,
                    event_title TEXT NOT NULL,
                    city TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    bucket_label TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    limit_price REAL NOT NULL,
                    shares REAL NOT NULL,
                    queue_ahead_shares REAL NOT NULL DEFAULT 0.0,
                    queue_initial_shares REAL NOT NULL DEFAULT 0.0,
                    est_fee_usd REAL NOT NULL DEFAULT 0.0,
                    reserved_usd REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL,
                    fill_price REAL,
                    fill_fee_usd REAL DEFAULT 0.0,
                    pair_group_id TEXT DEFAULT '',
                    p_model REAL,
                    p_market REAL,
                    reason_cn TEXT DEFAULT '',
                    ttl_sec INTEGER DEFAULT 1200,
                    expires_at TEXT DEFAULT '',
                    complement_token_id TEXT DEFAULT '',
                    tick_size REAL DEFAULT 0.001,
                    entry_spread REAL DEFAULT 0.0,
                    p_ens REAL DEFAULT 0.0
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    pos_id TEXT PRIMARY KEY,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT DEFAULT '',
                    engine TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    event_slug TEXT NOT NULL,
                    event_title TEXT NOT NULL,
                    city TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    bucket_label TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    shares REAL NOT NULL,
                    entry_price REAL NOT NULL,
                    entry_fee_usd REAL NOT NULL DEFAULT 0.0,
                    cost_usd REAL NOT NULL,
                    current_price REAL NOT NULL,
                    status TEXT NOT NULL,
                    payout_usd REAL DEFAULT 0.0,
                    exit_fee_usd REAL DEFAULT 0.0,
                    pnl_usd REAL DEFAULT 0.0,
                    pair_group_id TEXT DEFAULT '',
                    p_model REAL,
                    p_market REAL,
                    note_cn TEXT DEFAULT '',
                    entry_spread REAL DEFAULT 0.0
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    action TEXT NOT NULL,
                    city TEXT DEFAULT '',
                    bucket_label TEXT DEFAULT '',
                    side TEXT DEFAULT '',
                    shares REAL DEFAULT 0.0,
                    price REAL DEFAULT 0.0,
                    amount_usd REAL DEFAULT 0.0,
                    fee_usd REAL DEFAULT 0.0,
                    pnl_usd REAL,
                    cash_after REAL,
                    detail_cn TEXT DEFAULT ''
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    cash_usd REAL NOT NULL,
                    reserved_usd REAL NOT NULL,
                    pos_value_usd REAL NOT NULL,
                    equity_usd REAL NOT NULL,
                    realized_pnl_usd REAL NOT NULL,
                    unrealized_pnl_usd REAL NOT NULL,
                    daily_pnl_usd REAL NOT NULL,
                    peak_equity_usd REAL NOT NULL,
                    drawdown_pct REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bss_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pos_id TEXT UNIQUE,
                    engine TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    settled_at TEXT DEFAULT '',
                    city TEXT DEFAULT '',
                    bucket_label TEXT DEFAULT '',
                    side TEXT NOT NULL,
                    p_model REAL NOT NULL,
                    p_market REAL NOT NULL,
                    outcome INTEGER,
                    condition_id TEXT DEFAULT '',
                    p_ens REAL DEFAULT 0.0
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bias_history (
                    icao TEXT NOT NULL,
                    obs_date TEXT NOT NULL,
                    temp_mode TEXT NOT NULL,
                    bias_val REAL NOT NULL,
                    samples INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    unit TEXT DEFAULT 'C',
                    PRIMARY KEY (icao, obs_date, temp_mode)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS replayed_trades (
                    tx_key TEXT PRIMARY KEY,
                    replayed_at TEXT NOT NULL
                )
                """
            )

            # Idempotent column migrations for pre-existing v1 databases
            self._ensure_column("orders", "complement_token_id", "TEXT DEFAULT ''")
            self._ensure_column("orders", "tick_size", "REAL DEFAULT 0.001")
            self._ensure_column("orders", "entry_spread", "REAL DEFAULT 0.0")
            self._ensure_column("orders", "p_ens", "REAL DEFAULT 0.0")
            self._ensure_column("positions", "entry_spread", "REAL DEFAULT 0.0")
            self._ensure_column("bss_samples", "condition_id", "TEXT DEFAULT ''")
            self._ensure_column("bss_samples", "p_ens", "REAL DEFAULT 0.0")
            self._ensure_column("bias_history", "unit", "TEXT DEFAULT 'C'")

            # Secondary indexes
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_orders_status_token ON orders(status, token_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders(status, created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_orders_pair ON orders(pair_group_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_positions_status_opened ON positions(status, opened_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_action_log_filter ON action_log(engine, action, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bss_engine_outcome ON bss_samples(engine, outcome)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bss_cond ON bss_samples(condition_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_replayed_trades_at ON replayed_trades(replayed_at)"
            )

    # ------------------------------------------------------------------
    # Settings & RiskConfig
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if self._closed:
                return default
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except Exception:
                return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def load_risk_config(self) -> RiskConfig:
        with self._lock:
            if self._closed:
                return RiskConfig()
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", ("risk_config",)
            ).fetchone()
            if row is None:
                cfg = RiskConfig().clamp_bounds()
                self.save_risk_config(cfg)
                return cfg
            raw_str = row["value"]
            try:
                parsed = json.loads(raw_str)
            except Exception:
                parsed = None
            if not isinstance(parsed, dict):
                self.set_setting("risk_config_corrupt_backup", str(raw_str))
                cfg = RiskConfig(
                    kill_switch_tripped=True,
                    kill_switch_reason="风控配置 JSON 损坏，已自动备份并触发安全急停",
                ).clamp_bounds()
                self.save_risk_config(cfg)
                return cfg
            return RiskConfig.from_dict(parsed)

    def save_risk_config(self, cfg: RiskConfig) -> None:
        self.set_setting("risk_config", cfg.to_dict())

    def save_kill_switch_state(self, tripped: bool, reason: str) -> None:
        with self._tx():
            if self._closed:
                return
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", ("risk_config",)
            ).fetchone()
            parsed: Any = None
            if row is not None:
                try:
                    parsed = json.loads(row["value"])
                except Exception:
                    parsed = None
            if not isinstance(parsed, dict):
                parsed = RiskConfig().to_dict()
            parsed["kill_switch_tripped"] = bool(tripped)
            parsed["kill_switch_reason"] = str(reason or "")
            self.set_setting("risk_config", parsed)

    def _get_or_init_float_setting(
        self, key: str, default: float, *, read_only: bool = False
    ) -> float:
        with self._lock:
            if self._closed:
                return float(default)
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row is not None:
                try:
                    val = json.loads(row["value"])
                    if not isinstance(val, bool):
                        num = float(val)
                        if math.isfinite(num):
                            return num
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            if read_only:
                return float(default)
            init_val = round(float(default), 4)
            with self._tx():
                self._conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(init_val)),
                )
            return float(init_val)

    def _set_float_setting(self, key: str, value: float) -> None:
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(round(float(value), 4))),
            )

    def get_cash_usd(self, default: float = 100.0, *, read_only: bool = False) -> float:
        return self._get_or_init_float_setting("shadow_cash_usd", default, read_only=read_only)

    def set_cash_usd(self, amount: float) -> None:
        self._set_float_setting("shadow_cash_usd", amount)

    def get_shadow_initial_bankroll(self, default: float = 100.0, *, read_only: bool = False) -> float:
        return self._get_or_init_float_setting("shadow_initial_bankroll_usd", default, read_only=read_only)

    def set_shadow_initial_bankroll(self, val: float) -> None:
        self._set_float_setting("shadow_initial_bankroll_usd", val)

    def get_peak_equity(self, default: float = 100.0, *, read_only: bool = False) -> float:
        return self._get_or_init_float_setting("shadow_peak_equity", default, read_only=read_only)

    def set_peak_equity(self, amount: float) -> None:
        self._set_float_setting("shadow_peak_equity", amount)

    def get_max_drawdown_pct(self, default: float = 0.0, *, read_only: bool = False) -> float:
        return self._get_or_init_float_setting("shadow_max_drawdown_pct", default, read_only=read_only)

    def set_max_drawdown_pct(self, val: float) -> None:
        self._set_float_setting("shadow_max_drawdown_pct", val)

    def get_sandbox_cash_usd(self, default: float = 100.0, *, read_only: bool = False) -> float:
        return self._get_or_init_float_setting("sandbox_cash_usd", default, read_only=read_only)

    def set_sandbox_cash_usd(self, val: float) -> None:
        self._set_float_setting("sandbox_cash_usd", val)

    def get_sandbox_initial_bankroll(self, default: float = 100.0, *, read_only: bool = False) -> float:
        return self._get_or_init_float_setting("sandbox_initial_bankroll_usd", default, read_only=read_only)

    def set_sandbox_initial_bankroll(self, val: float) -> None:
        self._set_float_setting("sandbox_initial_bankroll_usd", val)

    def set_daily_start_equity(self, equity_usd: float) -> None:
        today = local_today_str()
        val = {"date": today, "equity": round(float(equity_usd), 4)}
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("daily_start_equity", json.dumps(val)),
            )

    def get_daily_start_equity(self, fallback: float, *, read_only: bool = False) -> float:
        with self._lock:
            if self._closed:
                return float(fallback)
            today = local_today_str()
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", ("daily_start_equity",)
            ).fetchone()
            if row is not None:
                try:
                    rec = json.loads(row["value"])
                    if isinstance(rec, dict) and rec.get("date") == today:
                        eq = float(rec.get("equity", fallback))
                        if math.isfinite(eq):
                            return eq
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            if read_only:
                return float(fallback)
            with self._tx():
                self._conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    ("daily_start_equity", json.dumps({"date": today, "equity": round(float(fallback), 4)})),
                )
            return float(fallback)

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------
    def insert_order(self, order: dict[str, Any]) -> None:
        if not order:
            return
        payload = dict(order)
        payload["p_ens"] = float(order.get("p_ens") or 0.0)
        cols = list(payload.keys())
        placeholders = ",".join("?" for _ in cols)
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                f"INSERT OR REPLACE INTO orders ({','.join(cols)}) VALUES ({placeholders})",
                [payload[c] for c in cols],
            )

    def update_order(self, order_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utc_now_iso()
        sets = ",".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [order_id]
        with self._tx():
            if self._closed:
                return
            self._conn.execute(f"UPDATE orders SET {sets} WHERE order_id=?", vals)

    def cancel_order_if_open(
        self, order_id: str, new_status: str = "CANCELLED", reason_note: str = ""
    ) -> dict[str, Any] | None:
        with self._tx():
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT * FROM orders WHERE order_id=? AND status='OPEN_ORDER'",
                (order_id,),
            ).fetchone()
            if not row:
                return None
            cur = self._conn.execute(
                "UPDATE orders "
                "SET status=?, updated_at=?, reason_cn=CASE WHEN ?!='' THEN ? ELSE reason_cn END "
                "WHERE order_id=? AND status='OPEN_ORDER'",
                (new_status, utc_now_iso(), reason_note, reason_note, order_id),
            )
            if cur.rowcount == 1:
                return dict(row)
            return None

    def fill_order_if_open(
        self, order_id: str, fill_price: float, fill_fee_usd: float = 0.0
    ) -> dict[str, Any] | None:
        with self._tx():
            if self._closed:
                return None
            cur = self._conn.execute(
                "UPDATE orders "
                "SET status='FILLED', fill_price=?, fill_fee_usd=?, reserved_usd=0.0, "
                "queue_ahead_shares=0.0, updated_at=? "
                "WHERE order_id=? AND status='OPEN_ORDER'",
                (float(fill_price), float(fill_fee_usd), utc_now_iso(), order_id),
            )
            if cur.rowcount > 0:
                row = self._conn.execute(
                    "SELECT * FROM orders WHERE order_id=?", (order_id,)
                ).fetchone()
                return dict(row) if row else None
            return None

    def get_orders(self, statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                return []
            if statuses:
                ph = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM orders WHERE status IN ({ph}) ORDER BY created_at DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def get_open_orders_for_token(self, token_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status='OPEN_ORDER' AND token_id=?", (token_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_orders_by_pair(self, pair_group_id: str) -> list[dict[str, Any]]:
        if not pair_group_id:
            return []
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE pair_group_id=?", (pair_group_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_open_orders_summary_sql(
        self, exclude_engine: str | None = None, only_engine: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"count": 0, "reserved_usd": 0.0, "by_city": []}
            clauses = ["status='OPEN_ORDER'"]
            params: list[Any] = []
            if only_engine:
                clauses.append("engine=?")
                params.append(only_engine)
            if exclude_engine:
                clauses.append("engine!=?")
                params.append(exclude_engine)
            where = f"WHERE {' AND '.join(clauses)}"
            rows = self._conn.execute(
                f"""
                SELECT
                    city,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(COALESCE(reserved_usd, 0.0)), 0.0) AS reserved_usd
                FROM orders
                {where}
                GROUP BY city
                """,
                params,
            ).fetchall()
            total_count = 0
            total_reserved = 0.0
            by_city: list[dict[str, Any]] = []
            for r in rows:
                cnt = int(r["cnt"] or 0)
                res = round(float(r["reserved_usd"] or 0.0), 4)
                total_count += cnt
                total_reserved += float(r["reserved_usd"] or 0.0)
                by_city.append({"city": r["city"], "count": cnt, "reserved_usd": res})
            return {
                "count": total_count,
                "reserved_usd": round(total_reserved, 4),
                "by_city": by_city,
            }

    # ------------------------------------------------------------------
    # Positions
    # ------------------------------------------------------------------
    def insert_position(self, pos: dict[str, Any]) -> None:
        if not pos:
            return
        cols = list(pos.keys())
        placeholders = ",".join("?" for _ in cols)
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                f"INSERT OR REPLACE INTO positions ({','.join(cols)}) VALUES ({placeholders})",
                [pos[c] for c in cols],
            )

    def update_position(self, pos_id: str, **fields: Any) -> None:
        if not fields:
            return
        sets = ",".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [pos_id]
        with self._tx():
            if self._closed:
                return
            self._conn.execute(f"UPDATE positions SET {sets} WHERE pos_id=?", vals)

    def update_positions_prices_batch(self, updates: list[tuple[str, float]]) -> None:
        if not updates:
            return
        params = [(float(price), str(pos_id)) for pos_id, price in updates]
        with self._tx():
            if self._closed:
                return
            self._conn.executemany(
                "UPDATE positions SET current_price=? WHERE pos_id=?",
                params,
            )

    def get_positions(self, statuses: tuple[str, ...] | None = None, limit: int = 300) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                return []
            if statuses:
                ph = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM positions WHERE status IN ({ph}) ORDER BY opened_at DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM positions ORDER BY opened_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def get_positions_summary_sql(
        self, exclude_engine: str | None = None, only_engine: str | None = None
    ) -> dict[str, Any]:
        empty = {
            "realized_pnl_usd": 0.0,
            "open_cost_usd": 0.0,
            "open_value_usd": 0.0,
            "open_count": 0,
            "won_count": 0,
            "lost_count": 0,
            "merge_pairs": 0,
            "one_legged_count": 0,
            "fees_usd": 0.0,
            "by_engine": {},
        }
        with self._lock:
            if self._closed:
                return empty
            clauses: list[str] = []
            params: list[Any] = []
            if only_engine:
                clauses.append("engine=?")
                params.append(only_engine)
            if exclude_engine:
                clauses.append("engine!=?")
                params.append(exclude_engine)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"""
                SELECT
                    engine,
                    COUNT(*) AS trades,
                    COALESCE(SUM(CASE WHEN status NOT IN ('OPEN', 'ONE_LEGGED_EXPOSED') THEN COALESCE(pnl_usd, 0.0) ELSE 0.0 END), 0.0) AS realized_pnl_usd,
                    COALESCE(SUM(CASE WHEN status IN ('OPEN', 'ONE_LEGGED_EXPOSED') THEN COALESCE(cost_usd, 0.0) ELSE 0.0 END), 0.0) AS open_cost_usd,
                    COALESCE(SUM(CASE WHEN status IN ('OPEN', 'ONE_LEGGED_EXPOSED') THEN COALESCE(shares, 0.0) * COALESCE(current_price, 0.0) ELSE 0.0 END), 0.0) AS open_value_usd,
                    SUM(CASE WHEN status IN ('OPEN', 'ONE_LEGGED_EXPOSED') THEN 1 ELSE 0 END) AS open_count,
                    SUM(CASE WHEN status = 'WON' THEN 1 ELSE 0 END) AS won_count,
                    SUM(CASE WHEN status = 'LOST' THEN 1 ELSE 0 END) AS lost_count,
                    COUNT(DISTINCT CASE WHEN status = 'MERGED' AND COALESCE(pair_group_id, '') != '' THEN pair_group_id END) AS merged_distinct_pairs,
                    SUM(CASE WHEN status = 'MERGED' AND COALESCE(pair_group_id, '') = '' THEN 1 ELSE 0 END) AS merged_nopair_rows,
                    SUM(CASE WHEN status IN ('ONE_LEGGED_EXPOSED', 'UNWOUND') THEN 1 ELSE 0 END) AS one_legged_count,
                    COALESCE(SUM(COALESCE(entry_fee_usd, 0.0) + COALESCE(exit_fee_usd, 0.0)), 0.0) AS fees_usd
                FROM positions
                {where}
                GROUP BY engine
                """,
                params,
            ).fetchall()

            by_engine: dict[str, dict[str, Any]] = {}
            total_realized = 0.0
            total_open_cost = 0.0
            total_open_value = 0.0
            total_open_count = 0
            total_won = 0
            total_lost = 0
            total_merge_pairs = 0
            total_one_legged = 0
            total_fees = 0.0

            for r in rows:
                eng = str(r["engine"])
                realized = float(r["realized_pnl_usd"] or 0.0)
                open_cost = float(r["open_cost_usd"] or 0.0)
                open_val = float(r["open_value_usd"] or 0.0)
                open_cnt = int(r["open_count"] or 0)
                won_cnt = int(r["won_count"] or 0)
                lost_cnt = int(r["lost_count"] or 0)
                merge_pairs = int(r["merged_distinct_pairs"] or 0) + (int(r["merged_nopair_rows"] or 0) // 2)
                one_leg = int(r["one_legged_count"] or 0)
                fees = float(r["fees_usd"] or 0.0)

                total_realized += realized
                total_open_cost += open_cost
                total_open_value += open_val
                total_open_count += open_cnt
                total_won += won_cnt
                total_lost += lost_cnt
                total_merge_pairs += merge_pairs
                total_one_legged += one_leg
                total_fees += fees

                by_engine[eng] = {
                    "trades": int(r["trades"] or 0),
                    "realized_pnl_usd": round(realized, 4),
                    "open_cost_usd": round(open_cost, 4),
                    "open_value_usd": round(open_val, 4),
                    "open_count": open_cnt,
                    "won_count": won_cnt,
                    "lost_count": lost_cnt,
                    "merge_pairs": merge_pairs,
                    "one_legged_count": one_leg,
                    "fees_usd": round(fees, 4),
                }

            return {
                "realized_pnl_usd": round(total_realized, 4),
                "open_cost_usd": round(total_open_cost, 4),
                "open_value_usd": round(total_open_value, 4),
                "open_count": total_open_count,
                "won_count": total_won,
                "lost_count": total_lost,
                "merge_pairs": total_merge_pairs,
                "one_legged_count": total_one_legged,
                "fees_usd": round(total_fees, 4),
                "by_engine": by_engine,
            }

    # ------------------------------------------------------------------
    # Action Log
    # ------------------------------------------------------------------
    def log_action(
        self,
        *,
        engine: str,
        action: str,
        city: str = "",
        bucket_label: str = "",
        side: str = "",
        shares: float = 0.0,
        price: float = 0.0,
        amount_usd: float = 0.0,
        fee_usd: float = 0.0,
        pnl_usd: float | None = None,
        cash_after: float | None = None,
        detail_cn: str = "",
        ts: str | None = None,
    ) -> None:
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                """
                INSERT INTO action_log
                (ts, engine, action, city, bucket_label, side, shares, price, amount_usd, fee_usd, pnl_usd, cash_after, detail_cn)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts or utc_now_iso(),
                    engine,
                    action,
                    city,
                    bucket_label,
                    side,
                    round(float(shares), 4),
                    round(float(price), 4),
                    round(float(amount_usd), 4),
                    round(float(fee_usd), 4),
                    round(float(pnl_usd), 4) if pnl_usd is not None else None,
                    round(float(cash_after), 4) if cash_after is not None else None,
                    detail_cn[:300],
                ),
            )

    def get_action_log(self, engine_filter: str = "", action_filter: str = "", limit: int = 500) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if engine_filter and engine_filter != "ALL":
            clauses.append("engine=?")
            params.append(engine_filter)
        if action_filter and action_filter != "ALL":
            clauses.append("action=?")
            params.append(action_filter)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                f"SELECT * FROM action_log {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Equity curve & BSS
    # ------------------------------------------------------------------
    def record_equity_snapshot(self, snap: dict[str, Any]) -> None:
        if not snap:
            return
        cols = list(snap.keys())
        ph = ",".join("?" for _ in cols)
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                f"INSERT INTO equity_snapshots ({','.join(cols)}) VALUES ({ph})",
                [snap[c] for c in cols],
            )

    def get_equity_curve(self, limit: int = 600) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                "SELECT * FROM equity_snapshots ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def get_max_historical_drawdown(self) -> float:
        with self._lock:
            if self._closed:
                return 0.0
            row = self._conn.execute(
                "SELECT COALESCE(MAX(drawdown_pct), 0.0) AS max_dd FROM equity_snapshots"
            ).fetchone()
            return float(row["max_dd"] or 0.0) if row else 0.0

    def upsert_bss_sample(
        self,
        pos_id: str,
        engine: str,
        city: str,
        bucket_label: str,
        side: str,
        p_model: float,
        p_market: float,
        condition_id: str = "",
        p_ens: float = 0.0,
    ) -> None:
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                """
                INSERT OR IGNORE INTO bss_samples
                (pos_id, engine, created_at, city, bucket_label, side, p_model, p_market, outcome, condition_id, p_ens)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    pos_id,
                    engine,
                    utc_now_iso(),
                    city,
                    bucket_label,
                    side,
                    float(p_model),
                    float(p_market),
                    str(condition_id),
                    float(p_ens),
                ),
            )

    def settle_bss_sample(self, pos_id: str, outcome: int) -> None:
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                "UPDATE bss_samples SET outcome=?, settled_at=? WHERE pos_id=?",
                (1 if outcome else 0, utc_now_iso(), pos_id),
            )

    def settle_bss_samples_by_condition(self, condition_id: str, winning_side: str) -> int:
        if not condition_id:
            return 0
        win_side = str(winning_side).strip().upper()
        with self._tx():
            if self._closed:
                return 0
            cur = self._conn.execute(
                """
                UPDATE bss_samples
                SET outcome = CASE WHEN UPPER(side) = ? THEN 1 ELSE 0 END,
                    settled_at = ?
                WHERE condition_id = ? AND outcome IS NULL
                """,
                (win_side, utc_now_iso(), condition_id),
            )
            return int(cur.rowcount or 0)

    def get_bss_samples(self, engine: str | None = None, settled_only: bool = True) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if engine:
            clauses.append("engine=?")
            params.append(engine)
        if settled_only:
            clauses.append("outcome IS NOT NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                f"SELECT * FROM bss_samples {where} ORDER BY id DESC", params
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Station bias history
    # ------------------------------------------------------------------
    def save_bias(
        self,
        icao: str,
        obs_date: str,
        temp_mode: str,
        bias_val: float,
        samples: int,
        unit: str = "C",
    ) -> None:
        unit_norm = "F" if str(unit).strip().upper() == "F" else "C"
        with self._tx():
            if self._closed:
                return
            self._conn.execute(
                """
                INSERT INTO bias_history (icao, obs_date, temp_mode, bias_val, samples, updated_at, unit)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(icao, obs_date, temp_mode) DO UPDATE SET
                    bias_val=excluded.bias_val,
                    samples=excluded.samples,
                    updated_at=excluded.updated_at,
                    unit=excluded.unit
                """,
                (
                    icao,
                    obs_date,
                    temp_mode,
                    round(float(bias_val), 3),
                    int(samples),
                    utc_now_iso(),
                    unit_norm,
                ),
            )

    def get_prior_biases(
        self,
        icao: str,
        temp_mode: str,
        exclude_date: str,
        limit: int = 14,
        unit: str | None = None,
    ) -> list[float]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT bias_val, unit FROM bias_history
                WHERE icao=? AND temp_mode=? AND obs_date < ? AND samples >= 4
                ORDER BY obs_date DESC LIMIT ?
                """,
                (icao, temp_mode, exclude_date, limit),
            ).fetchall()
            target_unit = None
            if unit is not None:
                target_unit = "F" if str(unit).strip().upper() == "F" else "C"
            out: list[float] = []
            for r in rows:
                val = float(r["bias_val"])
                if target_unit is not None:
                    row_unit = "F" if str(r["unit"] or "C").strip().upper() == "F" else "C"
                    if row_unit == "C" and target_unit == "F":
                        val *= 1.8
                    elif row_unit == "F" and target_unit == "C":
                        val /= 1.8
                out.append(val)
            return out

    # ------------------------------------------------------------------
    # Maintenance, Pruning & Reset
    # ------------------------------------------------------------------
    def prune_old_records(
        self,
        max_action_log: int = 10000,
        max_equity: int = 20000,
        max_bias_days: int = 30,
    ) -> None:
        cutoff_date = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(max_bias_days)))
        ).strftime("%Y-%m-%d")
        with self._tx():
            if self._closed:
                return
            if max_action_log <= 0:
                self._conn.execute("DELETE FROM action_log")
            else:
                self._conn.execute(
                    "DELETE FROM action_log WHERE id <= ("
                    "SELECT id FROM action_log ORDER BY id DESC LIMIT 1 OFFSET ?"
                    ")",
                    (int(max_action_log),),
                )
            if max_equity <= 0:
                self._conn.execute("DELETE FROM equity_snapshots")
            else:
                self._conn.execute(
                    "DELETE FROM equity_snapshots WHERE id <= ("
                    "SELECT id FROM equity_snapshots ORDER BY id DESC LIMIT 1 OFFSET ?"
                    ")",
                    (int(max_equity),),
                )
            self._conn.execute("DELETE FROM bias_history WHERE obs_date < ?", (cutoff_date,))
            replay_cutoff = (
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=72)
            ).isoformat(timespec="seconds")
            self._conn.execute(
                "DELETE FROM replayed_trades WHERE replayed_at < ?",
                (replay_cutoff,),
            )

    # ------------------------------------------------------------------
    # Trade Replay Dedup & Live Snapshot Export / Hot-Reload
    # ------------------------------------------------------------------
    def get_replayed_trade_keys(self, tx_keys: list[str]) -> set[str]:
        if not tx_keys:
            return set()
        seen: set[str] = set()
        with self._lock:
            if self._closed:
                return seen
            unique_keys = list(dict.fromkeys(str(k) for k in tx_keys if k))
            for i in range(0, len(unique_keys), 500):
                chunk = unique_keys[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT tx_key FROM replayed_trades WHERE tx_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    seen.add(str(r["tx_key"]))
        return seen

    def mark_replayed_trades(self, tx_keys: list[str]) -> None:
        if not tx_keys:
            return
        now = utc_now_iso()
        unique_keys = list(dict.fromkeys(str(k) for k in tx_keys if k))
        if not unique_keys:
            return
        with self._tx():
            if self._closed:
                return
            self._conn.executemany(
                "INSERT OR IGNORE INTO replayed_trades(tx_key, replayed_at) VALUES(?, ?)",
                [(k, now) for k in unique_keys],
            )

    def export_snapshot(self, dst_path: Path | str) -> Path:
        """Export a self-contained single-file SQLite snapshot (DELETE journal mode)."""
        dst = Path(dst_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        for suffix in ("", "-wal", "-shm"):
            sidecar = Path(str(tmp) + suffix)
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass

        with self._lock:
            if self._closed:
                raise RuntimeError("DB is closed")
            if self._tx_depth > 0 or self._conn.in_transaction:
                raise RuntimeError("Cannot snapshot/replace inside an active transaction")
            dst_conn = sqlite3.connect(str(tmp), isolation_level=None)
            try:
                self._conn.backup(dst_conn)
                dst_conn.execute("PRAGMA journal_mode=DELETE;")
                chk = dst_conn.execute("PRAGMA quick_check").fetchone()
                if not chk or str(chk[0]).lower() != "ok":
                    raise RuntimeError(f"Snapshot quick_check failed: {chk}")
            except BaseException:
                try:
                    dst_conn.close()
                except Exception:
                    pass
                for suffix in ("", "-wal", "-shm"):
                    sidecar = Path(str(tmp) + suffix)
                    if sidecar.exists():
                        try:
                            sidecar.unlink()
                        except OSError:
                            pass
                raise
            dst_conn.close()

        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(tmp) + suffix)
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass
        os.replace(tmp, dst)
        return dst

    def replace_from_snapshot(self, src_path: Path | str) -> None:
        """Validate and atomically hot-replace this live WAL DB from a snapshot file."""
        src = Path(src_path).resolve()
        if not src.exists() or src.stat().st_size == 0:
            raise ValueError(f"Snapshot file missing or empty: {src}")

        required_tables = {
            "settings",
            "orders",
            "positions",
            "action_log",
            "equity_snapshots",
            "bss_samples",
            "bias_history",
        }
        ro_uri = src.as_uri() + "?mode=ro"
        val_conn = sqlite3.connect(ro_uri, uri=True, isolation_level=None)
        try:
            chk = val_conn.execute("PRAGMA quick_check").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                raise ValueError(f"Snapshot integrity check failed: {chk}")
            tables = {
                str(r[0])
                for r in val_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            missing = required_tables - tables
            if missing:
                raise ValueError(f"Snapshot missing required tables: {sorted(missing)}")
        finally:
            val_conn.close()

        with self._lock:
            if self._closed:
                raise RuntimeError("DB is closed")
            if self._tx_depth > 0 or self._conn.in_transaction:
                raise RuntimeError("Cannot snapshot/replace inside an active transaction")
            deadline = time.monotonic() + 15.0

            def _cb(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() > deadline:
                    raise TimeoutError("Snapshot backup exceeded 15s deadline")

            src_conn = sqlite3.connect(ro_uri, uri=True, isolation_level=None)
            try:
                src_conn.backup(self._conn, pages=100, sleep=0.05, progress=_cb)
            finally:
                src_conn.close()
            try:
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            except sqlite3.Error:
                pass
            uv_row = self._conn.execute("PRAGMA user_version").fetchone()
            uv = int(uv_row[0]) if uv_row else 0
            rt_row = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='replayed_trades'"
            ).fetchone()
            if uv < 2 or rt_row is None:
                self._init_schema()
                self._conn.execute("PRAGMA user_version=2;")

    def checkpoint_wal(self, mode: str = "TRUNCATE") -> None:
        wal_mode = mode.upper() if mode.upper() in ("PASSIVE", "FULL", "RESTART", "TRUNCATE") else "PASSIVE"
        with self._lock:
            if self._closed:
                return
            self._conn.execute(f"PRAGMA wal_checkpoint({wal_mode});")

    def reset_shadow_account(
        self, initial_bankroll: float = 100.0, sandbox_bankroll: float = 100.0
    ) -> None:
        init_cash = round(float(initial_bankroll), 4)
        sbox_cash = round(float(sandbox_bankroll), 4)
        with self.transaction():
            if self._closed:
                return
            self._conn.execute("DELETE FROM orders")
            self._conn.execute("DELETE FROM positions")
            self._conn.execute("DELETE FROM action_log")
            self._conn.execute("DELETE FROM equity_snapshots")
            self._conn.execute("DELETE FROM bss_samples")
            self._conn.execute("DELETE FROM replayed_trades")

            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", ("risk_config",)
            ).fetchone()
            if row is not None:
                try:
                    parsed = json.loads(row["value"])
                except Exception:
                    parsed = None
                if isinstance(parsed, dict):
                    parsed["initial_bankroll_usd"] = init_cash
                    parsed["sandbox_bankroll_usd"] = sbox_cash
                    parsed["kill_switch_tripped"] = False
                    parsed["kill_switch_reason"] = ""
                    self.set_setting("risk_config", parsed)

            self.set_setting("shadow_cash_usd", init_cash)
            self.set_setting("shadow_initial_bankroll_usd", init_cash)
            self.set_setting("shadow_peak_equity", init_cash)
            self.set_setting("shadow_max_drawdown_pct", 0.0)
            self.set_setting(
                "daily_start_equity",
                {"date": local_today_str(), "equity": init_cash},
            )
            self.set_setting("sandbox_cash_usd", sbox_cash)
            self.set_setting("sandbox_initial_bankroll_usd", sbox_cash)

            self.log_action(
                engine="SYSTEM",
                action="SYSTEM",
                cash_after=init_cash,
                detail_cn=f"影子模拟盘已重置，初始本金 ${init_cash:.2f}，沙盒本金 ${sbox_cash:.2f}。",
            )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self.checkpoint_wal()
            except Exception:
                pass
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass
