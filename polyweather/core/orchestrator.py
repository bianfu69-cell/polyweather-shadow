"""Background orchestrator coordinating Gamma/CLOB/METAR/Ensemble feeds, ShadowBroker, and Qt signals."""

from __future__ import annotations

import copy
import datetime as dt
import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from PySide6.QtCore import QObject, QTimer, Signal

from polyweather.cloud.runner import cancel_invalidated_e2_orders
from polyweather.cloud.sync_client import sync_cloud_to_local_db
from polyweather.config import (
    CLOUD_SYNC_DEFAULT_TAG,
    DB_PATH,
    ENGINE_MERGE_SANDBOX,
    EQUITY_SNAPSHOT_SEC,
    GAMMA_REFRESH_SEC,
    LOCAL_PREFS_PATH,
    METAR_REFRESH_SEC,
    SETTLEMENT_CHECK_SEC,
    STALE_BOOK_MAX_AGE_SEC,
    STRATEGY_TICK_SEC,
    RiskConfig,
)
from polyweather.core.calibration import calibrate_event_buckets, extract_ensemble_by_model
from polyweather.core.live_adapter import LiveClobAdapter
from polyweather.core.models import (
    GateStatus,
    OrderBookSnapshot,
    SignalCard,
    TradePrint,
    WeatherEventData,
)
from polyweather.core.shadow_broker import ShadowBroker
from polyweather.core.strategies import calc_weather_taker_fee, generate_signals
from polyweather.data_feeds.clob_rest import (
    configure_proxy,
    fetch_market_resolution,
    fetch_orderbooks_parallel,
    get_last_network_error,
)
from polyweather.data_feeds.clob_ws import ClobWebSocketWorker, LocalOrderBookStore
from polyweather.data_feeds.gamma_client import fetch_active_weather_events, get_last_gamma_error
from polyweather.data_feeds.metar_client import fetch_metar_batch, summarize_metar
from polyweather.data_feeds.station_meta import is_us_icao
from polyweather.data_feeds.weather_models import (
    compute_station_bias,
    fetch_nws_forecast,
    fetch_open_meteo_ensemble_batch,
    fetch_open_meteo_hourly_batch,
)
from polyweather.storage.db import TerminalDB
from polyweather.storage.local_prefs import (
    LocalPrefs,
    load_local_prefs,
    parse_github_repo,
    save_local_prefs,
)
from polyweather.storage.vault import LocalVault

try:
    _SUMMARIZE_PARAMS = set(inspect.signature(summarize_metar).parameters.keys())
except Exception:
    _SUMMARIZE_PARAMS = set()

try:
    _BIAS_PARAMS = set(inspect.signature(compute_station_bias).parameters.keys())
except Exception:
    _BIAS_PARAMS = set()

try:
    _NWS_PARAMS = set(inspect.signature(fetch_nws_forecast).parameters.keys())
except Exception:
    _NWS_PARAMS = set()


def _parse_date(date_str: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(date_str).strip())
    except ValueError:
        return None


def _station_tz(ev: WeatherEventData) -> dt.tzinfo:
    if getattr(ev, "tz_name", ""):
        try:
            return ZoneInfo(ev.tz_name)
        except Exception:
            pass
    return dt.timezone(dt.timedelta(seconds=int(ev.utc_offset_sec)))


def _select_balanced_events(
    events: list[WeatherEventData],
    *,
    max_total: int = 30,
    current_cap: int = 15,
    now_utc: dt.datetime | None = None,
) -> list[WeatherEventData]:
    """Select up to `max_total` events, balancing current/past (up to `current_cap`,
    preferring official METAR stations) with future events and filling leftovers by 24h volume.
    """
    if len(events) <= max_total:
        return sorted(events, key=lambda e: float(e.volume_24h or 0.0), reverse=True)

    ref_now = now_utc or dt.datetime.now(dt.timezone.utc)
    current_or_past: list[WeatherEventData] = []
    future: list[WeatherEventData] = []

    for ev in events:
        td = _parse_date(ev.target_date)
        local_today = ref_now.astimezone(_station_tz(ev)).date()
        if td is not None and td <= local_today:
            current_or_past.append(ev)
        else:
            future.append(ev)

    current_or_past.sort(
        key=lambda e: (1 if e.is_metar_official else 0, float(e.volume_24h or 0.0)),
        reverse=True,
    )
    future.sort(key=lambda e: float(e.volume_24h or 0.0), reverse=True)

    picked_current = current_or_past[:current_cap]
    rem_for_future = max(0, max_total - len(picked_current))
    picked_future = future[:rem_for_future]

    selected = picked_current + picked_future
    if len(selected) < max_total:
        selected_ids = {id(e) for e in selected}
        leftovers = sorted(
            (e for e in events if id(e) not in selected_ids),
            key=lambda e: float(e.volume_24h or 0.0),
            reverse=True,
        )
        selected.extend(leftovers[: max_total - len(selected)])

    selected.sort(key=lambda e: float(e.volume_24h or 0.0), reverse=True)
    return selected


def _call_summarize_metar(
    *,
    icao: str,
    is_official: bool,
    target_date: dt.date,
    unit: str,
    utc_offset_sec: int,
    metar_rows: list[dict[str, Any]],
    now_utc: dt.datetime,
    tz_name: str,
    fetch_window_start_utc: dt.datetime,
) -> Any:
    kwargs: dict[str, Any] = {
        "icao": icao,
        "is_official": is_official,
        "target_date": target_date,
        "unit": unit,
        "utc_offset_sec": utc_offset_sec,
        "metar_rows": metar_rows,
        "now_utc": now_utc,
    }
    if "tz_name" in _SUMMARIZE_PARAMS:
        kwargs["tz_name"] = tz_name
    if "fetch_window_start_utc" in _SUMMARIZE_PARAMS:
        kwargs["fetch_window_start_utc"] = fetch_window_start_utc
    return summarize_metar(**kwargs)


def _call_compute_station_bias(
    *,
    metar_rows: list[dict[str, Any]],
    hourly_utc: dict[str, Any] | None,
    utc_offset_sec: int,
    local_today: dt.date,
    temp_mode: str,
    prior_biases: list[float],
    tz_name: str,
    fetch_window_start_utc: dt.datetime,
) -> tuple[float, float, int]:
    kwargs: dict[str, Any] = {
        "metar_rows": metar_rows,
        "hourly_utc": hourly_utc,
        "unit": "C",
        "utc_offset_sec": utc_offset_sec,
        "temp_mode": temp_mode,
        "prior_biases": prior_biases,
    }
    if "local_today" in _BIAS_PARAMS:
        kwargs["local_today"] = local_today
    if "target_obs_date" in _BIAS_PARAMS:
        kwargs["target_obs_date"] = local_today
    if "tz_name" in _BIAS_PARAMS:
        kwargs["tz_name"] = tz_name
    if "fetch_window_start_utc" in _BIAS_PARAMS:
        kwargs["fetch_window_start_utc"] = fetch_window_start_utc
    return compute_station_bias(**kwargs)


def _unpack_ensemble(
    ens_json: dict[str, Any] | list[Any] | None,
    target_date: str,
    temp_mode: str,
) -> tuple[dict[str, list[float]], list[float], int]:
    if not ens_json:
        return {}, [], 0
    res = extract_ensemble_by_model(ens_json, target_date, temp_mode)
    if isinstance(res, dict):
        by_model = {str(k): [float(x) for x in (v or [])] for k, v in res.items()}
        healthy = sum(1 for v in by_model.values() if v)
        flat = [x for vals in by_model.values() for x in vals]
        return by_model, flat, healthy
    if isinstance(res, tuple) and len(res) >= 2:
        raw_m, healthy = res[0], int(res[1])
        if isinstance(raw_m, dict):
            by_model = {str(k): [float(x) for x in (v or [])] for k, v in raw_m.items()}
            flat = [x for vals in by_model.values() for x in vals]
            return by_model, flat, healthy
        flat = [float(x) for x in (raw_m or [])]
        return ({"ensemble": flat} if flat else {}), flat, healthy
    flat = [float(x) for x in (res or [])]
    return ({"ensemble": flat} if flat else {}), flat, (1 if flat else 0)


