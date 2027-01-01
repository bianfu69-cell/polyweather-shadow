"""Strict-realism Shadow Broker with FIFO queue simulation, Taker VWAP walk, and isolated Engine 3 sandbox."""

from __future__ import annotations

import datetime as dt
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Callable

from polyweather.config import (
    ENGINE_MERGE_SANDBOX,
    ENGINE_METAR_ARB,
    ENGINE_WEATHER_MAKER,
    GATE_MAX_DRAWDOWN_PCT,
    GATE_MIN_ENGINE2_BSS,
    GATE_MIN_ENGINE2_BSS_SAMPLES,
    GATE_MIN_NET_PNL_USD,
    GATE_MIN_SETTLED_TRADES,
    STALE_BOOK_MAX_AGE_SEC,
    TICK_SIZE,
    RiskConfig,
)
from polyweather.core.calibration import compute_brier_skill_score
from polyweather.core.models import GateStatus, OrderBookSnapshot, SignalCard, TradePrint
from polyweather.core.strategies import calc_weather_taker_fee
from polyweather.storage.db import TerminalDB, utc_now_iso

try:
    from polyweather.data_feeds.station_meta import normalize_city_key as _station_norm_city
except ImportError:
    _station_norm_city = None

_COOLDOWN_SEC = 1800.0
_REJECT_LOG_COOLDOWN_SEC = 600.0
_E3_GRACE_SEC = 5.0


def _norm_city(city: str) -> str:
    if _station_norm_city is not None:
        return _station_norm_city(city)
    nfkd = unicodedata.normalize("NFKD", str(city or ""))
    return " ".join("".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().split())


def _parse_iso(ts: str) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def _is_book_stale(book: OrderBookSnapshot | None) -> tuple[bool, float]:
    if book is None or not book.timestamp_ms or book.timestamp_ms <= 0:
        return False, 0.0
    ts_ms = book.timestamp_ms if book.timestamp_ms > 1e11 else book.timestamp_ms * 1000
    age_sec = (time.time() * 1000.0 - float(ts_ms)) / 1000.0
    return age_sec > float(STALE_BOOK_MAX_AGE_SEC), age_sec


def _is_valid_tick(price: float, tick_size: float) -> bool:
    if price <= 0.0 or price >= 1.0 or tick_size <= 0.0:
        return False
    n = round(price / tick_size)
    return abs(price - n * tick_size) <= 1e-6


def _is_thin_book_noise(bk: OrderBookSnapshot) -> bool:
    return (
        bk.best_bid is not None
        and bk.spread is not None
        and bk.spread > 0.25
        and bk.best_bid <= 0.02
    )


def _calc_bid_vwap(book: OrderBookSnapshot | None, shares: float) -> tuple[float | None, float]:
    if book is None or not book.bids or shares <= 0.0:
        return None, 0.0
    sorted_bids = sorted(book.bids, key=lambda lv: lv.price, reverse=True)
    rem = float(shares)
    proceeds = 0.0
    filled = 0.0
    for lv in sorted_bids:
        if rem <= 1e-9:
            break
        sz = float(lv.size)
        px = float(lv.price)
        if sz <= 0.0 or px <= 0.0:
            continue
        take = min(rem, sz)
        proceeds += take * px
        filled += take
        rem -= take
    if rem > 1e-6 or filled <= 0.0:
        return None, filled
    return round(proceeds / float(shares), 4), filled


class ShadowBroker:
    """Thread-safe shadow execution engine faithful to Polymarket CLOB mechanics."""

    def __init__(self, db: TerminalDB, cfg: RiskConfig) -> None:
        self.db = db
        self.cfg = cfg
        self._lock = threading.RLock()
        self._read_only: bool = False
        self._latest_books: dict[str, OrderBookSnapshot] = {}
        self._active_order_tokens: set[str] = set()
        self._one_legged_pos_ids: set[str] = set()
        self._open_pos_tokens: set[str] = set()
        self._reject_log_cooldown: dict[tuple[str, str], float] = {}
        self._cooldowns: dict[tuple[str, str, str], float] = {}
        self._rebuild_active_caches_locked()

    # ------------------------------------------------------------------
    # Cache, Ledger & Book Helpers (caller holds self._lock)
    # ------------------------------------------------------------------
    def _rebuild_active_caches_locked(self) -> None:
        open_orders = self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
        tokens: set[str] = set()
        for o in open_orders:
            tid = str(o.get("token_id") or "").strip()
            comp = str(o.get("complement_token_id") or "").strip()
            if tid:
                tokens.add(tid)
            if comp:
                tokens.add(comp)
        self._active_order_tokens = tokens

        active_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=2000)
        self._one_legged_pos_ids = {
            str(p["pos_id"])
            for p in active_pos
            if p.get("status") == "ONE_LEGGED_EXPOSED" and p.get("pos_id")
        }
        self._open_pos_tokens = {
            str(p.get("token_id") or "").strip()
            for p in active_pos
            if str(p.get("token_id") or "").strip()
        }

    def _update_book_if_newer_locked(self, book: OrderBookSnapshot) -> None:
        tid = str(book.token_id or "").strip()
        if not tid:
            return
        existing = self._latest_books.get(tid)
        if existing is not None and book.timestamp_ms > 0 and existing.timestamp_ms > 0:
            if book.timestamp_ms < existing.timestamp_ms:
                return
        self._latest_books[tid] = book

    def retain_tokens(self, keep_set: set[str]) -> None:
        with self._lock:
            keep = set(keep_set) | self._active_order_tokens
            stale = [k for k in self._latest_books if k not in keep]
            for k in stale:
                del self._latest_books[k]

    def reload_from_db(self, cfg: RiskConfig | None = None) -> None:
        """Refresh in-memory config and active token/position caches after DB hot-reload."""
        with self._lock:
            if cfg is not None:
                cfg.clamp_bounds()
                self.cfg = cfg
            self._rebuild_active_caches_locked()

    def set_read_only(self, read_only: bool) -> None:
        """Enable or disable read-only mode (prevents summary/getter DB writes)."""
        with self._lock:
            self._read_only = bool(read_only)

    def replace_db_from_snapshot(
        self,
        src_path: Path | str,
        cfg_overlay: Callable[[RiskConfig], None] | None = None,
    ) -> RiskConfig:
        """Hot-replace the underlying SQLite DB from a snapshot under broker._lock -> db._lock."""
        with self._lock:
            self.db.replace_from_snapshot(src_path)
            new_cfg = self.db.load_risk_config()
            if cfg_overlay is not None:
                cfg_overlay(new_cfg)
            new_cfg.clamp_bounds()
            self.cfg = new_cfg
            self._rebuild_active_caches_locked()
            return new_cfg

    def update_book_cache_only(self, book: OrderBookSnapshot) -> None:
        """Update cached book snapshot for live mark-to-market without touching SQLite."""
        with self._lock:
            self._update_book_if_newer_locked(book)

    def has_active_interest(self, token_id: str) -> bool:
        with self._lock:
            return bool(self._one_legged_pos_ids) or (token_id in self._active_order_tokens)

    def has_open_position_token(self, token_id: str) -> bool:
        tid = str(token_id or "").strip()
        if not tid:
            return False
        with self._lock:
            return tid in self._open_pos_tokens

    def _get_ledger_cash_locked(self, engine: str) -> float:
        if engine == ENGINE_MERGE_SANDBOX:
            return self.db.get_sandbox_cash_usd(self.cfg.sandbox_bankroll_usd)
        return self.db.get_cash_usd(self.cfg.initial_bankroll_usd)

    def _set_ledger_cash_locked(self, engine: str, amount: float) -> None:
        if engine == ENGINE_MERGE_SANDBOX:
            self.db.set_sandbox_cash_usd(amount)
        else:
            self.db.set_cash_usd(amount)

    def _record_cooldown_locked(self, engine: str, condition_id: str, side: str) -> None:
        now_m = time.monotonic()
        self._cooldowns[(engine, condition_id, str(side).upper())] = now_m
        if engine == ENGINE_MERGE_SANDBOX:
            self._cooldowns[(engine, condition_id, "YES+NO")] = now_m

    def _check_cooldown_locked(self, sig: SignalCard) -> float:
        now_m = time.monotonic()
        keys = [(sig.engine, sig.condition_id, str(sig.side).upper())]
        if sig.engine == ENGINE_MERGE_SANDBOX:
            keys.extend(
                [
                    (sig.engine, sig.condition_id, "YES"),
                    (sig.engine, sig.condition_id, "NO"),
                    (sig.engine, sig.condition_id, "YES+NO"),
                ]
            )
        max_rem = 0.0
        for k in keys:
            ts = self._cooldowns.get(k)
            if ts is not None:
                rem = _COOLDOWN_SEC - (now_m - ts)
                if rem > 0.0:
                    max_rem = max(max_rem, rem)
                else:
                    self._cooldowns.pop(k, None)
        return max_rem

    # ------------------------------------------------------------------
    # Lifecycle, Config, Kill Switch & Startup Reconciliation
    # ------------------------------------------------------------------
    def update_config(self, cfg: RiskConfig) -> None:
        with self._lock:
            cfg.kill_switch_tripped = self.cfg.kill_switch_tripped
            cfg.kill_switch_reason = self.cfg.kill_switch_reason
            cfg.clamp_bounds()
            self.cfg = cfg
            self.db.save_risk_config(cfg)

    def trip_kill_switch(self, reason: str) -> None:
        with self._lock, self.db.transaction():
            self.cfg.kill_switch_tripped = True
            self.cfg.kill_switch_reason = reason
            self.db.save_kill_switch_state(True, reason)
            open_orders = self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
            cancelled_cnt = 0
            for o in open_orders:
                if self._cancel_order_locked(o, f"熔断撤单: {reason}", cancel_siblings=False):
                    cancelled_cnt += 1
            self._rebuild_active_caches_locked()
            cash = self.db.get_cash_usd(self.cfg.initial_bankroll_usd)
            self.db.log_action(
                engine="SYSTEM",
                action="KILL_SWITCH",
                cash_after=cash,
                detail_cn=f"全局急停已触发：{reason}（已撤销{cancelled_cnt}笔挂单）",
            )

    def reset_kill_switch(self) -> None:
        with self._lock, self.db.transaction():
            self.cfg.kill_switch_tripped = False
            self.cfg.kill_switch_reason = ""
            self.db.save_kill_switch_state(False, "")
            summary = self._get_account_summary_locked(include_bss=False)
            cur_equity = float(summary["equity_usd"])
            # Re-anchor daily loss CB baseline to current live equity so manual unlock
            # gets a fresh incremental daily loss budget instead of re-tripping in 9s
            # on pre-existing unsettled unrealized drawdown!
            self.db.set_daily_start_equity(cur_equity)
            cash = float(summary["cash_usd"])
            self.db.log_action(
                engine="SYSTEM",
                action="SYSTEM",
                cash_after=cash,
                detail_cn=(
                    f"全局急停已手动解除，已重锚日内熔断基准至当前净值 ${cur_equity:.2f}"
                    f"（再亏 ${self.cfg.daily_loss_limit_usd:.2f} 才会再次触发）。"
                ),
            )

    def reset_shadow_account(self, initial_bankroll: float | None = None) -> None:
        with self._lock:
            bankroll = (
                float(initial_bankroll)
                if initial_bankroll is not None
                else float(self.cfg.initial_bankroll_usd)
            )
            self.cfg.initial_bankroll_usd = bankroll
            self.cfg.kill_switch_tripped = False
            self.cfg.kill_switch_reason = ""
            self.cfg.clamp_bounds()
            self._active_order_tokens.clear()
            self._one_legged_pos_ids.clear()
            self._open_pos_tokens.clear()
            self._cooldowns.clear()
            self._reject_log_cooldown.clear()
            with self.db.transaction():
                self.db.save_risk_config(self.cfg)
                self.db.reset_shadow_account(bankroll, self.cfg.sandbox_bankroll_usd)
                self._rebuild_active_caches_locked()

    def reconcile_on_startup(self, *, expire_orders: bool = True) -> list[str]:
        anomalies: list[str] = []
        with self._lock, self.db.transaction():
            if expire_orders:
                now_dt = dt.datetime.now(dt.timezone.utc)
                open_orders = self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
                for o in open_orders:
                    exp = _parse_iso(o.get("expires_at", ""))
                    if exp is None or now_dt >= exp:
                        self._cancel_order_locked(o, "启动对账清理过期挂单", action="EXPIRE")

            # Check Engine 3 orphan legs without open sibling orders
            active_e3 = [
                p
                for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
                if p.get("engine") == ENGINE_MERGE_SANDBOX
            ]
            by_pair: dict[str, list[dict[str, Any]]] = {}
            for p in active_e3:
                pg = str(p.get("pair_group_id") or "")
                if pg:
                    by_pair.setdefault(pg, []).append(p)
            for pg, plist in by_pair.items():
                if len(plist) == 1:
                    sibs = [o for o in self.db.get_orders_by_pair(pg) if o["status"] == "OPEN_ORDER"]
                    if not sibs:
                        p0 = plist[0]
                        if p0["status"] != "ONE_LEGGED_EXPOSED":
                            self.db.update_position(p0["pos_id"], status="ONE_LEGGED_EXPOSED")
                        anomalies.append(f"发现引擎三孤立单腿 {p0['pos_id']} ({pg})，已标记待强平")

            self._rebuild_active_caches_locked()

            # Verify cash conservation for main & sandbox ledgers
            all_open_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=2000)

            main_init = self.db.get_shadow_initial_bankroll(self.cfg.initial_bankroll_usd)
            main_cash = self.db.get_cash_usd(self.cfg.initial_bankroll_usd)
            main_res = float(
                self.db.get_open_orders_summary_sql(exclude_engine=ENGINE_MERGE_SANDBOX).get("reserved_usd", 0.0)
            )
            main_open_cost = sum(float(p["cost_usd"]) for p in all_open_pos if p["engine"] != ENGINE_MERGE_SANDBOX)
            main_realized = float(
                self.db.get_positions_summary_sql(exclude_engine=ENGINE_MERGE_SANDBOX).get("realized_pnl_usd", 0.0)
            )
            main_diff = round((main_cash + main_res + main_open_cost) - (main_init + main_realized), 4)
            if abs(main_diff) > 0.05:
                msg = f"主账本现金守恒偏差 ${main_diff:+.4f} (Cash=${main_cash:.2f}, Res=${main_res:.2f}, Cost=${main_open_cost:.2f})"
                anomalies.append(msg)
                self.db.log_action(engine="SYSTEM", action="SYSTEM", cash_after=main_cash, detail_cn=msg)

            sb_init = self.db.get_sandbox_initial_bankroll(self.cfg.sandbox_bankroll_usd)
            sb_cash = self.db.get_sandbox_cash_usd(self.cfg.sandbox_bankroll_usd)
            sb_res = float(
                self.db.get_open_orders_summary_sql(only_engine=ENGINE_MERGE_SANDBOX).get("reserved_usd", 0.0)
            )
            sb_open_cost = sum(float(p["cost_usd"]) for p in all_open_pos if p["engine"] == ENGINE_MERGE_SANDBOX)
            sb_realized = float(
                self.db.get_positions_summary_sql(only_engine=ENGINE_MERGE_SANDBOX).get("realized_pnl_usd", 0.0)
            )
            sb_diff = round((sb_cash + sb_res + sb_open_cost) - (sb_init + sb_realized), 4)
            if abs(sb_diff) > 0.05:
                msg = f"沙盒账本现金守恒偏差 ${sb_diff:+.4f} (Cash=${sb_cash:.2f}, Res=${sb_res:.2f}, Cost=${sb_open_cost:.2f})"
                anomalies.append(msg)
                self.db.log_action(engine=ENGINE_MERGE_SANDBOX, action="SYSTEM", cash_after=sb_cash, detail_cn=msg)

        return anomalies

    # ------------------------------------------------------------------
    # Risk & exposure helpers (caller holds self._lock)
    # ------------------------------------------------------------------
    def _exposures_locked(self) -> tuple[float, float, dict[str, float], int]:
        open_orders = [
            o for o in self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
            if o["engine"] != ENGINE_MERGE_SANDBOX
        ]
        open_positions = [
            p for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=2000)
            if p["engine"] != ENGINE_MERGE_SANDBOX
        ]
        reserved = sum(float(o["reserved_usd"]) for o in open_orders)
        pos_cost = sum(float(p["cost_usd"]) for p in open_positions)
        by_city: dict[str, float] = {}
        for o in open_orders:
            ck = _norm_city(o["city"])
            by_city[ck] = by_city.get(ck, 0.0) + float(o["reserved_usd"])
        for p in open_positions:
            ck = _norm_city(p["city"])
            by_city[ck] = by_city.get(ck, 0.0) + float(p["cost_usd"])
        return reserved, pos_cost, by_city, len(open_orders)

    def _sandbox_active_pairs_locked(self) -> tuple[set[str], set[str]]:
        open_orders = [
            o for o in self.db.get_orders(statuses=("OPEN_ORDER",), limit=1000)
            if o["engine"] == ENGINE_MERGE_SANDBOX
        ]
        open_positions = [
            p for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
            if p["engine"] == ENGINE_MERGE_SANDBOX
        ]
        pair_keys: set[str] = set()
        cities: set[str] = set()
        for o in open_orders:
            pair_keys.add(str(o.get("pair_group_id") or o["condition_id"]))
            cities.add(_norm_city(o["city"]))
        for p in open_positions:
            pair_keys.add(str(p.get("pair_group_id") or p["condition_id"]))
            cities.add(_norm_city(p["city"]))
        return pair_keys, cities

    def _has_duplicate_locked(
        self, condition_id: str, side: str, engine: str = "", event_slug: str = ""
    ) -> bool:
        open_orders = self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
        open_positions = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=2000)
        if engine == ENGINE_MERGE_SANDBOX:
            if any(o["condition_id"] == condition_id and o["engine"] == ENGINE_MERGE_SANDBOX for o in open_orders):
                return True
            if any(p["condition_id"] == condition_id and p["engine"] == ENGINE_MERGE_SANDBOX for p in open_positions):
                return True
            return False

        # Engine 1 & 2: condition_id-level mutual exclusion across sides and engines (excluding Engine 3)
        if any(o["condition_id"] == condition_id and o["engine"] != ENGINE_MERGE_SANDBOX for o in open_orders):
            return True
        if any(p["condition_id"] == condition_id and p["engine"] != ENGINE_MERGE_SANDBOX for p in open_positions):
            return True

        # Engine 2: 1 bet per event_slug regardless of side
        if engine == ENGINE_WEATHER_MAKER and event_slug:
            if any(
                o.get("event_slug") == event_slug
                and o["engine"] == ENGINE_WEATHER_MAKER
                for o in open_orders
            ):
                return True
            if any(
                p.get("event_slug") == event_slug
                and p["engine"] == ENGINE_WEATHER_MAKER
                for p in open_positions
            ):
                return True
        return False

    def _reject_locked(self, sig: SignalCard, reason: str, auto_exec: bool = False) -> tuple[bool, str]:
        if auto_exec:
            key = (sig.signal_id, reason)
            now_m = time.monotonic()
            last_ts = self._reject_log_cooldown.get(key)
            if last_ts is not None and (now_m - last_ts) < _REJECT_LOG_COOLDOWN_SEC:
                return False, reason
            self._reject_log_cooldown[key] = now_m
            if len(self._reject_log_cooldown) > 2000:
                cutoff = now_m - _REJECT_LOG_COOLDOWN_SEC
                self._reject_log_cooldown = {
                    k: v for k, v in self._reject_log_cooldown.items() if v >= cutoff
                }

        cash = self._get_ledger_cash_locked(sig.engine)
        self.db.log_action(
            engine=sig.engine,
            action="REJECT",
            city=sig.city,
            bucket_label=sig.bucket_label,
            side=sig.side,
            shares=sig.target_shares,
            price=sig.limit_price,
            amount_usd=sig.est_cost_usd,
            cash_after=cash,
            detail_cn=reason,
        )
        return False, reason

    # ------------------------------------------------------------------
    # Order Placement
    # ------------------------------------------------------------------
    def place_signal(
        self,
        sig: SignalCard,
        books: dict[str, OrderBookSnapshot],
        auto_exec: bool = False,
    ) -> tuple[bool, str]:
        with self._lock:
            for bk in books.values():
                self._update_book_if_newer_locked(bk)

            if self.cfg.kill_switch_tripped:
                return False, f"全局急停中: {self.cfg.kill_switch_reason}"

            if sig.rejected_reason:
                return False, sig.rejected_reason

            rem_cd = self._check_cooldown_locked(sig)
            if rem_cd > 0.0:
                return self._reject_locked(
                    sig, f"冷却期中 (剩余 {rem_cd:.0f}s，撤单/平仓后需等待30分钟)", auto_exec=auto_exec
                )

            # Daily loss CB check (strictly main shadow ledger; Engine 3 never triggers main CB)
            summary = self._get_account_summary_locked(include_bss=False)
            if summary["daily_pnl_usd"] <= -self.cfg.daily_loss_limit_usd:
                reason = (
                    f"当日亏损 ${summary['daily_pnl_usd']:.2f} 触发日内熔断 "
                    f"(-${self.cfg.daily_loss_limit_usd:.2f})"
                )
                self.db.log_action(
                    engine="SYSTEM",
                    action="DAILY_CB",
                    cash_after=summary["cash_usd"],
                    detail_cn=reason,
                )
                self.trip_kill_switch(reason)
                return False, self.cfg.kill_switch_reason

            if sig.order_type == "MAKER_PAIR":
                return self._place_maker_pair_locked(sig, books, auto_exec=auto_exec)
            if sig.order_type == "MAKER":
                return self._place_maker_locked(sig, books, auto_exec=auto_exec)
            if sig.order_type == "TAKER":
                return self._place_taker_locked(sig, books, auto_exec=auto_exec)
            return self._reject_locked(sig, f"未知订单类型: {sig.order_type}", auto_exec=auto_exec)

    def _place_maker_locked(
        self, sig: SignalCard, books: dict[str, OrderBookSnapshot], auto_exec: bool = False
    ) -> tuple[bool, str]:
        book = books.get(sig.token_id) or self._latest_books.get(sig.token_id)
        if book is None:
            return self._reject_locked(sig, "缺少盘口快照，无法校验 postOnly", auto_exec=auto_exec)

        stale, age_sec = _is_book_stale(book)
        if stale:
            return self._reject_locked(
                sig, f"盘口快照过期 ({age_sec:.0f}s > {STALE_BOOK_MAX_AGE_SEC}s)", auto_exec=auto_exec
            )

        tick = max(float(sig.tick_size or TICK_SIZE), float(book.tick_size or TICK_SIZE))
        shares = round(float(sig.target_shares), 2)
        price = round(float(sig.limit_price), 4)
        cost = round(shares * price, 4)

        if not _is_valid_tick(price, tick):
            return self._reject_locked(
                sig, f"挂单价格 {price:.4f} 非最小跳动单位 {tick:.4f} 的整数倍", auto_exec=auto_exec
            )
        if shares < self.cfg.min_order_shares - 1e-6:
            return self._reject_locked(
                sig, f"份数 {shares:.2f} 低于最低要求 {self.cfg.min_order_shares:.0f} 份", auto_exec=auto_exec
            )
        if cost > self.cfg.max_trade_usd + 1e-6:
            return self._reject_locked(
                sig, f"单笔金额 ${cost:.2f} 超过上限 ${self.cfg.max_trade_usd:.2f}", auto_exec=auto_exec
            )
        if self._has_duplicate_locked(sig.condition_id, sig.side, sig.engine, sig.event_slug):
            return False, f"{sig.city} {sig.bucket_label} 已有同分桶活跃挂单或持仓"

        if book.best_ask is not None and price >= book.best_ask - 1e-9:
            return self._reject_locked(
                sig,
                f"postOnly 拒单: 挂单价 {price*100:.1f}¢ >= 卖一价 {book.best_ask*100:.1f}¢",
                auto_exec=auto_exec,
            )

        reserved, pos_cost, by_city, open_cnt = self._exposures_locked()
        city_key = _norm_city(sig.city)
        if open_cnt >= self.cfg.max_open_orders:
            return self._reject_locked(
                sig, f"活跃挂单数已达上限 ({open_cnt}/{self.cfg.max_open_orders})", auto_exec=auto_exec
            )
        if by_city.get(city_key, 0.0) + cost > self.cfg.max_city_exposure_usd + 1e-6:
            return self._reject_locked(
                sig,
                f"{sig.city} 敞口超限 (当前${by_city.get(city_key, 0.0):.2f} + ${cost:.2f} > ${self.cfg.max_city_exposure_usd:.2f})",
                auto_exec=auto_exec,
            )
        if reserved + pos_cost + cost > self.cfg.max_total_deployed_usd + 1e-6:
            return self._reject_locked(
                sig,
                f"总资金占用超限 (${reserved+pos_cost:.2f} + ${cost:.2f} > ${self.cfg.max_total_deployed_usd:.2f})",
                auto_exec=auto_exec,
            )

        cash = self.db.get_cash_usd(self.cfg.initial_bankroll_usd)
        if cost > cash + 1e-6:
            return self._reject_locked(sig, f"可用现金不足 (需${cost:.2f}，余${cash:.2f})", auto_exec=auto_exec)

        if book.best_bid is not None and price > book.best_bid + 1e-6:
            queue_ahead = 0.0
        else:
            queue_ahead = float(book.resting_bid_size_at(price))

        comp_tok = str(sig.complement_token_id or sig.pair_token_id or "").strip()
        entry_spread = round(
            float(sig.entry_spread) if sig.entry_spread > 0 else float(book.spread or 0.0), 4
        )
        now_dt = dt.datetime.now(dt.timezone.utc)
        ttl = int(self.cfg.e2_order_ttl_sec)
        exp_dt = now_dt + dt.timedelta(seconds=ttl)
        cap_iso = str(getattr(sig, "expires_cap_iso", "") or "").strip()
        if cap_iso:
            cap_dt = _parse_iso(cap_iso)
            if cap_dt is not None:
                cap_dt = cap_dt.astimezone(dt.timezone.utc)
                if cap_dt <= now_dt:
                    return self._reject_locked(sig, "已超过该场次防毒流截止时刻", auto_exec=auto_exec)
                exp_dt = min(exp_dt, cap_dt)
        expires_at = exp_dt.isoformat(timespec="seconds")
        order_id = f"ORD-{uuid.uuid4().hex[:10].upper()}"
        new_cash = round(cash - cost, 4)

        with self.db.transaction():
            self.db.set_cash_usd(new_cash)
            self.db.insert_order(
                {
                    "order_id": order_id,
                    "created_at": now_dt.isoformat(timespec="seconds"),
                    "updated_at": now_dt.isoformat(timespec="seconds"),
                    "engine": sig.engine,
                    "mode": "SHADOW",
                    "order_type": "MAKER",
                    "event_slug": sig.event_slug,
                    "event_title": sig.event_title,
                    "city": sig.city,
                    "condition_id": sig.condition_id,
                    "market_id": sig.market_id,
                    "bucket_label": sig.bucket_label,
                    "token_id": sig.token_id,
                    "side": sig.side,
                    "limit_price": price,
                    "shares": shares,
                    "queue_ahead_shares": round(queue_ahead, 2),
                    "queue_initial_shares": round(queue_ahead, 2),
                    "est_fee_usd": 0.0,
                    "reserved_usd": cost,
                    "status": "OPEN_ORDER",
                    "fill_price": None,
                    "fill_fee_usd": 0.0,
                    "pair_group_id": "",
                    "p_model": sig.p_cal,
                    "p_market": sig.p_market,
                    "p_ens": float(sig.p_ens),
                    "reason_cn": sig.reason_cn,
                    "ttl_sec": ttl,
                    "expires_at": expires_at,
                    "complement_token_id": comp_tok,
                    "tick_size": tick,
                    "entry_spread": entry_spread,
                }
            )
            self.db.log_action(
                engine=sig.engine,
                action="PLACE_MAKER",
                city=sig.city,
                bucket_label=sig.bucket_label,
                side=sig.side,
                shares=shares,
                price=price,
                amount_usd=cost,
                fee_usd=0.0,
                cash_after=new_cash,
                detail_cn=f"挂单 {order_id} | 排队前置 {queue_ahead:.1f} 份 | {sig.reason_cn}",
            )
            self._active_order_tokens.add(sig.token_id)
            if comp_tok:
                self._active_order_tokens.add(comp_tok)

        return True, f"已挂单 {order_id} ({sig.city} {sig.bucket_label} {sig.side} {shares:.2f}@{price*100:.1f}¢)"

    def _place_taker_locked(
        self, sig: SignalCard, books: dict[str, OrderBookSnapshot], auto_exec: bool = False
    ) -> tuple[bool, str]:
        book = books.get(sig.token_id) or self._latest_books.get(sig.token_id)
        if book is None or not book.asks:
            return self._reject_locked(sig, "缺少卖盘L2深度，无法吃单", auto_exec=auto_exec)

        stale, age_sec = _is_book_stale(book)
        if stale:
            return self._reject_locked(
                sig, f"盘口快照过期 ({age_sec:.0f}s > {STALE_BOOK_MAX_AGE_SEC}s)", auto_exec=auto_exec
            )

        shares = round(float(sig.target_shares), 2)
        if shares < self.cfg.min_order_shares - 1e-6:
            return self._reject_locked(
                sig, f"份数 {shares:.2f} 低于最低要求 {self.cfg.min_order_shares:.0f} 份", auto_exec=auto_exec
            )

        sorted_asks = sorted(book.asks, key=lambda lv: lv.price)
        rem = shares
        raw_cost = 0.0
        for lv in sorted_asks:
            if rem <= 1e-9:
                break
            take = min(rem, float(lv.size))
            raw_cost += take * float(lv.price)
            rem -= take
        if rem > 1e-6:
            avail = shares - rem
            return self._reject_locked(
                sig, f"卖盘L2深度不足 (需{shares:.2f}份，仅{avail:.2f}份)", auto_exec=auto_exec
            )

        vwap = round(raw_cost / shares, 4)
        fee = calc_weather_taker_fee(shares, vwap)
        if sig.engine == ENGINE_METAR_ARB:
            fee_per_sh = calc_weather_taker_fee(1.0, vwap)
            if (1.0 - vwap - fee_per_sh) < self.cfg.e1_min_edge:
                return self._reject_locked(
                    sig,
                    f"VWAP滑点后净优势不足 (VWAP={vwap*100:.2f}¢, 费={fee_per_sh*100:.2f}¢)",
                    auto_exec=auto_exec,
                )

        total_cost = round(raw_cost + fee, 4)
        if total_cost > self.cfg.max_trade_usd + 1e-6:
            return self._reject_locked(
                sig, f"含费总额 ${total_cost:.2f} 超过单笔上限 ${self.cfg.max_trade_usd:.2f}", auto_exec=auto_exec
            )
        if self._has_duplicate_locked(sig.condition_id, sig.side, sig.engine, sig.event_slug):
            return False, f"{sig.city} {sig.bucket_label} 已有同分桶活跃挂单或持仓"

        reserved, pos_cost, by_city, _ = self._exposures_locked()
        city_key = _norm_city(sig.city)
        if by_city.get(city_key, 0.0) + total_cost > self.cfg.max_city_exposure_usd + 1e-6:
            return self._reject_locked(
                sig,
                f"{sig.city} 敞口超限 (当前${by_city.get(city_key, 0.0):.2f} + ${total_cost:.2f} > ${self.cfg.max_city_exposure_usd:.2f})",
                auto_exec=auto_exec,
            )
        if reserved + pos_cost + total_cost > self.cfg.max_total_deployed_usd + 1e-6:
            return self._reject_locked(
                sig,
                f"总资金占用超限 (${reserved+pos_cost:.2f} + ${total_cost:.2f} > ${self.cfg.max_total_deployed_usd:.2f})",
                auto_exec=auto_exec,
            )

        cash = self.db.get_cash_usd(self.cfg.initial_bankroll_usd)
        if total_cost > cash + 1e-6:
            return self._reject_locked(sig, f"可用现金不足 (需${total_cost:.2f}，余${cash:.2f})", auto_exec=auto_exec)

        tick = max(float(sig.tick_size or TICK_SIZE), float(book.tick_size or TICK_SIZE))
        comp_tok = str(sig.complement_token_id or sig.pair_token_id or "").strip()
        entry_spread = round(
            float(sig.entry_spread) if sig.entry_spread > 0 else float(book.spread or 0.0), 4
        )
        cur_px = book.best_bid if book.best_bid is not None else vwap
        now = utc_now_iso()
        order_id = f"ORD-{uuid.uuid4().hex[:10].upper()}"
        pos_id = f"POS-{uuid.uuid4().hex[:10].upper()}"
        new_cash = round(cash - total_cost, 4)

        with self.db.transaction():
            self.db.set_cash_usd(new_cash)
            self.db.insert_order(
                {
                    "order_id": order_id,
                    "created_at": now,
                    "updated_at": now,
                    "engine": sig.engine,
                    "mode": "SHADOW",
                    "order_type": "TAKER",
                    "event_slug": sig.event_slug,
                    "event_title": sig.event_title,
                    "city": sig.city,
                    "condition_id": sig.condition_id,
                    "market_id": sig.market_id,
                    "bucket_label": sig.bucket_label,
                    "token_id": sig.token_id,
                    "side": sig.side,
                    "limit_price": sig.limit_price,
                    "shares": shares,
                    "queue_ahead_shares": 0.0,
                    "queue_initial_shares": 0.0,
                    "est_fee_usd": fee,
                    "reserved_usd": 0.0,
                    "status": "FILLED",
                    "fill_price": vwap,
                    "fill_fee_usd": fee,
                    "pair_group_id": "",
                    "p_model": sig.p_cal,
                    "p_market": sig.p_market,
                    "reason_cn": sig.reason_cn,
                    "ttl_sec": 0,
                    "expires_at": "",
                    "complement_token_id": comp_tok,
                    "tick_size": tick,
                    "entry_spread": entry_spread,
                }
            )
            self.db.insert_position(
                {
                    "pos_id": pos_id,
                    "opened_at": now,
                    "closed_at": "",
                    "engine": sig.engine,
                    "mode": "SHADOW",
                    "event_slug": sig.event_slug,
                    "event_title": sig.event_title,
                    "city": sig.city,
                    "condition_id": sig.condition_id,
                    "market_id": sig.market_id,
                    "bucket_label": sig.bucket_label,
                    "token_id": sig.token_id,
                    "side": sig.side,
                    "shares": shares,
                    "entry_price": vwap,
                    "entry_fee_usd": fee,
                    "cost_usd": total_cost,
                    "current_price": round(float(cur_px), 4),
                    "status": "OPEN",
                    "payout_usd": 0.0,
                    "exit_fee_usd": 0.0,
                    "pnl_usd": 0.0,
                    "pair_group_id": "",
                    "p_model": sig.p_cal,
                    "p_market": sig.p_market,
                    "note_cn": sig.reason_cn,
                    "entry_spread": entry_spread,
                }
            )
            self.db.log_action(
                engine=sig.engine,
                action="FILL_TAKER",
                city=sig.city,
                bucket_label=sig.bucket_label,
                side=sig.side,
                shares=shares,
                price=vwap,
                amount_usd=total_cost,
                fee_usd=fee,
                cash_after=new_cash,
                detail_cn=f"吃单成交 {pos_id} | VWAP {vwap*100:.2f}¢ | 费${fee:.4f} | {sig.reason_cn}",
            )
            self._open_pos_tokens.add(sig.token_id)

        return True, f"吃单成交 {pos_id} ({sig.city} {sig.bucket_label} {sig.side} {shares:.2f}@{vwap*100:.2f}¢)"

    def _place_maker_pair_locked(
        self, sig: SignalCard, books: dict[str, OrderBookSnapshot], auto_exec: bool = False
    ) -> tuple[bool, str]:
        y_book = books.get(sig.token_id) or self._latest_books.get(sig.token_id)
        n_book = books.get(sig.pair_token_id) or self._latest_books.get(sig.pair_token_id)
        if y_book is None or n_book is None:
            return self._reject_locked(sig, "缺少YES/NO双边盘口，无法挂双边沙盒单", auto_exec=auto_exec)

        for label, bk in (("YES", y_book), ("NO", n_book)):
            stale, age_sec = _is_book_stale(bk)
            if stale:
                return self._reject_locked(
                    sig, f"{label}盘口快照过期 ({age_sec:.0f}s > {STALE_BOOK_MAX_AGE_SEC}s)", auto_exec=auto_exec
                )

        y_tick = max(float(sig.tick_size or TICK_SIZE), float(y_book.tick_size or TICK_SIZE))
        n_tick = max(float(sig.tick_size or TICK_SIZE), float(n_book.tick_size or TICK_SIZE))
        shares = round(float(sig.target_shares), 2)
        y_px = round(float(sig.limit_price), 4)
        n_px = round(float(sig.pair_no_price), 4)
        y_cost = round(shares * y_px, 4)
        n_cost = round(shares * n_px, 4)
        total_cost = round(y_cost + n_cost, 4)

        if not _is_valid_tick(y_px, y_tick) or not _is_valid_tick(n_px, n_tick):
            return self._reject_locked(sig, "双边挂单价非最小跳动单位整数倍", auto_exec=auto_exec)
        if shares < self.cfg.min_order_shares - 1e-6:
            return self._reject_locked(
                sig, f"份数 {shares:.2f} 低于最低 {self.cfg.min_order_shares:.0f} 份", auto_exec=auto_exec
            )
        if total_cost > self.cfg.max_trade_usd + 1e-6:
            return self._reject_locked(
                sig,
                f"双边合成本超限 (YES ${y_cost:.2f} + NO ${n_cost:.2f} = ${total_cost:.2f} > ${self.cfg.max_trade_usd:.2f})",
                auto_exec=auto_exec,
            )
        if self._has_duplicate_locked(sig.condition_id, "YES+NO", ENGINE_MERGE_SANDBOX):
            return False, f"{sig.city} {sig.bucket_label} 已有沙盒双边挂单或持仓"

        if (y_book.best_ask is not None and y_px >= y_book.best_ask - 1e-9) or (
            n_book.best_ask is not None and n_px >= n_book.best_ask - 1e-9
        ):
            return self._reject_locked(sig, "双边 postOnly 拒单：至少一腿价格触及卖一", auto_exec=auto_exec)

        # Isolated Engine 3 pair limits (completely independent from main $12/$65/24 caps)
        active_pairs, active_cities = self._sandbox_active_pairs_locked()
        if len(active_pairs) >= self.cfg.e3_max_active_pairs:
            return self._reject_locked(
                sig,
                f"沙盒并发对数已达上限 ({len(active_pairs)}/{self.cfg.e3_max_active_pairs})",
                auto_exec=auto_exec,
            )
        city_key = _norm_city(sig.city)
        if city_key in active_cities:
            return self._reject_locked(
                sig, f"沙盒同城限制: {sig.city} 已有活跃双边对", auto_exec=auto_exec
            )

        sb_cash = self.db.get_sandbox_cash_usd(self.cfg.sandbox_bankroll_usd)
        if total_cost > sb_cash + 1e-6:
            return self._reject_locked(
                sig, f"沙盒可用现金不足 (双边需${total_cost:.2f}，余${sb_cash:.2f})", auto_exec=auto_exec
            )

        now_dt = dt.datetime.now(dt.timezone.utc)
        now_iso = now_dt.isoformat(timespec="seconds")
        ttl = int(self.cfg.e2_order_ttl_sec)
        expires_at = (now_dt + dt.timedelta(seconds=ttl)).isoformat(timespec="seconds")
        pair_group_id = f"PAIR-{uuid.uuid4().hex[:8].upper()}"
        new_sb_cash = round(sb_cash - total_cost, 4)
        pair_spread = round(
            float(sig.entry_spread)
            if sig.entry_spread > 0
            else max(float(y_book.spread or 0.0), float(n_book.spread or 0.0)),
            4,
        )

        with self.db.transaction():
            self.db.set_sandbox_cash_usd(new_sb_cash)
            for side, tok, comp_tok, px, cost, bk, tk_sz, sib_bk in (
                ("YES", sig.token_id, sig.pair_token_id, y_px, y_cost, y_book, y_tick, n_book),
                ("NO", sig.pair_token_id, sig.token_id, n_px, n_cost, n_book, n_tick, y_book),
            ):
                q = 0.0 if (bk.best_bid is not None and px > bk.best_bid + 1e-6) else float(bk.resting_bid_size_at(px))
                oid = f"ORD-{uuid.uuid4().hex[:10].upper()}"
                leg_spread = round(
                    float(sig.entry_spread)
                    if sig.entry_spread > 0
                    else max(float(sib_bk.spread or 0.0), pair_spread),
                    4,
                )
                self.db.insert_order(
                    {
                        "order_id": oid,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                        "engine": ENGINE_MERGE_SANDBOX,
                        "mode": "SHADOW",
                        "order_type": "MAKER",
                        "event_slug": sig.event_slug,
                        "event_title": sig.event_title,
                        "city": sig.city,
                        "condition_id": sig.condition_id,
                        "market_id": sig.market_id,
                        "bucket_label": sig.bucket_label,
                        "token_id": tok,
                        "side": side,
                        "limit_price": px,
                        "shares": shares,
                        "queue_ahead_shares": round(q, 2),
                        "queue_initial_shares": round(q, 2),
                        "est_fee_usd": 0.0,
                        "reserved_usd": cost,
                        "status": "OPEN_ORDER",
                        "fill_price": None,
                        "fill_fee_usd": 0.0,
                        "pair_group_id": pair_group_id,
                        "p_model": 1.0,
                        "p_market": sig.p_market if side == "YES" else (1.0 - sig.p_market),
                        "reason_cn": sig.reason_cn,
                        "ttl_sec": ttl,
                        "expires_at": expires_at,
                        "complement_token_id": comp_tok,
                        "tick_size": tk_sz,
                        "entry_spread": leg_spread,
                    }
                )
                self._active_order_tokens.add(tok)
                if comp_tok:
                    self._active_order_tokens.add(comp_tok)

            self.db.log_action(
                engine=ENGINE_MERGE_SANDBOX,
                action="PLACE_MAKER",
                city=sig.city,
                bucket_label=sig.bucket_label,
                side="YES+NO",
                shares=shares,
                price=round(y_px + n_px, 4),
                amount_usd=total_cost,
                fee_usd=0.0,
                cash_after=new_sb_cash,
                detail_cn=f"沙盒双边挂单 {pair_group_id} | YES {y_px*100:.1f}¢ + NO {n_px*100:.1f}¢ | {shares:.2f}份",
            )
        return True, f"已挂双边沙盒单 {pair_group_id} ({sig.city} {sig.bucket_label})"

    # ------------------------------------------------------------------
    # Fill simulation: FIFO trade prints & book crosses
    # ------------------------------------------------------------------
    def _fill_maker_order_locked(
        self, order: dict[str, Any], trigger_reason: str, *, fill_ts: str | None = None
    ) -> str:
        fill_px = float(order["limit_price"])
        shares = float(order["shares"])
        cost = round(float(order["reserved_usd"]), 4)
        now = fill_ts or utc_now_iso()
        pos_id = f"POS-{uuid.uuid4().hex[:10].upper()}"
        entry_spread = float(order.get("entry_spread") or 0.0)

        with self.db.transaction():
            filled = self.db.fill_order_if_open(order["order_id"], fill_px, 0.0)
            if filled is None:
                return ""
            self.db.insert_position(
                {
                    "pos_id": pos_id,
                    "opened_at": now,
                    "closed_at": "",
                    "engine": order["engine"],
                    "mode": order["mode"],
                    "event_slug": order["event_slug"],
                    "event_title": order["event_title"],
                    "city": order["city"],
                    "condition_id": order["condition_id"],
                    "market_id": order["market_id"],
                    "bucket_label": order["bucket_label"],
                    "token_id": order["token_id"],
                    "side": order["side"],
                    "shares": shares,
                    "entry_price": fill_px,
                    "entry_fee_usd": 0.0,
                    "cost_usd": cost,
                    "current_price": fill_px,
                    "status": "OPEN",
                    "payout_usd": 0.0,
                    "exit_fee_usd": 0.0,
                    "pnl_usd": 0.0,
                    "pair_group_id": order.get("pair_group_id", ""),
                    "p_model": order.get("p_model"),
                    "p_market": order.get("p_market"),
                    "note_cn": order.get("reason_cn", ""),
                    "entry_spread": entry_spread,
                }
            )
            if (
                order["engine"] == ENGINE_WEATHER_MAKER
                and order.get("p_model") is not None
                and order.get("p_market") is not None
            ):
                self.db.upsert_bss_sample(
                    pos_id=pos_id,
                    engine=order["engine"],
                    city=order["city"],
                    bucket_label=order["bucket_label"],
                    side=order["side"],
                    p_model=float(order["p_model"]),
                    p_market=float(order["p_market"]),
                    condition_id=order["condition_id"],
                    p_ens=float(order.get("p_ens") or 0.0),
                )

            cash = self._get_ledger_cash_locked(order["engine"])
            self.db.log_action(
                engine=order["engine"],
                action="FILL_MAKER",
                city=order["city"],
                bucket_label=order["bucket_label"],
                side=order["side"],
                shares=shares,
                price=fill_px,
                amount_usd=cost,
                fee_usd=0.0,
                cash_after=cash,
                detail_cn=f"Maker成交 {pos_id} ({trigger_reason}) | 0手续费",
            )

            pair_group_id = order.get("pair_group_id", "")
            extra = ""
            if order["engine"] == ENGINE_MERGE_SANDBOX and pair_group_id:
                extra = self._handle_pair_after_fill_locked(pair_group_id)

            self._rebuild_active_caches_locked()

        if extra:
            return f"Maker成交 {order['city']} {order['bucket_label']} {order['side']} -> {extra}"
        return f"Maker成交 {order['city']} {order['bucket_label']} {order['side']} {shares:.2f}@{fill_px*100:.1f}¢"

    def _merge_position_pair_locked(
        self,
        py: dict[str, Any],
        pn: dict[str, Any],
        note_prefix: str = "自动MERGE",
        pair_group_id: str = "",
    ) -> tuple[float, float]:
        """Merge matching YES and NO positions inside an active transaction, splitting leftover shares if unequal."""
        sh_y = float(py["shares"])
        sh_n = float(pn["shares"])
        merge_sh = round(min(sh_y, sh_n), 4)
        payout = round(merge_sh * 1.0, 4)

        cost_y = round(float(py["cost_usd"]) * (merge_sh / sh_y), 4)
        cost_n = round(float(pn["cost_usd"]) * (merge_sh / sh_n), 4)
        total_pnl = round(payout - (cost_y + cost_n), 4)
        pnl_y = round(total_pnl * 0.5, 4)
        pnl_n = round(total_pnl - pnl_y, 4)
        pay_y = round(cost_y + pnl_y, 4)
        pay_n = round(payout - pay_y, 4)
        now = utc_now_iso()

        def _finalize_or_split(pos: dict[str, Any], sh_total: float, m_cost: float, m_pay: float, m_pnl: float) -> None:
            if sh_total > merge_sh + 1e-6:
                rem_sh = round(sh_total - merge_sh, 4)
                rem_cost = round(float(pos["cost_usd"]) - m_cost, 4)
                orig_fee = float(pos.get("entry_fee_usd") or 0.0)
                m_fee = round(orig_fee * (merge_sh / sh_total), 4)
                rem_fee = round(orig_fee - m_fee, 4)
                self.db.update_position(
                    pos["pos_id"],
                    shares=rem_sh,
                    cost_usd=rem_cost,
                    entry_fee_usd=rem_fee,
                    status="OPEN",
                )
                split_id = f"POS-{uuid.uuid4().hex[:10].upper()}"
                self.db.insert_position(
                    {
                        "pos_id": split_id,
                        "opened_at": pos["opened_at"],
                        "closed_at": now,
                        "engine": pos["engine"],
                        "mode": pos["mode"],
                        "event_slug": pos["event_slug"],
                        "event_title": pos["event_title"],
                        "city": pos["city"],
                        "condition_id": pos["condition_id"],
                        "market_id": pos["market_id"],
                        "bucket_label": pos["bucket_label"],
                        "token_id": pos["token_id"],
                        "side": pos["side"],
                        "shares": merge_sh,
                        "entry_price": pos["entry_price"],
                        "entry_fee_usd": m_fee,
                        "cost_usd": m_cost,
                        "current_price": 1.0,
                        "status": "MERGED",
                        "payout_usd": m_pay,
                        "exit_fee_usd": 0.0,
                        "pnl_usd": m_pnl,
                        "pair_group_id": pos.get("pair_group_id", ""),
                        "p_model": pos.get("p_model"),
                        "p_market": pos.get("p_market"),
                        "note_cn": f"{note_prefix}(部分拆分)",
                        "entry_spread": float(pos.get("entry_spread") or 0.0),
                    }
                )
            else:
                self.db.update_position(
                    pos["pos_id"],
                    status="MERGED",
                    closed_at=now,
                    payout_usd=m_pay,
                    pnl_usd=m_pnl,
                    current_price=1.0,
                    note_cn=note_prefix,
                )

        _finalize_or_split(py, sh_y, cost_y, pay_y, pnl_y)
        _finalize_or_split(pn, sh_n, cost_n, pay_n, pnl_n)

        # Credit payouts to respective ledgers (identical when both are same engine)
        if py["engine"] == pn["engine"]:
            new_cash = round(self._get_ledger_cash_locked(py["engine"]) + payout, 4)
            self._set_ledger_cash_locked(py["engine"], new_cash)
        else:
            new_cash_y = round(self._get_ledger_cash_locked(py["engine"]) + pay_y, 4)
            self._set_ledger_cash_locked(py["engine"], new_cash_y)
            new_cash_n = round(self._get_ledger_cash_locked(pn["engine"]) + pay_n, 4)
            self._set_ledger_cash_locked(pn["engine"], new_cash_n)
            new_cash = new_cash_y

        # Cancel any remaining open sibling orders for merged positions
        pg_ids = {g for g in (pair_group_id, py.get("pair_group_id", ""), pn.get("pair_group_id", "")) if g}
        for pg in pg_ids:
            for sib in self.db.get_orders_by_pair(pg):
                if sib["status"] == "OPEN_ORDER":
                    self._cancel_order_locked(sib, f"{note_prefix}撤剩余挂单", cancel_siblings=False)

        self.db.log_action(
            engine=py["engine"],
            action="MERGE",
            city=py["city"],
            bucket_label=py["bucket_label"],
            side="YES+NO",
            shares=merge_sh,
            price=1.0,
            amount_usd=payout,
            fee_usd=0.0,
            pnl_usd=total_pnl,
            cash_after=new_cash,
            detail_cn=f"{note_prefix} {pair_group_id or py['condition_id']} | 回收${payout:.2f} | 净利${total_pnl:+.4f}",
        )
        return payout, total_pnl

    def _handle_pair_after_fill_locked(self, pair_group_id: str) -> str:
        positions = [
            p
            for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
            if p.get("pair_group_id") == pair_group_id
        ]
        orders = self.db.get_orders_by_pair(pair_group_id)
        open_orders = [o for o in orders if o["status"] == "OPEN_ORDER"]

        yes_pos = next((p for p in positions if p["side"] == "YES"), None)
        no_pos = next((p for p in positions if p["side"] == "NO"), None)

        if yes_pos is not None and no_pos is not None:
            _, total_pnl = self._merge_position_pair_locked(
                yes_pos, no_pos, note_prefix="双边齐成自动MERGE", pair_group_id=pair_group_id
            )
            return f"自动MERGE完成 净利${total_pnl:+.4f}"

        if len(positions) == 1:
            filled_p = positions[0]
            if filled_p["status"] != "ONE_LEGGED_EXPOSED":
                self.db.update_position(filled_p["pos_id"], status="ONE_LEGGED_EXPOSED")
                cash = self._get_ledger_cash_locked(filled_p["engine"])
                self.db.log_action(
                    engine=filled_p["engine"],
                    action="ONE_LEGGED",
                    city=filled_p["city"],
                    bucket_label=filled_p["bucket_label"],
                    side=filled_p["side"],
                    shares=float(filled_p["shares"]),
                    price=float(filled_p["entry_price"]),
                    amount_usd=float(filled_p["cost_usd"]),
                    cash_after=cash,
                    detail_cn=f"单腿暴露 {pair_group_id}，等待另一腿或触发超时/反穿强平",
                )
            if not open_orders:
                # Sibling order already dead/cancelled/expired -> unwind immediately!
                own_bk = self._latest_books.get(filled_p["token_id"])
                vwap_px, _ = _calc_bid_vwap(own_bk, float(filled_p["shares"]))
                exit_px = (
                    vwap_px
                    if vwap_px is not None
                    else (
                        float(own_bk.best_bid)
                        if (own_bk is not None and own_bk.best_bid is not None)
                        else max(0.01, float(filled_p["entry_price"]) - 0.03)
                    )
                )
                return self._unwind_position_locked(filled_p, exit_px, "对腿已失效，孤立单腿立即强平")
            return "单腿暴露等待对冲"
        return ""

    def _check_one_legged_risk_locked(self, books: dict[str, OrderBookSnapshot]) -> list[str]:
        events: list[str] = []
        exposed = self.db.get_positions(statuses=("ONE_LEGGED_EXPOSED",), limit=500)
        if not exposed:
            self._one_legged_pos_ids.clear()
            return events
        now_dt = dt.datetime.now(dt.timezone.utc)

        for pos in exposed:
            pair_group_id = pos.get("pair_group_id", "")
            orders = self.db.get_orders_by_pair(pair_group_id)
            sibling_orders = [o for o in orders if o["status"] == "OPEN_ORDER"]

            opened_dt = _parse_iso(pos.get("opened_at", ""))
            elapsed = (now_dt - opened_dt).total_seconds() if opened_dt else 0.0
            timed_out = elapsed > float(self.cfg.e3_one_leg_timeout_sec)
            orphan_dead = bool(pair_group_id) and not sibling_orders

            cross_hit = False
            cross_detail = ""
            if sibling_orders and elapsed >= _E3_GRACE_SEC:
                sib = sibling_orders[0]
                sib_bk = books.get(sib["token_id"]) or self._latest_books.get(sib["token_id"])
                if sib_bk is not None and sib_bk.best_ask is not None:
                    entry_spread = float(pos.get("entry_spread") or 0.0)
                    adverse_drift = (float(pos["entry_price"]) + float(sib_bk.best_ask)) - (1.0 + entry_spread)
                    if adverse_drift > float(self.cfg.e3_max_adverse_drift):
                        cross_hit = True
                        cross_detail = (
                            f"逆向漂移 {adverse_drift:.4f} > {self.cfg.e3_max_adverse_drift:.4f} "
                            f"(持仓{float(pos['entry_price']):.3f}+对腿卖一{float(sib_bk.best_ask):.3f}, 初始价差{entry_spread:.3f})"
                        )

            if orphan_dead or timed_out or cross_hit:
                if cross_hit:
                    reason = cross_detail
                elif orphan_dead:
                    reason = "对腿已撤单或过期，孤立单腿立即强平"
                else:
                    reason = f"单腿超时 ({elapsed:.0f}s > {self.cfg.e3_one_leg_timeout_sec}s)"

                with self.db.transaction():
                    for sib in sibling_orders:
                        self._cancel_order_locked(sib, f"单腿止损撤另一腿: {reason}", cancel_siblings=False)
                    own_bk = books.get(pos["token_id"]) or self._latest_books.get(pos["token_id"])
                    vwap_px, _ = _calc_bid_vwap(own_bk, float(pos["shares"]))
                    exit_px = (
                        vwap_px
                        if vwap_px is not None
                        else (
                            float(own_bk.best_bid)
                            if (own_bk is not None and own_bk.best_bid is not None)
                            else max(0.01, float(pos["entry_price"]) - 0.03)
                        )
                    )
                    msg = self._unwind_position_locked(pos, exit_px, reason)
                    events.append(msg)
                    self._rebuild_active_caches_locked()
        return events

    def _unwind_position_locked(
        self,
        pos: dict[str, Any],
        exit_px: float,
        reason: str,
        *,
        status: str = "UNWOUND",
        action: str = "UNWIND",
    ) -> str:
        shares = float(pos["shares"])
        exit_px = max(0.01, min(0.99, round(float(exit_px), 4)))
        exit_fee = calc_weather_taker_fee(shares, exit_px)
        proceeds = round(shares * exit_px - exit_fee, 4)
        pnl = round(proceeds - float(pos["cost_usd"]), 4)
        now = utc_now_iso()

        with self.db.transaction():
            self.db.update_position(
                pos["pos_id"],
                status=status,
                closed_at=now,
                current_price=exit_px,
                payout_usd=proceeds,
                exit_fee_usd=exit_fee,
                pnl_usd=pnl,
                note_cn=reason,
            )
            new_cash = round(self._get_ledger_cash_locked(pos["engine"]) + proceeds, 4)
            self._set_ledger_cash_locked(pos["engine"], new_cash)
            self.db.log_action(
                engine=pos["engine"],
                action=action,
                city=pos["city"],
                bucket_label=pos["bucket_label"],
                side=pos["side"],
                shares=shares,
                price=exit_px,
                amount_usd=proceeds,
                fee_usd=exit_fee,
                pnl_usd=pnl,
                cash_after=new_cash,
                detail_cn=f"{'手动平仓' if action == 'MANUAL_CLOSE' else '强平'} {pos['pos_id']} ({reason}) | VWAP {exit_px*100:.2f}¢ | 费${exit_fee:.4f} | 净PnL ${pnl:+.4f}",
            )
            if status == "UNWOUND" or action == "MANUAL_CLOSE":
                self._record_cooldown_locked(pos["engine"], pos["condition_id"], pos["side"])
            self._one_legged_pos_ids.discard(pos["pos_id"])

        prefix = "手动平仓" if action == "MANUAL_CLOSE" else "单腿止损"
        return f"{prefix} {pos['city']} {pos['bucket_label']} {pos['side']} PnL ${pnl:+.4f}"

    def on_trade_print(self, trade: TradePrint, *, replay_mode: bool = False) -> list[str]:
        """FIFO queue-aware Maker fill simulation driven by live or replayed CLOB trade prints."""
        if float(trade.size or 0.0) <= 0.0:
            return []
        trade_dt: dt.datetime | None = None
        if replay_mode:
            raw_ts = int(trade.timestamp_ms or 0)
            if raw_ts <= 0:
                return []
            ts_sec = float(raw_ts) / 1000.0 if raw_ts > 1e11 else float(raw_ts)
            trade_dt = dt.datetime.fromtimestamp(ts_sec, tz=dt.timezone.utc)

        events: list[str] = []
        with self._lock:
            if trade.token_id not in self._active_order_tokens:
                return []
            open_orders = [
                o
                for o in self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
                if o["token_id"] == trade.token_id or o.get("complement_token_id") == trade.token_id
            ]
            if not open_orders:
                self._rebuild_active_caches_locked()
                return []

            now_dt = dt.datetime.now(dt.timezone.utc)
            t_side = str(trade.side or "").strip().upper()
            t_px = float(trade.price)
            t_sz = float(trade.size)

            for o in open_orders:
                exp = _parse_iso(o.get("expires_at", ""))
                if replay_mode:
                    assert trade_dt is not None
                    created_dt = _parse_iso(o.get("created_at", ""))
                    if created_dt is not None and trade_dt <= created_dt:
                        continue
                    if exp is None or trade_dt >= exp:
                        continue
                else:
                    if exp is None or now_dt >= exp:
                        msg = self._cancel_order_locked(o, "挂单TTL到期或失效自动撤单", action="EXPIRE")
                        if msg:
                            events.append(msg)
                        continue

                limit_px = float(o["limit_price"])
                shares = float(o["shares"])
                min_fill_sz = min(shares, 1.0)
                fill_ts = trade_dt.isoformat(timespec="seconds") if (replay_mode and trade_dt is not None) else None
                is_direct = trade.token_id == o["token_id"]
                is_comp = bool(o.get("complement_token_id")) and trade.token_id == o.get("complement_token_id")

                if is_direct and t_px < limit_px - 1e-6 and t_sz >= min_fill_sz:
                    tag = "历史回放成交价击穿" if replay_mode else "成交价击穿"
                    events.append(
                        self._fill_maker_order_locked(
                            o,
                            f"{tag} {t_px*100:.1f}¢ < {limit_px*100:.1f}¢",
                            fill_ts=fill_ts,
                        )
                    )
                elif is_comp and t_side == "BUY" and t_px > (1.0 - limit_px) + 1e-6 and t_sz >= min_fill_sz:
                    tag = "历史回放镜像成交价击穿" if replay_mode else "镜像成交价击穿"
                    equiv_px = max(0.0, 1.0 - t_px)
                    events.append(
                        self._fill_maker_order_locked(
                            o,
                            f"{tag} {equiv_px*100:.1f}¢ < {limit_px*100:.1f}¢",
                            fill_ts=fill_ts,
                        )
                    )
                elif (is_direct and t_side == "SELL" and abs(t_px - limit_px) <= 1e-6) or (
                    is_comp and t_side == "BUY" and abs(round(1.0 - t_px, 4) - limit_px) <= 1e-4
                ):
                    new_q = float(o["queue_ahead_shares"]) - t_sz
                    if new_q <= -shares + 1e-9:
                        prefix = "历史回放" if replay_mode else ""
                        events.append(
                            self._fill_maker_order_locked(
                                o,
                                f"{prefix}同价{'镜像' if is_comp else ''}{limit_px*100:.1f}¢排队及自身份额消化完毕",
                                fill_ts=fill_ts,
                            )
                        )
                    else:
                        self.db.update_order(o["order_id"], queue_ahead_shares=round(new_q, 2))
        return events

    def on_book_update(self, book: OrderBookSnapshot) -> list[str]:
        """Check resting Maker orders for ask cross and Engine 3 one-legged risk."""
        events: list[str] = []
        with self._lock:
            self._update_book_if_newer_locked(book)
            if book.token_id not in self._active_order_tokens and not self._one_legged_pos_ids:
                return []

            if book.token_id in self._active_order_tokens:
                open_orders = [
                    o
                    for o in self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
                    if o["token_id"] == book.token_id
                ]
                now_dt = dt.datetime.now(dt.timezone.utc)
                for o in open_orders:
                    exp = _parse_iso(o.get("expires_at", ""))
                    if exp is None or now_dt >= exp:
                        msg = self._cancel_order_locked(o, "挂单TTL到期或失效自动撤单", action="EXPIRE")
                        if msg:
                            events.append(msg)
                        continue
                    limit_px = float(o["limit_price"])
                    shares = float(o["shares"])
                    if book.best_ask is not None and float(book.best_ask) <= limit_px + 1e-6:
                        avail = sum(
                            float(lv.size)
                            for lv in book.asks
                            if float(lv.price) <= limit_px + 1e-6
                        )
                        if avail >= shares - 1e-6:
                            events.append(
                                self._fill_maker_order_locked(
                                    o,
                                    f"盘口卖一穿越 {book.best_ask*100:.1f}¢ <= {limit_px*100:.1f}¢",
                                )
                            )

            if self._one_legged_pos_ids:
                events.extend(self._check_one_legged_risk_locked({book.token_id: book}))
        return events

    # ------------------------------------------------------------------
    # Housekeeping, Cancel, Manual actions, Settlement
    # ------------------------------------------------------------------
    def _cancel_order_locked(
        self,
        order: dict[str, Any],
        reason: str,
        action: str = "CANCEL",
        cancel_siblings: bool = True,
        apply_cooldown: bool = False,
    ) -> str:
        target_status = "EXPIRED" if action == "EXPIRE" else "CANCELLED"
        with self.db.transaction():
            cancelled = self.db.cancel_order_if_open(order["order_id"], target_status, reason)
            if cancelled is None:
                return ""
            self.db.update_order(order["order_id"], reserved_usd=0.0)
            refund = round(float(cancelled.get("reserved_usd") or 0.0), 4)
            new_cash = round(self._get_ledger_cash_locked(order["engine"]) + refund, 4)
            self._set_ledger_cash_locked(order["engine"], new_cash)
            self.db.log_action(
                engine=order["engine"],
                action=action,
                city=order["city"],
                bucket_label=order["bucket_label"],
                side=order["side"],
                shares=float(order["shares"]),
                price=float(order["limit_price"]),
                amount_usd=refund,
                cash_after=new_cash,
                detail_cn=f"{reason} ({order['order_id']})",
            )
            if apply_cooldown:
                self._record_cooldown_locked(order["engine"], order["condition_id"], order["side"])

            pg_id = str(order.get("pair_group_id") or "")
            if cancel_siblings and pg_id:
                sib_orders = [
                    o for o in self.db.get_orders_by_pair(pg_id) if o["status"] == "OPEN_ORDER"
                ]
                for sib in sib_orders:
                    self._cancel_order_locked(
                        sib,
                        f"联动撤另一腿: {reason}",
                        action=action,
                        cancel_siblings=False,
                        apply_cooldown=apply_cooldown,
                    )
                # If a single leg had already filled, unwind it so it never stays an orphan
                sib_pos = [
                    p
                    for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=500)
                    if p.get("pair_group_id") == pg_id
                ]
                if len(sib_pos) == 1:
                    sp = sib_pos[0]
                    if sp["status"] != "ONE_LEGGED_EXPOSED":
                        self.db.update_position(sp["pos_id"], status="ONE_LEGGED_EXPOSED")
                    own_bk = self._latest_books.get(sp["token_id"])
                    vwap_px, _ = _calc_bid_vwap(own_bk, float(sp["shares"]))
                    exit_px = (
                        vwap_px
                        if vwap_px is not None
                        else (
                            float(own_bk.best_bid)
                            if (own_bk is not None and own_bk.best_bid is not None)
                            else max(0.01, float(sp["entry_price"]) - 0.03)
                        )
                    )
                    self._unwind_position_locked(sp, exit_px, f"对腿撤销联动强平: {reason}")

            self._rebuild_active_caches_locked()

        return f"已撤销 {order['order_id']}，释放 ${refund:.2f}"

    def cancel_order(
        self, order_id: str, reason: str = "手动撤单", apply_cooldown: bool = True
    ) -> tuple[bool, str]:
        with self._lock:
            open_orders = self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
            target = next((o for o in open_orders if o["order_id"] == order_id), None)
            if target is None:
                return False, f"未找到活跃挂单 {order_id}"
            msg = self._cancel_order_locked(
                target, reason, cancel_siblings=True, apply_cooldown=apply_cooldown
            )
            if not msg:
                return False, f"挂单 {order_id} 已不在挂单队列"
            return True, msg

    def manual_merge_condition(self, condition_id: str) -> tuple[bool, str]:
        with self._lock, self.db.transaction():
            open_pos = [
                p
                for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
                if p["condition_id"] == condition_id
            ]
            yes_pos = [p for p in open_pos if p["side"] == "YES"]
            no_pos = [p for p in open_pos if p["side"] == "NO"]
            if not yes_pos or not no_pos:
                return False, "该分桶不同时持有 YES 和 NO，无法合并 MERGE"

            py, pn = yes_pos[0], no_pos[0]
            payout, total_pnl = self._merge_position_pair_locked(
                py, pn, note_prefix="手动MERGE", pair_group_id=""
            )
            self._rebuild_active_caches_locked()
            merge_sh = min(float(py["shares"]), float(pn["shares"]))
            return True, f"手动MERGE成功 ({merge_sh:.2f}份)，回收${payout:.2f}，净利${total_pnl:+.4f}"

    def manual_close_position(self, pos_id: str, book: OrderBookSnapshot | None = None) -> tuple[bool, str]:
        with self._lock:
            open_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
            pos = next((p for p in open_pos if p["pos_id"] == pos_id), None)
            if pos is None:
                return False, f"未找到持仓 {pos_id}"

            bk = book or self._latest_books.get(pos["token_id"])
            shares = float(pos["shares"])
            vwap_px, _ = _calc_bid_vwap(bk, shares)
            if vwap_px is None:
                return False, "买盘深度不足，无法按真实卖盘平仓"

            with self.db.transaction():
                pg_id = str(pos.get("pair_group_id") or "")
                if pg_id:
                    for sib in self.db.get_orders_by_pair(pg_id):
                        if sib["status"] == "OPEN_ORDER":
                            self._cancel_order_locked(
                                sib,
                                f"手动平仓撤对腿挂单 ({pos_id})",
                                cancel_siblings=False,
                                apply_cooldown=True,
                            )
                msg = self._unwind_position_locked(
                    pos, vwap_px, "手动市价平仓", status="CLOSED", action="MANUAL_CLOSE"
                )
                self._rebuild_active_caches_locked()
            return True, msg

    def settle_position(self, pos_id: str, won: bool, reason: str = "") -> tuple[bool, str]:
        with self._lock, self.db.transaction():
            open_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
            pos = next((p for p in open_pos if p["pos_id"] == pos_id), None)
            if pos is None:
                return False, f"未找到待结算持仓 {pos_id}"

            pg_id = str(pos.get("pair_group_id") or "")
            if pg_id:
                for sib in self.db.get_orders_by_pair(pg_id):
                    if sib["status"] == "OPEN_ORDER":
                        self._cancel_order_locked(
                            sib, f"合约已结算自动撤单 ({pos_id})", cancel_siblings=False
                        )

            shares = float(pos["shares"])
            payout = round(shares * 1.0, 4) if won else 0.0
            pnl = round(payout - float(pos["cost_usd"]), 4)
            now = utc_now_iso()
            status = "WON" if won else "LOST"
            action = "SETTLE_WON" if won else "SETTLE_LOST"

            self.db.update_position(
                pos_id,
                status=status,
                closed_at=now,
                current_price=1.0 if won else 0.0,
                payout_usd=payout,
                pnl_usd=pnl,
                note_cn=reason or ("结算胜出" if won else "结算归零"),
            )
            new_cash = round(self._get_ledger_cash_locked(pos["engine"]) + payout, 4)
            self._set_ledger_cash_locked(pos["engine"], new_cash)

            pos_side = str(pos["side"]).upper()
            winning_side = pos_side if won else ("NO" if pos_side == "YES" else "YES")
            self.db.settle_bss_sample(pos_id, 1 if won else 0)
            self.db.settle_bss_samples_by_condition(pos["condition_id"], winning_side)

            self.db.log_action(
                engine=pos["engine"],
                action=action,
                city=pos["city"],
                bucket_label=pos["bucket_label"],
                side=pos["side"],
                shares=shares,
                price=1.0 if won else 0.0,
                amount_usd=payout,
                fee_usd=0.0,
                pnl_usd=pnl,
                cash_after=new_cash,
                detail_cn=f"{reason or status} | 回收${payout:.2f} | 净PnL ${pnl:+.4f}",
            )
            self._rebuild_active_caches_locked()
            return True, f"已结算 {pos_id}: {status} (PnL ${pnl:+.4f})"

    def tick_housekeeping(
        self,
        books: dict[str, OrderBookSnapshot],
        *,
        skip_expire_cids: set[str] | None = None,
    ) -> list[str]:
        events: list[str] = []
        skip_cids = skip_expire_cids or set()
        with self._lock:
            for bk in books.values():
                self._update_book_if_newer_locked(bk)
            now_dt = dt.datetime.now(dt.timezone.utc)

            # 1) Expire timed-out resting Maker orders
            open_orders = self.db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
            for o in open_orders:
                if skip_cids and str(o.get("condition_id") or "") in skip_cids:
                    continue
                exp = _parse_iso(o.get("expires_at", ""))
                if exp is None or now_dt >= exp:
                    msg = self._cancel_order_locked(o, "挂单TTL到期自动撤单", action="EXPIRE")
                    if msg:
                        events.append(msg)

            # 2) Mark-to-market open positions at best_bid (true liquidation value)
            open_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
            mtm_updates: list[tuple[str, float]] = []
            for p in open_pos:
                bk = books.get(p["token_id"]) or self._latest_books.get(p["token_id"])
                if bk is not None and bk.best_bid is not None:
                    if _is_thin_book_noise(bk):
                        continue
                    px = round(float(bk.best_bid), 4)
                    if abs(px - float(p["current_price"])) > 1e-4:
                        mtm_updates.append((p["pos_id"], px))
            if mtm_updates:
                self.db.update_positions_prices_batch(mtm_updates)

            # 3) Check Engine 3 one-legged risk
            events.extend(self._check_one_legged_risk_locked(books))

            # 4) Daily loss circuit breaker (main shadow ledger only)
            summary = self._get_account_summary_locked(include_bss=False)
            if (not self.cfg.kill_switch_tripped) and summary["daily_pnl_usd"] <= -self.cfg.daily_loss_limit_usd:
                reason = (
                    f"当日亏损 ${summary['daily_pnl_usd']:.2f} 触发日内熔断 "
                    f"(-${self.cfg.daily_loss_limit_usd:.2f})"
                )
                self.db.log_action(
                    engine="SYSTEM",
                    action="DAILY_CB",
                    cash_after=summary["cash_usd"],
                    detail_cn=reason,
                )
                self.trip_kill_switch(reason)
                events.append(reason)
        return events

    # ------------------------------------------------------------------
    # Account Summary, Equity Curve & Graduation Gate
    # ------------------------------------------------------------------
    def _get_account_summary_locked(self, include_bss: bool = True) -> dict[str, Any]:
        with self.db._lock:
            # Main shadow ledger (strictly excludes isolated Engine 3 MERGE_SANDBOX)
            cash_usd = round(
                self.db.get_cash_usd(self.cfg.initial_bankroll_usd, read_only=self._read_only), 4
            )
            init_bankroll = float(
                self.db.get_shadow_initial_bankroll(
                    self.cfg.initial_bankroll_usd, read_only=self._read_only
                )
            )
            live_ord_sql = self.db.get_open_orders_summary_sql(exclude_engine=ENGINE_MERGE_SANDBOX)
            reserved_usd = round(float(live_ord_sql.get("reserved_usd", 0.0)), 4)
            open_orders_count = int(live_ord_sql.get("count", 0))

            live_pos_sql = self.db.get_positions_summary_sql(exclude_engine=ENGINE_MERGE_SANDBOX)
            all_pos_sql = self.db.get_positions_summary_sql()

            open_pos_all = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000)
            main_open_pos = [p for p in open_pos_all if p["engine"] != ENGINE_MERGE_SANDBOX]
            sb_open_pos = [p for p in open_pos_all if p["engine"] == ENGINE_MERGE_SANDBOX]

            def _mtm_px(pos: dict[str, Any]) -> float:
                bk = self._latest_books.get(pos["token_id"])
                if bk is not None and bk.best_bid is not None:
                    if bk.spread is not None and bk.spread > 0.25 and bk.best_bid <= 0.02:
                        return float(pos["current_price"])
                    return float(bk.best_bid)
                return float(pos["current_price"])

            pos_value_usd = round(sum(float(p["shares"]) * _mtm_px(p) for p in main_open_pos), 4)
            pos_cost_open = sum(float(p["cost_usd"]) for p in main_open_pos)
            unrealized_pnl_usd = round(pos_value_usd - pos_cost_open, 4)
            realized_pnl_usd = round(float(live_pos_sql.get("realized_pnl_usd", 0.0)), 4)

            equity_usd = round(cash_usd + reserved_usd + pos_value_usd, 4)
            total_pnl_usd = round(equity_usd - init_bankroll, 4)
            daily_start = self.db.get_daily_start_equity(equity_usd, read_only=self._read_only)
            daily_pnl_usd = round(equity_usd - daily_start, 4)

            peak = self.db.get_peak_equity(init_bankroll, read_only=self._read_only)
            if equity_usd > peak:
                peak = equity_usd
                if not self._read_only:
                    self.db.set_peak_equity(peak)
            drawdown_pct = round(max(0.0, (peak - equity_usd) / peak * 100.0), 2) if peak > 0 else 0.0

            stored_max_dd = float(self.db.get_max_drawdown_pct(0.0, read_only=self._read_only))
            hist_dd = float(self.db.get_max_historical_drawdown() or 0.0)
            all_time_max_dd = round(max(stored_max_dd, hist_dd, drawdown_pct), 2)
            if (not self._read_only) and all_time_max_dd > stored_max_dd + 1e-6:
                self.db.set_max_drawdown_pct(all_time_max_dd)

            win_count = int(live_pos_sql.get("won_count", 0))
            loss_count = int(live_pos_sql.get("lost_count", 0))
            settled_count = win_count + loss_count
            merge_count = int(all_pos_sql.get("merge_pairs", 0))
            one_legged_count = int(all_pos_sql.get("one_legged_count", 0))

            # Per-engine stats from SQL aggregate (zero truncation)
            by_eng = all_pos_sql.get("by_engine") or {}
            engine_stats: dict[str, dict[str, Any]] = {}
            for eng in (ENGINE_METAR_ARB, ENGINE_WEATHER_MAKER, ENGINE_MERGE_SANDBOX):
                er = by_eng.get(eng) or {}
                engine_stats[eng] = {
                    "trades": int(er.get("trades", 0)),
                    "wins": int(er.get("won_count", 0)),
                    "losses": int(er.get("lost_count", 0)),
                    "merges": int(er.get("merge_pairs", 0)),
                    "one_legged": int(er.get("one_legged_count", 0)),
                    "pnl_usd": round(float(er.get("realized_pnl_usd", 0.0)), 4),
                    "fees_usd": round(float(er.get("fees_usd", 0.0)), 4),
                }

            # Isolated Engine 3 Sandbox ledger metrics
            sb_cash_usd = round(
                self.db.get_sandbox_cash_usd(
                    self.cfg.sandbox_bankroll_usd, read_only=self._read_only
                ),
                4,
            )
            sb_init = float(
                self.db.get_sandbox_initial_bankroll(
                    self.cfg.sandbox_bankroll_usd, read_only=self._read_only
                )
            )
            sb_ord_sql = self.db.get_open_orders_summary_sql(only_engine=ENGINE_MERGE_SANDBOX)
            sb_reserved = round(float(sb_ord_sql.get("reserved_usd", 0.0)), 4)
            sb_pos_val = round(sum(float(p["shares"]) * _mtm_px(p) for p in sb_open_pos), 4)
            sb_equity_usd = round(sb_cash_usd + sb_reserved + sb_pos_val, 4)
            sb_pnl_usd = round(sb_equity_usd - sb_init, 4)
            sb_pairs, _ = self._sandbox_active_pairs_locked()

            bss_pct: float | None = None
            bss_samples = 0
            if include_bss:
                samples = self.db.get_bss_samples(engine=ENGINE_WEATHER_MAKER, settled_only=True)
                bss_pct, bss_samples = compute_brier_skill_score(samples)

            return {
                "cash_usd": cash_usd,
                "reserved_usd": reserved_usd,
                "pos_value_usd": pos_value_usd,
                "equity_usd": equity_usd,
                "realized_pnl_usd": realized_pnl_usd,
                "unrealized_pnl_usd": unrealized_pnl_usd,
                "total_pnl_usd": total_pnl_usd,
                "daily_pnl_usd": daily_pnl_usd,
                "peak_equity_usd": round(peak, 4),
                "drawdown_pct": drawdown_pct,
                "max_drawdown_pct": all_time_max_dd,
                "open_orders_count": open_orders_count,
                "open_positions_count": len(main_open_pos),
                "settled_count": settled_count,
                "win_count": win_count,
                "loss_count": loss_count,
                "merge_count": merge_count,
                "one_legged_count": one_legged_count,
                "engine_stats": engine_stats,
                "bss_pct": bss_pct,
                "bss_samples": bss_samples,
                "sandbox_cash_usd": sb_cash_usd,
                "sandbox_equity_usd": sb_equity_usd,
                "sandbox_pnl_usd": sb_pnl_usd,
                "sandbox_open_pairs": len(sb_pairs),
            }

    def get_account_summary(self) -> dict[str, Any]:
        with self._lock:
            return self._get_account_summary_locked(include_bss=True)

    def get_gate_status(self) -> GateStatus:
        with self._lock:
            summary = self._get_account_summary_locked(include_bss=True)
            live_settled = int(summary["settled_count"])
            live_realized = float(summary["realized_pnl_usd"])
            live_unrealized = float(summary["unrealized_pnl_usd"])
            live_total = float(summary["total_pnl_usd"])
            e2_bss_pct = summary["bss_pct"]
            e2_bss_samples = int(summary["bss_samples"])
            all_time_max_dd = float(summary["max_drawdown_pct"])

            settled_ok = live_settled >= GATE_MIN_SETTLED_TRADES
            net_pnl_ok = min(live_realized, live_total) > GATE_MIN_NET_PNL_USD
            bss_ok = (
                e2_bss_samples >= GATE_MIN_ENGINE2_BSS_SAMPLES
                and e2_bss_pct is not None
                and e2_bss_pct > GATE_MIN_ENGINE2_BSS
            )
            drawdown_ok = all_time_max_dd < GATE_MAX_DRAWDOWN_PCT

            return GateStatus(
                settled_count=live_settled,
                settled_target=GATE_MIN_SETTLED_TRADES,
                settled_ok=settled_ok,
                net_pnl_usd=round(min(live_realized, live_total), 4),
                net_pnl_ok=net_pnl_ok,
                engine2_bss_pct=e2_bss_pct,
                engine2_bss_samples=e2_bss_samples,
                bss_ok=bss_ok,
                max_drawdown_pct=round(all_time_max_dd, 2),
                max_drawdown_limit_pct=GATE_MAX_DRAWDOWN_PCT,
                drawdown_ok=drawdown_ok,
                engine2_bss_target=GATE_MIN_ENGINE2_BSS_SAMPLES,
                unrealized_pnl_usd=round(live_unrealized, 4),
                total_pnl_usd=round(live_total, 4),
                sandbox_pnl_usd=round(float(summary["sandbox_pnl_usd"]), 4),
            )

    def record_equity_snapshot(self) -> dict[str, Any]:
        with self._lock:
            s = self._get_account_summary_locked(include_bss=False)
            snap = {
                "ts": utc_now_iso(),
                "cash_usd": s["cash_usd"],
                "reserved_usd": s["reserved_usd"],
                "pos_value_usd": s["pos_value_usd"],
                "equity_usd": s["equity_usd"],
                "realized_pnl_usd": s["realized_pnl_usd"],
                "unrealized_pnl_usd": s["unrealized_pnl_usd"],
                "daily_pnl_usd": s["daily_pnl_usd"],
                "peak_equity_usd": s["peak_equity_usd"],
                "drawdown_pct": s["drawdown_pct"],
            }
            self.db.record_equity_snapshot(snap)
            return snap