def _calibrate_ev_from_cache(
    ev: WeatherEventData,
    cached_ens: Any,
    books_now: dict[str, OrderBookSnapshot],
) -> None:
    if isinstance(cached_ens, tuple) and len(cached_ens) == 2:
        by_model_dict, flat_members = cached_ens
    elif isinstance(cached_ens, dict):
        by_model_dict = cached_ens
        flat_members = [x for vals in cached_ens.values() for x in (vals or [])]
    else:
        by_model_dict = {}
        flat_members = list(cached_ens or [])
    calibrate_event_buckets(
        ev, flat_members, books_now, model_groups=by_model_dict
    )


class TerminalOrchestrator(QObject):
    """Owns all live feeds, background refresh threads, timers, and broker coordination."""

    events_updated = Signal(list)
    signals_updated = Signal(list)
    account_updated = Signal(dict)
    gate_updated = Signal(object)
    log_updated = Signal()
    book_tick = Signal(str)
    ws_status = Signal(bool, str)
    feed_status = Signal(str)
    notification = Signal(str, str)
    equity_updated = Signal()
    live_order_result = Signal(bool, str)
    heartbeat_updated = Signal(dict)
    cloud_sync_status = Signal(str, str)  # state: OFF | SYNCING | OK | ERR, detail

    def __init__(
        self,
        db: TerminalDB,
        vault: LocalVault,
        parent: QObject | None = None,
        *,
        local_prefs_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.vault = vault
        if local_prefs_path is not None:
            self._local_prefs_path = Path(local_prefs_path)
        elif Path(db.db_path).resolve() == Path(DB_PATH).resolve():
            self._local_prefs_path = LOCAL_PREFS_PATH
        else:
            self._local_prefs_path = Path(db.db_path).parent / "local_prefs.json"

        self.local_prefs: LocalPrefs = load_local_prefs(self._local_prefs_path)
        self.cfg: RiskConfig = db.load_risk_config()
        self._apply_local_prefs_to_cfg(self.cfg)

        self.book_store = LocalOrderBookStore()
        self.broker = ShadowBroker(db, self.cfg)
        self.broker.set_read_only(self.is_cloud_sync_active())
        self.live_adapter = LiveClobAdapter(vault)
        self.ws_worker = ClobWebSocketWorker(self.book_store, self)

        self._state_lock = threading.RLock()
        self._refresh_op_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._workers_lock = threading.Lock()
        self._workers: set[threading.Thread] = set()
        self._broker_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pw-broker")

        self._events: list[WeatherEventData] = []
        self._signals: list[SignalCard] = []
        self._ens_members_cache: dict[str, Any] = {}
        self._paused: bool = False
        self._running: bool = False
        self._refreshing: bool = False
        self._metar_refreshing: bool = False
        self._settling: bool = False
        self._strategy_running: bool = False
        self._cloud_syncing: bool = False
        self._cloud_sync_gen: int = 0
        self._cloud_sync_cancel = threading.Event()
        self._live_inflight: set[str] = set()

        self._last_book_emit_by_tok: dict[str, float] = {}
        self._last_account_emit: float = 0.0
        self._equity_tick_count: int = 0
        self._emit_seq: int = 0
        self._notified_det_ids: set[str] = set()
        self._last_prune_mono: float = 0.0

        self._last_wall_ts: float = time.time()
        self._last_mono_ts: float = time.monotonic()
        self._wake_pause_until: float = 0.0

        self._hb_state: dict[str, tuple[str, str]] = {
            "ws": ("INIT", "等待连接"),
            "metar": ("INIT", "等待首轮拉取"),
            "nwp": ("INIT", "等待首轮拉取"),
        }

        self.ws_worker.connected_changed.connect(self._on_ws_connected_changed)
        self.ws_worker.book_updated.connect(self._on_ws_book_updated)
        self.ws_worker.trade_printed.connect(self._on_ws_trade_printed)
        self.ws_worker.error_occurred.connect(self._on_ws_error)

        self._strategy_timer = QTimer(self)
        self._strategy_timer.setInterval(STRATEGY_TICK_SEC * 1000)
        self._strategy_timer.timeout.connect(self._on_strategy_tick)

        self._gamma_timer = QTimer(self)
        self._gamma_timer.setInterval(GAMMA_REFRESH_SEC * 1000)
        self._gamma_timer.timeout.connect(self.refresh_now)

        self._metar_timer = QTimer(self)
        self._metar_timer.setInterval(METAR_REFRESH_SEC * 1000)
        self._metar_timer.timeout.connect(self._refresh_metar_bg)

        self._settlement_timer = QTimer(self)
        self._settlement_timer.setInterval(SETTLEMENT_CHECK_SEC * 1000)
        self._settlement_timer.timeout.connect(self._check_settlements_bg)

        self._equity_timer = QTimer(self)
        self._equity_timer.setInterval(EQUITY_SNAPSHOT_SEC * 1000)
        self._equity_timer.timeout.connect(self._on_equity_tick)

        self._cloud_sync_timer = QTimer(self)
        self._cloud_sync_timer.setInterval(max(30, int(self.local_prefs.cloud_sync_interval_sec)) * 1000)
        self._cloud_sync_timer.timeout.connect(lambda: self.sync_from_cloud_now(force=False))

    def _apply_local_prefs_to_cfg(self, cfg: RiskConfig) -> None:
        if self.is_cloud_sync_active():
            cfg.proxy_url = self.local_prefs.proxy_url
            cfg.minimize_to_tray = bool(self.local_prefs.minimize_to_tray)
            cfg.desktop_notifications = bool(self.local_prefs.desktop_notifications)
            cfg.trading_mode = "SHADOW"
        elif self.local_prefs.proxy_url:
            cfg.proxy_url = self.local_prefs.proxy_url

    def is_cloud_sync_active(self) -> bool:
        return bool(self.local_prefs.cloud_sync_enabled and self.local_prefs.cloud_sync_repo)

    def get_local_prefs(self) -> LocalPrefs:
        with self._state_lock:
            return LocalPrefs.from_dict(self.local_prefs.to_dict())

    def set_cloud_sync_settings(
        self,
        enabled: bool,
        repo: str,
        tag: str | None = None,
    ) -> tuple[bool, str]:
        norm_repo = parse_github_repo(repo)
        if enabled and not norm_repo:
            return False, "请输入有效的 GitHub 仓库（格式 owner/repo 或完整链接）"

        with self._state_lock:
            if enabled and self.cfg.trading_mode == "LIVE":
                return False, "当前处于 LIVE 实盘模式，请先切回 SHADOW 影子模式再开启云端同步"
            was_active = self.is_cloud_sync_active()
            self.local_prefs.cloud_sync_enabled = bool(enabled)
            if norm_repo:
                self.local_prefs.cloud_sync_repo = norm_repo
            if tag is not None:
                self.local_prefs.cloud_sync_tag = str(tag).strip() or CLOUD_SYNC_DEFAULT_TAG
            else:
                self.local_prefs.cloud_sync_tag = (
                    str(self.local_prefs.cloud_sync_tag or CLOUD_SYNC_DEFAULT_TAG).strip()
                    or CLOUD_SYNC_DEFAULT_TAG
                )
            if not was_active:
                self.local_prefs.proxy_url = str(self.cfg.proxy_url or self.local_prefs.proxy_url or "").strip()
                self.local_prefs.minimize_to_tray = bool(self.cfg.minimize_to_tray)
                self.local_prefs.desktop_notifications = bool(self.cfg.desktop_notifications)
            self._cloud_sync_gen += 1
            self._cloud_syncing = False
            self._cloud_sync_cancel.set()
            self._cloud_sync_cancel = threading.Event()
            save_local_prefs(self.local_prefs, self._local_prefs_path)
            interval_ms = max(30, int(self.local_prefs.cloud_sync_interval_sec)) * 1000
            active = self.is_cloud_sync_active()

        self._cloud_sync_timer.setInterval(interval_ms)
        if active:
            if not was_active:
                try:
                    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
                    self.db.export_snapshot(
                        self.db.db_path.parent / "backups" / f"pre_cloud_sync_{ts}.db"
                    )
                except Exception:
                    pass
            self.broker.set_read_only(True)
            with self._state_lock:
                self.cfg.trading_mode = "SHADOW"
            if self._running:
                self._settlement_timer.stop()
                self._equity_timer.stop()
                if not self._cloud_sync_timer.isActive():
                    self._cloud_sync_timer.start()
            self.sync_from_cloud_now(force=True)
            return True, f"已启用云端统一账本：{self.local_prefs.cloud_sync_repo}"

        self._cloud_sync_timer.stop()
        self.broker.set_read_only(False)
        if was_active:
            new_cfg = self.db.load_risk_config()
            with self._state_lock:
                if self.local_prefs.proxy_url:
                    new_cfg.proxy_url = self.local_prefs.proxy_url
                new_cfg.minimize_to_tray = bool(self.local_prefs.minimize_to_tray)
                new_cfg.desktop_notifications = bool(self.local_prefs.desktop_notifications)
                self.cfg = new_cfg
            self.broker.reload_from_db(new_cfg)
            try:
                self.broker.reconcile_on_startup()
            except Exception:
                pass
            self._sync_cfg_kill_switch()
            if self._running:
                if not self._settlement_timer.isActive():
                    self._settlement_timer.start()
                if not self._equity_timer.isActive():
                    self._equity_timer.start()
            self._emit_account_and_gate(force=True)
            self.log_updated.emit()
            self.equity_updated.emit()
        elif self._running:
            if not self._settlement_timer.isActive():
                self._settlement_timer.start()
            if not self._equity_timer.isActive():
                self._equity_timer.start()
        self.cloud_sync_status.emit("OFF", "本地独立运行模式")
        return True, "已切回本地独立运行模式"

    def sync_from_cloud_now(self, force: bool = False) -> None:
        with self._state_lock:
            if self._stop_event.is_set():
                return
            if not self.is_cloud_sync_active():
                self.cloud_sync_status.emit("OFF", "未启用云端同步")
                return
            if self._cloud_syncing:
                return
            self._cloud_syncing = True
            gen = self._cloud_sync_gen
            cancel_event = self._cloud_sync_cancel
            prefs_copy = LocalPrefs.from_dict(self.local_prefs.to_dict())
            eff_proxy = str(self.local_prefs.proxy_url or "").strip()

        self.cloud_sync_status.emit("SYNCING", f"正在拉取 {prefs_copy.cloud_sync_repo}...")

        def _should_apply() -> bool:
            with self._state_lock:
                return (
                    self.is_cloud_sync_active()
                    and self._cloud_sync_gen == gen
                    and not cancel_event.is_set()
                    and not self._stop_event.is_set()
                )

        def _apply_snapshot(tmp_db: Path) -> None:
            if not _should_apply():
                raise RuntimeError("云端同步状态已变更，跳过过期快照")
            new_cfg = self.broker.replace_db_from_snapshot(
                tmp_db,
                cfg_overlay=self._apply_local_prefs_to_cfg,
            )
            with self._state_lock:
                if not _should_apply():
                    raise RuntimeError("云端同步状态已变更，跳过过期快照")
                self.cfg = new_cfg

        def _worker() -> None:
            try:
                ok, changed, msg, status = sync_cloud_to_local_db(
                    self.db,
                    prefs_copy,
                    force=force,
                    prefs_path=self._local_prefs_path,
                    proxy_url=eff_proxy,
                    persist_prefs=False,
                    should_apply=_should_apply,
                    apply_fn=_apply_snapshot,
                    stop_event=cancel_event,
                    retries=2,
                )
                with self._state_lock:
                    if self._cloud_sync_gen != gen or not self.is_cloud_sync_active():
                        return
                    if ok:
                        self.local_prefs.last_synced_sha256 = prefs_copy.last_synced_sha256
                        self.local_prefs.last_synced_at = prefs_copy.last_synced_at
                        self.local_prefs.last_cloud_run_at = prefs_copy.last_cloud_run_at
                        if changed:
                            save_local_prefs(self.local_prefs, self._local_prefs_path)

                if ok:
                    if changed:
                        self._sync_cfg_kill_switch()
                        self._emit_account_and_gate(force=True)
                        self.log_updated.emit()
                        self.equity_updated.emit()
                        if self._running:
                            self._refresh_ws_subscriptions_for_exposure()
                    cloud_ts = str((status or {}).get("updated_at") or prefs_copy.last_cloud_run_at or "")
                    short_ts = cloud_ts.replace("T", " ").replace("+00:00", " UTC")[:20] if cloud_ts else "刚刚"
                    detail = f"{'已更新' if changed else '已是最新'} · 云端 {short_ts}"
                    self.cloud_sync_status.emit("OK", detail)
                    self.feed_status.emit(f"☁ 云端账本同步完成：{detail}")
                else:
                    self.cloud_sync_status.emit("ERR", msg)
                    self.feed_status.emit(f"☁ 云端同步失败：{msg}")
            except Exception as exc:
                with self._state_lock:
                    if self._cloud_sync_gen != gen or not self.is_cloud_sync_active():
                        return
                err_txt = f"云端同步异常: {exc}"
                self.cloud_sync_status.emit("ERR", err_txt)
                self.feed_status.emit(f"☁ {err_txt}")
            finally:
                with self._state_lock:
                    if self._cloud_sync_gen == gen:
                        self._cloud_syncing = False

        self._spawn_worker(_worker, name="pw-cloud-sync")

    def _refresh_ws_subscriptions_for_exposure(self) -> None:
        try:
            with self._state_lock:
                primary_tokens: list[str] = []
                for ev in self._events:
                    for b in ev.buckets:
                        if b.yes_token_id:
                            primary_tokens.append(b.yes_token_id)
                        if b.no_token_id:
                            primary_tokens.append(b.no_token_id)
            exposure_tokens = self._active_exposure_tokens()
            missing_tokens = [
                tok for tok in exposure_tokens if self.book_store.get_book(tok) is None
            ]
            if missing_tokens and not self._stop_event.is_set():
                rest_books = fetch_orderbooks_parallel(missing_tokens, max_workers=10)
                for snap in rest_books.values():
                    self.book_store.set_snapshot(snap)
                    self.broker.update_book_cache_only(snap)
            sub_tokens = list(dict.fromkeys(primary_tokens + exposure_tokens))
            if sub_tokens:
                self.ws_worker.set_tokens(sub_tokens)
            self._emit_account_and_gate(force=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Thread helper
    # ------------------------------------------------------------------
    def _spawn_worker(self, target: Any, name: str, args: tuple[Any, ...] = ()) -> None:
        def _runner() -> None:
            try:
                target(*args)
            finally:
                cur = threading.current_thread()
                with self._workers_lock:
                    self._workers.discard(cur)

        t = threading.Thread(target=_runner, name=name, daemon=True)
        with self._workers_lock:
            self._workers.add(t)
        t.start()

    def _sync_cfg_kill_switch(self) -> None:
        with self._state_lock:
            self.cfg.kill_switch_tripped = self.broker.cfg.kill_switch_tripped
            self.cfg.kill_switch_reason = self.broker.cfg.kill_switch_reason

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._running:
            return
        self._stop_event.clear()
        with self._state_lock:
            self._cloud_sync_cancel = threading.Event()
        self._running = True
        self._last_wall_ts = time.time()
        self._last_mono_ts = time.monotonic()

        if self.cfg.proxy_url:
            configure_proxy(self.cfg.proxy_url)
            if hasattr(self.ws_worker, "set_proxy"):
                self.ws_worker.set_proxy(self.cfg.proxy_url)

        if self.is_cloud_sync_active():
            self._emit_account_and_gate(force=True)
            self.equity_updated.emit()
            self.heartbeat_updated.emit(dict(self._hb_state))
            self.ws_worker.start()
            self._strategy_timer.start()
            self._gamma_timer.start()
            self._metar_timer.start()
            self._cloud_sync_timer.start()
            self.sync_from_cloud_now(force=True)
            self.refresh_now()
            return

        # Reconcile persisted orders/positions & settle overdue contracts BEFORE WS & auto-exec
        anomalies = self.broker.reconcile_on_startup()
        if anomalies:
            self.feed_status.emit(f"启动对账提示: {anomalies[0]}")
        self.broker.tick_housekeeping({})
        self._sync_cfg_kill_switch()

        self.db.log_action(
            engine="SYSTEM",
            action="SYSTEM",
            cash_after=self.db.get_cash_usd(self.cfg.initial_bankroll_usd),
            detail_cn="PolyWeather 终端启动，已完成账本对账，正在连接实时盘口与气象数据源。",
        )
        self._emit_account_and_gate(force=True)
        self.broker.record_equity_snapshot()
        self.equity_updated.emit()
        self.heartbeat_updated.emit(dict(self._hb_state))

        self._check_settlements_bg()

        self.ws_worker.start()
        self._strategy_timer.start()
        self._gamma_timer.start()
        self._metar_timer.start()
        self._settlement_timer.start()
        self._equity_timer.start()

        self.refresh_now()

    def stop(self) -> None:
        self._stop_event.set()
        with self._state_lock:
            self._cloud_sync_gen += 1
            self._cloud_syncing = False
            self._cloud_sync_cancel.set()
        if not self._running:
            self._broker_exec.shutdown(wait=True, cancel_futures=True)
            return
        self._running = False
        for t in (
            self._strategy_timer,
            self._gamma_timer,
            self._metar_timer,
            self._settlement_timer,
            self._equity_timer,
            self._cloud_sync_timer,
        ):
            t.stop()

        self.ws_worker.stop()
        self.ws_worker.wait(5000)

        self._broker_exec.shutdown(wait=True, cancel_futures=True)
        with self._workers_lock:
            workers = list(self._workers)
        deadline = time.monotonic() + 2.5
        for w in workers:
            rem = max(0.05, deadline - time.monotonic())
            if w.is_alive():
                w.join(timeout=rem)

    # ------------------------------------------------------------------
    # Read-only state accessors
    # ------------------------------------------------------------------
    def get_events(self) -> list[WeatherEventData]:
        with self._state_lock:
            return list(self._events)

    def get_signals(self) -> list[SignalCard]:
        with self._state_lock:
            return list(self._signals)

    def get_book(self, token_id: str) -> OrderBookSnapshot | None:
        return self.book_store.get_book(token_id)

    def get_all_books(self) -> dict[str, OrderBookSnapshot]:
        return self.book_store.get_all_books()

    def get_account_summary(self) -> dict[str, Any]:
        return self.broker.get_account_summary()

    def get_gate_status(self) -> GateStatus:
        return self.broker.get_gate_status()

    def is_paused(self) -> bool:
        with self._state_lock:
            return self._paused

    # ------------------------------------------------------------------
    # Controls & actions invoked by UI
    # ------------------------------------------------------------------
    def set_paused(self, paused: bool) -> None:
        with self._state_lock:
            self._paused = bool(paused)
        state_cn = "已暂停自动模拟下单" if paused else "已恢复自动模拟下单"
        self.feed_status.emit(state_cn)
        if not self.is_cloud_sync_active():
            self.db.log_action(
                engine="SYSTEM",
                action="SYSTEM",
                cash_after=self.db.get_cash_usd(self.cfg.initial_bankroll_usd),
                detail_cn=state_cn,
            )
        self.log_updated.emit()

    def update_config(self, cfg: RiskConfig) -> None:
        cloud_active = self.is_cloud_sync_active()
        with self._state_lock:
            old_proxy = self.cfg.proxy_url
            new_proxy = str(cfg.proxy_url or "").strip()
            new_tray = bool(cfg.minimize_to_tray)
            new_notify = bool(cfg.desktop_notifications)
            proxy_changed = new_proxy != str(old_proxy or "")

            self.local_prefs.proxy_url = new_proxy
            self.local_prefs.minimize_to_tray = new_tray
            self.local_prefs.desktop_notifications = new_notify
            save_local_prefs(self.local_prefs, self._local_prefs_path)

            if cloud_active:
                self.cfg.proxy_url = new_proxy
                self.cfg.minimize_to_tray = new_tray
                self.cfg.desktop_notifications = new_notify
            else:
                cfg.kill_switch_tripped = self.broker.cfg.kill_switch_tripped
                cfg.kill_switch_reason = self.broker.cfg.kill_switch_reason
                cfg.clamp_bounds()
                self.cfg = cfg

        if not cloud_active:
            self.broker.update_config(self.cfg)
        if proxy_changed:
            configure_proxy(new_proxy)
            if hasattr(self.ws_worker, "set_proxy"):
                self.ws_worker.set_proxy(new_proxy)

        self._emit_account_and_gate(force=True)
        self.log_updated.emit()
        self._spawn_worker(
            self._recompute_signals_and_maybe_execute,
            name="pw-config-recompute",
            args=(False,),
        )

    def trip_kill_switch(self, reason: str = "用户手动触发急停") -> None:
        self.broker.trip_kill_switch(reason)
        self._sync_cfg_kill_switch()
        self._emit_account_and_gate(force=True)
        self.log_updated.emit()
        if self.cfg.desktop_notifications:
            self.notification.emit("PolyWeather 全局急停", reason)

        try:
            has_vault = bool(self.vault.load_credentials())
        except Exception:
            has_vault = False
        if has_vault or self.cfg.trading_mode == "LIVE":
            def _cancel_live_all() -> None:
                try:
                    ok, msg = self.live_adapter.cancel_all()
                except Exception as exc:
                    ok, msg = False, f"实盘全撤异常: {exc}"
                self.db.log_action(
                    engine="SYSTEM",
                    action="KILL_SWITCH" if ok else "SYSTEM",
                    detail_cn=f"[LIVE] 急停撤单结果: {msg}",
                )
                self.log_updated.emit()

            self._spawn_worker(_cancel_live_all, name="pw-live-cancel-all")

    def reset_kill_switch(self) -> None:
        self.broker.reset_kill_switch()
        self._sync_cfg_kill_switch()
        self._emit_account_and_gate(force=True)
        self.log_updated.emit()

    def execute_shadow_signal(self, sig: SignalCard) -> tuple[bool, str]:
        books = self.book_store.get_all_books()
        ok, msg = self.broker.place_signal(sig, books, auto_exec=False)
        self._sync_cfg_kill_switch()
        self._emit_account_and_gate(force=True)
        self.log_updated.emit()
        return ok, msg

    def execute_signal(self, sig: SignalCard) -> tuple[bool, str]:
        return self.execute_shadow_signal(sig)

    def execute_live_signal(self, sig: SignalCard, expected_price: float | None = None) -> None:
        with self._state_lock:
            if sig.signal_id in self._live_inflight:
                self.live_order_result.emit(False, f"信号 {sig.signal_id} 实盘提交中，请勿重复操作")
                return
            self._live_inflight.add(sig.signal_id)
            cfg_copy = copy.deepcopy(self.cfg)

        def _run_live() -> None:
            ok = False
            msg = ""
            try:
                if cfg_copy.kill_switch_tripped:
                    msg = f"全局急停中 ({cfg_copy.kill_switch_reason})，禁止实盘下单"
                elif cfg_copy.trading_mode != "LIVE":
                    msg = "当前为模拟盘模式 (SHADOW)，已拒绝实盘下单"
                elif sig.engine == ENGINE_MERGE_SANDBOX or sig.grade == "SANDBOX":
                    msg = "引擎三 (双边MERGE沙盒) 永久禁止实盘下单"
                elif sig.rejected_reason:
                    msg = sig.rejected_reason
                elif sig.target_shares < cfg_copy.min_order_shares - 1e-6:
                    msg = f"份数低于最低要求 ({cfg_copy.min_order_shares:.0f} 份)"
                elif sig.est_cost_usd > cfg_copy.max_trade_usd + 1e-6:
                    msg = f"单笔金额 ${sig.est_cost_usd:.2f} 超过上限 ${cfg_copy.max_trade_usd:.2f}"
                else:
                    bk = self.book_store.get_book(sig.token_id)
                    if bk is None or (not bk.bids and not bk.asks):
                        msg = "缺少最新L2盘口快照，已拒绝实盘下单"
                    else:
                        stale = False
                        if bk.timestamp_ms and bk.timestamp_ms > 0:
                            ts_ms = bk.timestamp_ms if bk.timestamp_ms > 1e11 else bk.timestamp_ms * 1000
                            age_s = (time.time() * 1000.0 - float(ts_ms)) / 1000.0
                            if age_s > STALE_BOOK_MAX_AGE_SEC:
                                stale = True
                                msg = f"盘口快照已滞后 {age_s:.0f}s，请刷新后重试"
                        if not stale:
                            ref_px = float(expected_price) if expected_price is not None else float(sig.limit_price)
                            if sig.order_type == "MAKER":
                                if bk.best_ask is not None and float(sig.limit_price) >= bk.best_ask - 1e-9:
                                    msg = f"postOnly越界: 最新卖一 {bk.best_ask*100:.1f}¢ <= 限价 {sig.limit_price*100:.1f}¢"
                                else:
                                    ok = True
                            elif sig.order_type == "TAKER":
                                if bk.best_ask is None:
                                    msg = "卖盘为空，无法吃单"
                                elif float(bk.best_ask) > ref_px + 0.015:
                                    msg = f"卖一滑点过大 ({ref_px*100:.1f}¢ -> {bk.best_ask*100:.1f}¢)"
                                else:
                                    fee_sh = calc_weather_taker_fee(1.0, float(bk.best_ask))
                                    if (1.0 - float(bk.best_ask) - fee_sh) < cfg_copy.e1_min_edge:
                                        msg = "实时吃单净优势已低于阈值"
                                    else:
                                        ok = True
                            else:
                                msg = f"不支持的实盘订单类型: {sig.order_type}"

                        if ok:
                            ok, msg = self.live_adapter.place_live_order(sig, cfg_copy)
            except Exception as exc:
                ok, msg = False, f"实盘下单异常: {exc}"
            finally:
                with self._state_lock:
                    self._live_inflight.discard(sig.signal_id)

            act = (
                "PLACE_MAKER"
                if (ok and sig.order_type == "MAKER")
                else ("PLACE_TAKER" if ok else "REJECT")
            )
            self.db.log_action(
                engine=sig.engine,
                action=act,
                city=sig.city,
                bucket_label=sig.bucket_label,
                side=sig.side,
                shares=sig.target_shares,
                price=sig.limit_price,
                amount_usd=sig.est_cost_usd,
                fee_usd=sig.est_fee_usd,
                detail_cn=f"[LIVE] {msg}",
            )
            self.log_updated.emit()
            self.live_order_result.emit(ok, msg)

        self._spawn_worker(_run_live, name="pw-live-order")

    def cancel_order(self, order_id: str) -> tuple[bool, str]:
        ok, msg = self.broker.cancel_order(order_id)
        self._emit_account_and_gate(force=True)
        self.log_updated.emit()
        return ok, msg

    def manual_merge_condition(self, condition_id: str) -> tuple[bool, str]:
        ok, msg = self.broker.manual_merge_condition(condition_id)
        self._emit_account_and_gate(force=True)
        self.log_updated.emit()
        return ok, msg

    def manual_close_position(self, pos_id: str) -> tuple[bool, str]:
        open_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=500)
        pos = next((p for p in open_pos if p["pos_id"] == pos_id), None)
        bk = self.book_store.get_book(pos["token_id"]) if pos else None
        ok, msg = self.broker.manual_close_position(pos_id, bk)
        self._emit_account_and_gate(force=True)
        self.log_updated.emit()
        return ok, msg

    def reset_shadow_account(self, initial_bankroll: float | None = None) -> None:
        self.broker.reset_shadow_account(initial_bankroll)
        with self._state_lock:
            self.cfg.initial_bankroll_usd = self.broker.cfg.initial_bankroll_usd
            self.cfg.kill_switch_tripped = False
            self.cfg.kill_switch_reason = ""
            self._notified_det_ids.clear()
        self.broker.record_equity_snapshot()
        self._emit_account_and_gate(force=True)
        self.equity_updated.emit()
        self.log_updated.emit()

    def test_live_connection(self) -> tuple[bool, str]:
        return self.live_adapter.test_connection()

    # ------------------------------------------------------------------
    # WebSocket & Timer slots
    # ------------------------------------------------------------------
    def _on_ws_connected_changed(self, ok: bool, detail: str) -> None:
        with self._state_lock:
            self._hb_state["ws"] = ("OK" if ok else "ERR", detail)
            hb_copy = dict(self._hb_state)
        self.ws_status.emit(ok, detail)
        self.heartbeat_updated.emit(hb_copy)

    def _on_ws_book_updated(self, token_id: str) -> None:
        book = self.book_store.get_book(token_id)
        if book is not None:
            if self.is_cloud_sync_active():
                self.broker.update_book_cache_only(book)
            elif self.broker.has_active_interest(token_id):
                def _run_book() -> None:
                    if self._stop_event.is_set() or self.is_cloud_sync_active():
                        return
                    fills = self.broker.on_book_update(book)
                    if fills:
                        self._emit_account_and_gate(force=True)
                        self.log_updated.emit()
                        if self.cfg.desktop_notifications:
                            self.notification.emit("PolyWeather 成交/风控", fills[0])

                try:
                    self._broker_exec.submit(_run_book)
                except RuntimeError:
                    pass
            else:
                # O(1) in-memory book cache update without SQLite
                self.broker.update_book_cache_only(book)

        now = time.monotonic()
        if (
            book is not None
            and not self._stop_event.is_set()
            and self.broker.has_open_position_token(token_id)
        ):
            with self._state_lock:
                should_emit_acct = (now - self._last_account_emit) >= 1.5
            if should_emit_acct:
                try:
                    self._broker_exec.submit(
                        lambda: None
                        if self._stop_event.is_set()
                        else self._emit_account_and_gate(force=False)
                    )
                except RuntimeError:
                    pass

        with self._state_lock:
            last = self._last_book_emit_by_tok.get(token_id, 0.0)
            if now - last >= 0.25:
                self._last_book_emit_by_tok[token_id] = now
                should_emit = True
            else:
                should_emit = False
            if len(self._last_book_emit_by_tok) > 2500:
                cutoff = now - 60.0
                self._last_book_emit_by_tok = {
                    k: v for k, v in self._last_book_emit_by_tok.items() if v >= cutoff
                }
        if should_emit:
            self.book_tick.emit(token_id)

    def _on_ws_trade_printed(self, trade: Any) -> None:
        if self.is_cloud_sync_active():
            return
        if not isinstance(trade, TradePrint) or float(trade.size or 0.0) <= 0.0:
            return
        if not self.broker.has_active_interest(trade.token_id):
            return

        def _run_trade() -> None:
            if self._stop_event.is_set() or self.is_cloud_sync_active():
                return
            fills = self.broker.on_trade_print(trade)
            if fills:
                self._emit_account_and_gate(force=True)
                self.log_updated.emit()
                if self.cfg.desktop_notifications:
                    self.notification.emit("PolyWeather Maker 成交", fills[0])

        try:
            self._broker_exec.submit(_run_trade)
        except RuntimeError:
            pass

    def _on_ws_error(self, err: str) -> None:
        self.feed_status.emit(f"WS 波动: {err[:80]}")

    def _check_sleep_wake_jump(self) -> bool:
        now_wall = time.time()
        now_mono = time.monotonic()
        with self._state_lock:
            dt_wall = now_wall - self._last_wall_ts
            dt_mono = now_mono - self._last_mono_ts
            self._last_wall_ts = now_wall
            self._last_mono_ts = now_mono
            jumped = abs(dt_wall - dt_mono) > 15.0
            if jumped:
                self._wake_pause_until = now_mono + 30.0
        if jumped:
            self.feed_status.emit("检测到系统休眠唤醒，正在重连盘口并刷新气象数据...")
            if hasattr(self.ws_worker, "force_reconnect"):
                self.ws_worker.force_reconnect()
            self.refresh_now()
        return jumped

    def _on_strategy_tick(self) -> None:
        if not self._running or self._stop_event.is_set():
            return
        self._check_sleep_wake_jump()
        with self._state_lock:
            if self._strategy_running:
                return
            self._strategy_running = True
        self._spawn_worker(self._run_strategy_tick_bg, name="pw-strategy-tick")

    def _run_strategy_tick_bg(self) -> None:
        try:
            if self._stop_event.is_set():
                return
            if self.is_cloud_sync_active():
                self._recompute_signals_and_maybe_execute(auto_exec=False)
                self._emit_account_and_gate(force=False)
                return
            books = self.book_store.get_all_books()
            hk_events = self.broker.tick_housekeeping(books)
            self._sync_cfg_kill_switch()
            if hk_events:
                self.log_updated.emit()
                if self.cfg.desktop_notifications and any("熔断" in e or "单腿" in e for e in hk_events):
                    self.notification.emit("PolyWeather 风控提示", hk_events[0])

            with self._state_lock:
                events = copy.deepcopy(self._events)
            self._cancel_invalidated_e2_orders(events)
            self._recompute_signals_and_maybe_execute(auto_exec=True)
            self._emit_account_and_gate(force=False)
        finally:
            with self._state_lock:
                self._strategy_running = False

    def _on_equity_tick(self) -> None:
        if not self._running or self.is_cloud_sync_active():
            return
        self.broker.record_equity_snapshot()
        self._equity_tick_count += 1
        # Keep WAL compact online without blocking readers (~every 10 min)
        if self._equity_tick_count % 10 == 0:
            try:
                self.db.checkpoint_wal("PASSIVE")
            except Exception:
                pass
        self.equity_updated.emit()

    def _emit_account_and_gate(self, force: bool = False) -> None:
        now = time.monotonic()
        with self._state_lock:
            if not force and (now - self._last_account_emit) < 0.8:
                return
            self._last_account_emit = now
            self._emit_seq += 1
            seq = self._emit_seq
        summary = self.broker.get_account_summary()
        summary["emit_seq"] = seq
        gate = self.broker.get_gate_status()
        self.account_updated.emit(summary)
        self.gate_updated.emit(gate)

    # ------------------------------------------------------------------
    # Auto-cancel invalidated resting Engine 2 orders
    # ------------------------------------------------------------------
    def _cancel_invalidated_e2_orders(self, events: list[WeatherEventData]) -> None:
        if self.is_cloud_sync_active():
            return
        cancelled_cnt = cancel_invalidated_e2_orders(self.db, self.broker, events)
        if cancelled_cnt > 0:
            self._emit_account_and_gate(force=True)
            self.log_updated.emit()

    # ------------------------------------------------------------------
    # Background Refresh Workers
    # ------------------------------------------------------------------
    def _active_exposure_tokens(self) -> list[str]:
        tokens: list[str] = []
        for o in self.db.get_orders(statuses=("OPEN_ORDER",), limit=1000):
            if o.get("token_id"):
                tokens.append(str(o["token_id"]))
            if o.get("complement_token_id"):
                tokens.append(str(o["complement_token_id"]))
        for p in self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000):
            if p.get("token_id"):
                tokens.append(str(p["token_id"]))
        return list(dict.fromkeys(tokens))

    def _update_feed_heartbeats(
        self,
        *,
        metar_ok: int | None = None,
        metar_total: int | None = None,
        nwp_ok: int | None = None,
        nwp_total: int | None = None,
    ) -> None:
        net_err = get_last_network_error()
        err_suffix = f" ({net_err[:40]})" if net_err else ""
        with self._state_lock:
            if metar_ok is not None and metar_total is not None:
                if metar_total == 0:
                    self._hb_state["metar"] = ("INIT", "无站点")
                elif metar_ok == 0:
                    self._hb_state["metar"] = ("ERR", f"0/{metar_total} 站点{err_suffix}")
                elif metar_ok < metar_total:
                    self._hb_state["metar"] = ("WARN", f"{metar_ok}/{metar_total} 站点")
                else:
                    self._hb_state["metar"] = ("OK", f"{metar_ok}/{metar_total} 站点")
            if nwp_ok is not None and nwp_total is not None:
                if nwp_total == 0:
                    self._hb_state["nwp"] = ("INIT", "无市场")
                elif nwp_ok == 0:
                    self._hb_state["nwp"] = ("ERR", f"0/{nwp_total} 市场{err_suffix}")
                elif nwp_ok < nwp_total:
                    self._hb_state["nwp"] = ("WARN", f"{nwp_ok}/{nwp_total} 市场")
                else:
                    self._hb_state["nwp"] = ("OK", f"{nwp_ok}/{nwp_total} 市场")
            hb_copy = dict(self._hb_state)
        self.heartbeat_updated.emit(hb_copy)

    def refresh_now(self) -> None:
        with self._state_lock:
            if self._refreshing:
                return
            self._refreshing = True
        self._spawn_worker(self._run_full_refresh, name="pw-full-refresh")

    def _refresh_metar_bg(self) -> None:
        if not self._running or self._stop_event.is_set():
            return
        self._check_sleep_wake_jump()
        with self._state_lock:
            if self._metar_refreshing or self._refreshing or not self._events:
                return
            self._metar_refreshing = True
        self._spawn_worker(self._run_metar_refresh, name="pw-metar-refresh")

    def _check_settlements_bg(self) -> None:
        with self._state_lock:
            if self._settling:
                return
            self._settling = True
        self._spawn_worker(self._run_settlement_check, name="pw-settlement-check")

    def _run_full_refresh(self) -> None:
        try:
            with self._refresh_op_lock:
                if self._stop_event.is_set():
                    return
                self.feed_status.emit("正在拉取 Polymarket 活跃气象事件...")
                events = fetch_active_weather_events(limit=50, pages=6)
                if not events:
                    gamma_err = get_last_gamma_error() or get_last_network_error()
                    if gamma_err:
                        self.feed_status.emit(f"Gamma 拉取失败: {gamma_err}")
                    else:
                        self.feed_status.emit("未获取到活跃气象事件，请检查网络或代理设置")
                    return

                primary_events = _select_balanced_events(
                    events,
                    max_total=30,
                    current_cap=15,
                    now_utc=dt.datetime.now(dt.timezone.utc),
                )

                with self._state_lock:
                    prev_by_id = {ev.event_id: ev for ev in self._events}
                    is_cold_start = len(self._events) == 0

                # Cold start only: emit uncalibrated preview to populate sidebar fast WITHOUT storing in self._events
                if is_cold_start:
                    for pev in primary_events:
                        pev.calibrated = False
                    self.events_updated.emit(copy.deepcopy(primary_events))

                primary_tokens: list[str] = []
                for ev in primary_events:
                    for b in ev.buckets:
                        if b.yes_token_id:
                            primary_tokens.append(b.yes_token_id)
                        if b.no_token_id:
                            primary_tokens.append(b.no_token_id)
                exposure_tokens = self._active_exposure_tokens()
                sub_tokens = list(dict.fromkeys(primary_tokens + exposure_tokens))

                if self._stop_event.is_set():
                    return
                self.feed_status.emit(
                    f"正在并发拉取 Top {len(primary_events)} 城 {len(sub_tokens)} 个主力及持仓合约盘口..."
                )
                rest_books = fetch_orderbooks_parallel(sub_tokens, max_workers=20)
                for snap in rest_books.values():
                    self.book_store.set_snapshot(snap)
                    self.broker.update_book_cache_only(snap)

                # Never unsubscribe active exposure tokens!
                self.ws_worker.set_tokens(sub_tokens)
                keep_set = set(sub_tokens)
                if hasattr(self.book_store, "retain_tokens"):
                    self.book_store.retain_tokens(keep_set)
                self.broker.retain_tokens(keep_set)

                unique_icaos = sorted({ev.icao.upper() for ev in primary_events if ev.icao})
                ens_coords = sorted({(round(ev.lat, 3), round(ev.lon, 3), ev.unit) for ev in primary_events})
                hourly_coords = sorted({(round(ev.lat, 3), round(ev.lon, 3), "C") for ev in primary_events})

                self.feed_status.emit(
                    f"正在批量拉取 {len(unique_icaos)} 机场实况与 {len(ens_coords)} 城市气象集成预报..."
                )

                metar_map: dict[str, list[dict[str, Any]] | None] = {}
                ens_map: dict[tuple[float, float, str], dict[str, Any] | None] = {}
                hourly_map: dict[tuple[float, float, str], dict[str, Any] | None] = {}

                fetch_window_start_utc = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=48)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    f_metar = pool.submit(fetch_metar_batch, unique_icaos, 48)
                    f_ens = pool.submit(fetch_open_meteo_ensemble_batch, ens_coords, 4)
                    f_hourly = pool.submit(fetch_open_meteo_hourly_batch, hourly_coords)
                    try:
                        metar_map = f_metar.result() or {}
                    except Exception:
                        metar_map = {}
                    try:
                        ens_map = f_ens.result() or {}
                    except Exception:
                        ens_map = {}
                    try:
                        hourly_map = f_hourly.result() or {}
                    except Exception:
                        hourly_map = {}

                if self._stop_event.is_set():
                    return

                # NWS verification for US stations
                nws_futs_args = [
                    ev
                    for ev in primary_events
                    if ev.is_us_station or is_us_icao(ev.icao or "")
                ]
                nws_map: dict[str, tuple[float | None, str]] = {}
                if nws_futs_args:
                    nws_kwargs = {"is_us": True} if "is_us" in _NWS_PARAMS else {}
                    with ThreadPoolExecutor(max_workers=6) as pool:
                        nf = {}
                        for ev in nws_futs_args:
                            td = _parse_date(ev.target_date)
                            if td is not None:
                                nf[
                                    pool.submit(
                                        fetch_nws_forecast,
                                        ev.icao or "",
                                        ev.lat,
                                        ev.lon,
                                        td,
                                        ev.temp_mode,
                                        ev.unit,
                                        **nws_kwargs,
                                    )
                                ] = ev.event_id
                        for fut in as_completed(nf):
                            eid = nf[fut]
                            try:
                                nws_map[eid] = fut.result()
                            except Exception:
                                nws_map[eid] = (None, "")

                books_now = self.book_store.get_all_books()
                now_utc = dt.datetime.now(dt.timezone.utc)
                new_ens_cache: dict[str, Any] = {}
                metar_ok_cnt = 0

                for ev in primary_events:
                    ck_ens = (round(ev.lat, 3), round(ev.lon, 3), ev.unit)
                    ck_hr_c = (round(ev.lat, 3), round(ev.lon, 3), "C")
                    ens_json = ens_map.get(ck_ens)
                    hourly_json = hourly_map.get(ck_hr_c)

                    if isinstance(ens_json, dict):
                        if ens_json.get("utc_offset_seconds") is not None:
                            try:
                                ev.utc_offset_sec = int(ens_json["utc_offset_seconds"])
                            except (TypeError, ValueError):
                                pass
                        if ens_json.get("timezone"):
                            ev.tz_name = str(ens_json["timezone"])
                            ev.tz_resolved = True

                    icao = (ev.icao or "").upper()
                    metar_rows = metar_map.get(icao) if icao else None
                    td = _parse_date(ev.target_date)
                    st_tz = _station_tz(ev)
                    local_today = now_utc.astimezone(st_tz).date()

                    if td is not None and icao:
                        if metar_rows is not None:
                            metar_ok_cnt += 1
                            ev.metar = _call_summarize_metar(
                                icao=icao,
                                is_official=ev.is_metar_official,
                                target_date=td,
                                unit=ev.unit,
                                utc_offset_sec=ev.utc_offset_sec,
                                metar_rows=metar_rows,
                                now_utc=now_utc,
                                tz_name=ev.tz_name,
                                fetch_window_start_utc=fetch_window_start_utc,
                            )
                        else:
                            # Chunk failed/returned None: preserve previous METAR summary if available
                            prev_ev = prev_by_id.get(ev.event_id)
                            if prev_ev is not None and prev_ev.metar is not None:
                                ev.metar = copy.deepcopy(prev_ev.metar)

                    if icao:
                        priors = self.db.get_prior_biases(
                            icao, ev.temp_mode, local_today.isoformat(), limit=14, unit="C"
                        )
                        if priors or (metar_rows and hourly_json is not None):
                            applied_c, raw_c, n_samples = _call_compute_station_bias(
                                metar_rows=metar_rows or [],
                                hourly_utc=hourly_json,
                                utc_offset_sec=ev.utc_offset_sec,
                                local_today=local_today,
                                temp_mode=ev.temp_mode,
                                prior_biases=priors,
                                tz_name=ev.tz_name,
                                fetch_window_start_utc=fetch_window_start_utc,
                            )
                            if n_samples >= 4 and not self.is_cloud_sync_active():
                                self.db.save_bias(
                                    icao, local_today.isoformat(), ev.temp_mode, raw_c, n_samples, unit="C"
                                )
                            scale = 1.8 if ev.unit.upper() == "F" else 1.0
                            ev.applied_bias = round(applied_c * scale, 3)
                            ev.raw_bias = round(raw_c * scale, 3)

                    if ev.event_id in nws_map:
                        ev.nws_temp, ev.nws_desc = nws_map[ev.event_id]

                    by_model_dict, flat_members, healthy_models = _unpack_ensemble(
                        ens_json, ev.target_date, ev.temp_mode
                    )
                    ev.healthy_models = healthy_models
                    new_ens_cache[ev.event_id] = (by_model_dict, flat_members)
                    calibrate_event_buckets(
                        ev, flat_members, books_now, model_groups=by_model_dict
                    )
                    ev.calibrated = bool(flat_members or ev.metar is not None or ev.buckets)

                nwp_ok_cnt = sum(1 for ev in primary_events if ev.ensemble_count > 0)
                unique_icao_cnt = len(unique_icaos)
                # Count unique ICAOs that succeeded rather than events sharing ICAOs
                icao_ok_cnt = sum(1 for ic in unique_icaos if metar_map.get(ic) is not None)
                self._update_feed_heartbeats(
                    metar_ok=icao_ok_cnt,
                    metar_total=unique_icao_cnt,
                    nwp_ok=nwp_ok_cnt,
                    nwp_total=len(primary_events),
                )

                snapshot_events = copy.deepcopy(primary_events)
                with self._state_lock:
                    self._events = snapshot_events
                    self._ens_members_cache = new_ens_cache
                    self._wake_pause_until = 0.0

                self.events_updated.emit(copy.deepcopy(snapshot_events))
                cloud_ro = self.is_cloud_sync_active()
                if not cloud_ro:
                    self._cancel_invalidated_e2_orders(snapshot_events)
                sigs = self._recompute_signals_and_maybe_execute(auto_exec=not cloud_ro)
                self._emit_account_and_gate(force=True)

                now_m = time.monotonic()
                if not cloud_ro and now_m - self._last_prune_mono >= 3600.0:
                    self._last_prune_mono = now_m
                    if hasattr(self.db, "prune_old_records"):
                        self.db.prune_old_records()

                self.feed_status.emit(
                    f"已就绪 Top {len(primary_events)}/{len(events)} 活跃事件 · {len(sub_tokens)} 合约 · {len(sigs)} 条信号"
                )
        except Exception as exc:
            self.feed_status.emit(f"刷新异常: {exc}")
        finally:
            with self._state_lock:
                self._refreshing = False

    def _run_metar_refresh(self) -> None:
        try:
            with self._refresh_op_lock:
                if self._stop_event.is_set():
                    return
                with self._state_lock:
                    events = copy.deepcopy(self._events)
                    ens_cache = dict(self._ens_members_cache)

                unique_icaos = sorted({ev.icao.upper() for ev in events if ev.icao})
                if not unique_icaos:
                    return

                fetch_window_start_utc = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=48)
                metar_map = fetch_metar_batch(unique_icaos, 48) or {}
                if self._stop_event.is_set():
                    return

                books_now = self.book_store.get_all_books()
                now_utc = dt.datetime.now(dt.timezone.utc)

                for ev in events:
                    icao = (ev.icao or "").upper()
                    td = _parse_date(ev.target_date)
                    if icao and td is not None and icao in metar_map:
                        rows = metar_map.get(icao)
                        if rows is not None:
                            ev.metar = _call_summarize_metar(
                                icao=icao,
                                is_official=ev.is_metar_official,
                                target_date=td,
                                unit=ev.unit,
                                utc_offset_sec=ev.utc_offset_sec,
                                metar_rows=rows,
                                now_utc=now_utc,
                                tz_name=ev.tz_name,
                                fetch_window_start_utc=fetch_window_start_utc,
                            )
                    if ev.calibrated:
                        _calibrate_ev_from_cache(ev, ens_cache.get(ev.event_id), books_now)

                icao_ok_cnt = sum(1 for ic in unique_icaos if metar_map.get(ic) is not None)
                self._update_feed_heartbeats(metar_ok=icao_ok_cnt, metar_total=len(unique_icaos))

                with self._state_lock:
                    self._events = copy.deepcopy(events)
                self.events_updated.emit(copy.deepcopy(events))
                cloud_ro = self.is_cloud_sync_active()
                if not cloud_ro:
                    self._cancel_invalidated_e2_orders(events)
                self._recompute_signals_and_maybe_execute(auto_exec=not cloud_ro)
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._metar_refreshing = False

    def _recompute_signals_and_maybe_execute(self, auto_exec: bool = True) -> list[SignalCard]:
        books_now = self.book_store.get_all_books()
        with self._state_lock:
            events = [copy.deepcopy(ev) for ev in self._events if getattr(ev, "calibrated", False)]
            ens_cache = dict(self._ens_members_cache)
            cfg = copy.deepcopy(self.cfg)
            paused = self._paused
            wake_paused = time.monotonic() < self._wake_pause_until

        if not events:
            return []

        for ev in events:
            _calibrate_ev_from_cache(ev, ens_cache.get(ev.event_id), books_now)

        signals = generate_signals(events, books_now, cfg)
        with self._state_lock:
            self._signals = list(signals)
        self.signals_updated.emit(list(signals))

        if cfg.desktop_notifications:
            to_notify: list[SignalCard] = []
            with self._state_lock:
                for s in signals:
                    if s.grade == "DET" and not s.rejected_reason and s.signal_id not in self._notified_det_ids:
                        self._notified_det_ids.add(s.signal_id)
                        to_notify.append(s)
                if len(self._notified_det_ids) > 2000:
                    self._notified_det_ids = set(list(self._notified_det_ids)[-1000:])
            for s in to_notify:
                self.notification.emit(
                    f"发现确定性套利 · {s.city}",
                    f"{s.bucket_label} 买{s.side} @{s.limit_price*100:.1f}¢ | 净优势 +{s.edge_pct:.2f}%",
                )

        if auto_exec and cfg.auto_shadow_execute and not paused and not wake_paused and not cfg.kill_switch_tripped:
            placed_any = False
            for s in signals:
                if self._stop_event.is_set() or self.is_cloud_sync_active():
                    break
                if s.rejected_reason:
                    continue
                ok, _ = self.broker.place_signal(s, books_now, auto_exec=True)
                if ok:
                    placed_any = True
            self._sync_cfg_kill_switch()
            if placed_any:
                self._emit_account_and_gate(force=True)
                self.log_updated.emit()

        return signals

    def _run_settlement_check(self) -> None:
        try:
            if self.is_cloud_sync_active():
                return
            open_pos = self.db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=500)
            if not open_pos:
                return
            cids = sorted({p["condition_id"] for p in open_pos if p.get("condition_id")})
            settled_any = False
            for cid in cids:
                if self._stop_event.is_set() or self.is_cloud_sync_active():
                    break
                res = fetch_market_resolution(cid)
                if not res or not res.get("closed"):
                    continue
                winner = res.get("winning_outcome")
                if winner not in ("YES", "NO"):
                    continue
                for p in open_pos:
                    if self._stop_event.is_set() or self.is_cloud_sync_active():
                        break
                    if p["condition_id"] != cid:
                        continue
                    won = str(p["side"]).upper() == winner
                    ok, _ = self.broker.settle_position(
                        p["pos_id"], won, f"CLOB官方结算: 胜方={winner}"
                    )
                    if ok:
                        settled_any = True
            if settled_any:
                self.broker.record_equity_snapshot()
                self._emit_account_and_gate(force=True)
                self.equity_updated.emit()
                self.log_updated.emit()
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._settling = False
