"""Thread-safe local L2 orderbook store and Polymarket CLOB WebSocket worker."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterable
from typing import Any

import websockets
from PySide6.QtCore import QObject, QThread, Signal

from polyweather.config import CLOB_WS_URL, TICK_SIZE
from polyweather.core.models import L2Level, OrderBookSnapshot, TradePrint
from polyweather.data_feeds.station_meta import resolve_ws_proxy

_CHUNK_SIZE = 200
_BACKOFF_DELAYS = (1.0, 2.0, 5.0, 15.0)
_PING_INTERVAL_SEC = 10.0
_RX_STALE_TIMEOUT_SEC = 25.0
_WS_SEND_TIMEOUT_SEC = 4.0


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_ts_ms(val: Any) -> int:
    if val is None or val == "":
        return int(time.time() * 1000)
    try:
        ts = int(float(val))
        return ts * 1000 if 1_000_000_000 <= ts < 10_000_000_000 else ts
    except (TypeError, ValueError):
        return int(time.time() * 1000)


class LocalOrderBookStore:
    """Thread-safe L2 orderbook store backed by raw {price: size} maps for O(1) delta updates."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._bids: dict[str, dict[float, float]] = {}
        self._asks: dict[str, dict[float, float]] = {}
        self._ts_ms: dict[str, int] = {}
        self._source: dict[str, str] = {}
        self._tick_sizes: dict[str, float] = {}

    def _build_snapshot_locked(self, token_id: str) -> OrderBookSnapshot | None:
        if token_id not in self._bids and token_id not in self._asks:
            return None
        bid_map = self._bids.get(token_id, {})
        ask_map = self._asks.get(token_id, {})
        bids = [L2Level(price=p, size=bid_map[p]) for p in sorted(bid_map.keys(), reverse=True) if bid_map[p] > 0.0]
        asks = [L2Level(price=p, size=ask_map[p]) for p in sorted(ask_map.keys()) if ask_map[p] > 0.0]
        return OrderBookSnapshot(
            token_id=token_id,
            bids=bids,
            asks=asks,
            timestamp_ms=self._ts_ms.get(token_id, 0),
            source=self._source.get(token_id, "WS"),
            tick_size=self._tick_sizes.get(token_id, TICK_SIZE),
        )

    def retain_tokens(self, keep_tokens: set[str]) -> int:
        """Evict obsolete/expired tokens not in keep_tokens; returns number of evicted tokens."""
        keep = {str(t).strip() for t in keep_tokens if t and str(t).strip()}
        with self._lock:
            all_keys = (
                set(self._bids.keys())
                | set(self._asks.keys())
                | set(self._ts_ms.keys())
                | set(self._source.keys())
                | set(self._tick_sizes.keys())
            )
            evict = all_keys - keep
            for tid in evict:
                self._bids.pop(tid, None)
                self._asks.pop(tid, None)
                self._ts_ms.pop(tid, None)
                self._source.pop(tid, None)
                self._tick_sizes.pop(tid, None)
            return len(evict)

    def set_snapshot(self, snap: OrderBookSnapshot) -> None:
        """Replace stored book for snap.token_id if not older than an existing WS state."""
        tid = str(snap.token_id).strip()
        if not tid:
            return
        with self._lock:
            if tid in self._ts_ms and self._source.get(tid) == "WS" and snap.timestamp_ms <= self._ts_ms[tid]:
                return
            self._bids[tid] = {lv.price: lv.size for lv in snap.bids if lv.price > 0.0 and lv.size > 0.0}
            self._asks[tid] = {lv.price: lv.size for lv in snap.asks if lv.price > 0.0 and lv.size > 0.0}
            self._ts_ms[tid] = snap.timestamp_ms or int(time.time() * 1000)
            self._source[tid] = snap.source or "REST"
            if snap.tick_size and snap.tick_size > 0.0:
                self._tick_sizes[tid] = float(snap.tick_size)

    def apply_book_event(self, msg: dict[str, Any]) -> str | None:
        """Apply full WS `book` event snapshot; returns updated token_id or None."""
        tid = str(msg.get("asset_id") or "").strip()
        if not tid:
            return None
        bid_map: dict[float, float] = {}
        for lv in msg.get("bids") or []:
            if not isinstance(lv, dict):
                continue
            p = _to_float(lv.get("price"))
            s = _to_float(lv.get("size"))
            if p is not None and s is not None and p > 0.0 and s > 0.0:
                bid_map[p] = bid_map.get(p, 0.0) + s
        ask_map: dict[float, float] = {}
        for lv in msg.get("asks") or []:
            if not isinstance(lv, dict):
                continue
            p = _to_float(lv.get("price"))
            s = _to_float(lv.get("size"))
            if p is not None and s is not None and p > 0.0 and s > 0.0:
                ask_map[p] = ask_map.get(p, 0.0) + s
        ts = _parse_ts_ms(msg.get("timestamp"))
        tick = _to_float(msg.get("tick_size") or msg.get("minimum_tick_size"))
        with self._lock:
            self._bids[tid] = bid_map
            self._asks[tid] = ask_map
            self._ts_ms[tid] = ts
            self._source[tid] = "WS"
            if tick is not None and tick > 0.0:
                self._tick_sizes[tid] = tick
        return tid

    def apply_price_change(self, msg: dict[str, Any]) -> list[str]:
        """Apply incremental WS `price_change` deltas and prune ghost crossed levels via best_bid/best_ask."""
        ts = _parse_ts_ms(msg.get("timestamp"))
        updated: list[str] = []
        seen: set[str] = set()

        def _prune_bounds(tid: str, best_bid_raw: Any, best_ask_raw: Any) -> None:
            best_bid = _to_float(best_bid_raw)
            best_ask = _to_float(best_ask_raw)
            if best_bid is not None:
                bid_map = self._bids.setdefault(tid, {})
                if best_bid <= 0.0:
                    bid_map.clear()
                else:
                    for k in [p for p in bid_map if p > best_bid + 1e-9]:
                        del bid_map[k]
            if best_ask is not None:
                ask_map = self._asks.setdefault(tid, {})
                if best_ask <= 0.0:
                    ask_map.clear()
                else:
                    for k in [p for p in ask_map if p < best_ask - 1e-9]:
                        del ask_map[k]

        def _apply_one(
            tid: str,
            price_raw: Any,
            size_raw: Any,
            side_raw: Any,
            best_bid_raw: Any = None,
            best_ask_raw: Any = None,
        ) -> None:
            if not tid:
                return
            p = _to_float(price_raw)
            s = _to_float(size_raw)
            side = str(side_raw or "").strip().upper()
            if p is None or s is None or p <= 0.0 or side not in ("BUY", "SELL"):
                return
            target = self._bids.setdefault(tid, {}) if side == "BUY" else self._asks.setdefault(tid, {})
            if side == "BUY":
                self._asks.setdefault(tid, {})
            else:
                self._bids.setdefault(tid, {})
            if s <= 0.0:
                target.pop(p, None)
            else:
                target[p] = s
            _prune_bounds(tid, best_bid_raw, best_ask_raw)
            self._ts_ms[tid] = ts
            self._source[tid] = "WS"
            if tid not in seen:
                seen.add(tid)
                updated.append(tid)

        with self._lock:
            if isinstance(msg.get("price_changes"), list):
                for ch in msg["price_changes"]:
                    if not isinstance(ch, dict):
                        continue
                    tid = str(ch.get("asset_id") or msg.get("asset_id") or "").strip()
                    _apply_one(
                        tid,
                        ch.get("price"),
                        ch.get("size"),
                        ch.get("side"),
                        ch.get("best_bid"),
                        ch.get("best_ask"),
                    )
            elif isinstance(msg.get("changes"), list):
                tid = str(msg.get("asset_id") or "").strip()
                for ch in msg["changes"]:
                    if not isinstance(ch, dict):
                        continue
                    _apply_one(
                        tid,
                        ch.get("price"),
                        ch.get("size"),
                        ch.get("side"),
                        ch.get("best_bid"),
                        ch.get("best_ask"),
                    )
            elif msg.get("asset_id") and msg.get("price") is not None:
                tid = str(msg.get("asset_id") or "").strip()
                _apply_one(
                    tid,
                    msg.get("price"),
                    msg.get("size"),
                    msg.get("side"),
                    msg.get("best_bid"),
                    msg.get("best_ask"),
                )

        return updated

    def apply_best_bid_ask(self, msg: dict[str, Any]) -> str | None:
        """Apply WS `best_bid_ask` event without fabricating sizes or phantom empty tokens."""
        tid = str(msg.get("asset_id") or "").strip()
        if not tid:
            return None
        best_bid = _to_float(msg.get("best_bid"))
        best_ask = _to_float(msg.get("best_ask"))
        best_bid_size = _to_float(msg.get("best_bid_size"))
        best_ask_size = _to_float(msg.get("best_ask_size"))
        ts = _parse_ts_ms(msg.get("timestamp"))

        with self._lock:
            known = tid in self._bids or tid in self._asks
            will_add_bid = best_bid is not None and best_bid > 0.0 and best_bid_size is not None and best_bid_size > 0.0
            will_add_ask = best_ask is not None and best_ask > 0.0 and best_ask_size is not None and best_ask_size > 0.0
            if not known and not will_add_bid and not will_add_ask:
                return None

            bid_map = self._bids.setdefault(tid, {})
            ask_map = self._asks.setdefault(tid, {})
            if best_bid is not None:
                if best_bid <= 0.0:
                    bid_map.clear()
                else:
                    for p in [k for k in bid_map if k > best_bid + 1e-9]:
                        del bid_map[p]
                    if will_add_bid and best_bid_size is not None:
                        bid_map[best_bid] = best_bid_size
            if best_ask is not None:
                if best_ask <= 0.0:
                    ask_map.clear()
                else:
                    for p in [k for k in ask_map if k < best_ask - 1e-9]:
                        del ask_map[p]
                    if will_add_ask and best_ask_size is not None:
                        ask_map[best_ask] = best_ask_size
            self._ts_ms[tid] = ts
            self._source[tid] = "WS"
        return tid

    def apply_tick_size_change(self, msg: dict[str, Any]) -> str | None:
        """Apply WS `tick_size_change` event updating stored tick_size for asset_id."""
        tid = str(msg.get("asset_id") or "").strip()
        if not tid:
            return None
        new_tick = _to_float(msg.get("new_tick_size") or msg.get("tick_size"))
        if new_tick is None or new_tick <= 0.0:
            return None
        with self._lock:
            self._tick_sizes[tid] = new_tick
            if tid in self._ts_ms:
                self._ts_ms[tid] = _parse_ts_ms(msg.get("timestamp"))
        return tid

    def get_book(self, token_id: str) -> OrderBookSnapshot | None:
        """Return a fresh sorted OrderBookSnapshot for token_id, or None if unseen."""
        tid = str(token_id).strip()
        if not tid:
            return None
        with self._lock:
            return self._build_snapshot_locked(tid)

    def get_all_books(self, token_ids: Iterable[str] | None = None) -> dict[str, OrderBookSnapshot]:
        """Return fresh sorted OrderBookSnapshot copies for all or filtered active tokens."""
        with self._lock:
            if token_ids is not None:
                keys = [str(t).strip() for t in token_ids if t and str(t).strip()]
            else:
                keys = list(set(self._bids.keys()) | set(self._asks.keys()))
            out: dict[str, OrderBookSnapshot] = {}
            for tid in keys:
                snap = self._build_snapshot_locked(tid)
                if snap is not None:
                    out[tid] = snap
            return out


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class ClobWebSocketWorker(QThread):
    """Background QThread streaming live Polymarket CLOB market WebSocket updates."""

    connected_changed = Signal(bool, str)
    book_updated = Signal(str)
    trade_printed = Signal(object)
    error_occurred = Signal(str)

    def __init__(
        self,
        book_store: LocalOrderBookStore,
        parent: QObject | None = None,
        proxy_url: str = "",
    ) -> None:
        super().__init__(parent)
        self.book_store = book_store
        self._tokens_lock = threading.Lock()
        self._tokens: list[str] = []
        self._tokens_version = 0
        self._proxy_url = (proxy_url or "").strip()
        self._stop_event = threading.Event()
        self._async_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_task: asyncio.Task[Any] | None = None
        self._session_task: asyncio.Task[Any] | None = None
        self._wake_event: asyncio.Event | None = None
        self._force_reconnect_flag = False
        self._attempt = 0

    def set_proxy(self, proxy_url: str) -> None:
        """Update explicit proxy override and reconnect active WebSocket session if changed."""
        cleaned = (proxy_url or "").strip()
        with self._tokens_lock:
            if cleaned == self._proxy_url:
                return
            self._proxy_url = cleaned
        self.force_reconnect()

    def set_tokens(self, token_ids: list[str]) -> None:
        """Update subscribed CLOB token IDs; live connection dynamically sub/unsubs diffs."""
        cleaned = list(dict.fromkeys(str(t).strip() for t in token_ids if t and str(t).strip()))
        with self._tokens_lock:
            if set(cleaned) != set(self._tokens):
                self._tokens = cleaned
                self._tokens_version += 1

    def start(self, *args: Any, **kwargs: Any) -> None:
        """Clear stop signal before starting the thread to avoid early stop() races."""
        self._stop_event.clear()
        super().start(*args, **kwargs)

    def force_reconnect(self) -> None:
        """Cancel the active WS session or wake backoff sleep so the worker immediately reconnects."""
        with self._async_lock:
            self._force_reconnect_flag = True
            if self._loop is not None:
                if self._session_task is not None and not self._session_task.done():
                    self._loop.call_soon_threadsafe(self._session_task.cancel)
                if self._wake_event is not None:
                    self._loop.call_soon_threadsafe(self._wake_event.set)

    def stop(self) -> None:
        """Signal the worker thread to disconnect and abort active async tasks immediately."""
        self._stop_event.set()
        with self._async_lock:
            if self._loop is not None:
                if self._wake_event is not None:
                    self._loop.call_soon_threadsafe(self._wake_event.set)
                if self._main_task is not None and not self._main_task.done():
                    self._loop.call_soon_threadsafe(self._main_task.cancel)

    def _snapshot_tokens(self) -> tuple[list[str], int]:
        with self._tokens_lock:
            return list(self._tokens), self._tokens_version

    def _get_proxy_setting(self) -> str:
        with self._tokens_lock:
            return self._proxy_url

    def _emit_connected(self, connected: bool, status: str) -> None:
        if connected and self._stop_event.is_set():
            return
        self.connected_changed.emit(connected, status)

    def _dispatch_message(self, raw_msg: str | bytes) -> None:
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="replace")
        text = raw_msg.strip()
        if not text or text.upper() in ("PONG", "PING"):
            return
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            self.error_occurred.emit(f"WS 非 JSON 响应: {text[:120]}")
            return

        events = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("event_type") or "").strip().lower()
            if ev_type == "book":
                tid = self.book_store.apply_book_event(ev)
                if tid:
                    self.book_updated.emit(tid)
            elif ev_type == "price_change":
                for tid in self.book_store.apply_price_change(ev):
                    self.book_updated.emit(tid)
            elif ev_type == "best_bid_ask":
                tid = self.book_store.apply_best_bid_ask(ev)
                if tid:
                    self.book_updated.emit(tid)
            elif ev_type == "tick_size_change":
                tid = self.book_store.apply_tick_size_change(ev)
                if tid:
                    self.book_updated.emit(tid)
            elif ev_type == "last_trade_price":
                tid = str(ev.get("asset_id") or "").strip()
                price = _to_float(ev.get("price"))
                size = _to_float(ev.get("size")) or 0.0
                if tid and price is not None and price > 0.0:
                    side = str(ev.get("side") or "BUY").strip().upper()
                    if side not in ("BUY", "SELL"):
                        side = "BUY"
                    tp = TradePrint(
                        token_id=tid,
                        price=price,
                        size=size,
                        side=side,
                        timestamp_ms=_parse_ts_ms(ev.get("timestamp")),
                        market=str(ev.get("market") or ""),
                    )
                    self.trade_printed.emit(tp)

    async def _send_text(self, ws: Any, data: str) -> None:
        await asyncio.wait_for(ws.send(data), timeout=_WS_SEND_TIMEOUT_SEC)

    async def _run_session(self) -> None:
        tokens, subscribed_version = self._snapshot_tokens()
        subscribed_set = set(tokens)
        ws_proxy = resolve_ws_proxy(self._get_proxy_setting())

        async with websockets.connect(
            CLOB_WS_URL,
            proxy=ws_proxy,
            ping_interval=20,
            ping_timeout=20,
            open_timeout=15,
            close_timeout=5,
            max_size=8 * 1024 * 1024,
        ) as ws:
            chunks = _chunks(tokens, _CHUNK_SIZE)
            if chunks:
                await self._send_text(ws, json.dumps({"assets_ids": chunks[0], "type": "market"}))
                for chunk in chunks[1:]:
                    await self._send_text(ws, json.dumps({"assets_ids": chunk, "operation": "subscribe"}))

            self._attempt = 0
            self._emit_connected(True, f"WS 已连接 · 订阅 {len(subscribed_set)} 合约")
            last_ping = time.monotonic()
            last_rx_mono = time.monotonic()

            while not self._stop_event.is_set():
                cur_tokens, cur_version = self._snapshot_tokens()
                if cur_version != subscribed_version:
                    cur_set = set(cur_tokens)
                    removed = list(subscribed_set - cur_set)
                    added = list(cur_set - subscribed_set)
                    for chunk in _chunks(removed, _CHUNK_SIZE):
                        await self._send_text(ws, json.dumps({"assets_ids": chunk, "operation": "unsubscribe"}))
                    for chunk in _chunks(added, _CHUNK_SIZE):
                        await self._send_text(ws, json.dumps({"assets_ids": chunk, "operation": "subscribe"}))
                    subscribed_set = cur_set
                    subscribed_version = cur_version
                    self._emit_connected(True, f"WS 已连接 · 订阅 {len(subscribed_set)} 合约")

                now_m = time.monotonic()
                if now_m - last_rx_mono > _RX_STALE_TIMEOUT_SEC:
                    raise TimeoutError(f"WS 心跳接收超时 (>{_RX_STALE_TIMEOUT_SEC:.0f}s)")

                if now_m - last_ping >= _PING_INTERVAL_SEC:
                    await self._send_text(ws, "PING")
                    last_ping = now_m

                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                last_rx_mono = time.monotonic()
                if isinstance(msg, bytes):
                    txt = msg.decode("utf-8", errors="replace").strip().upper()
                else:
                    txt = str(msg).strip().upper()

                if txt == "PING":
                    await self._send_text(ws, "PONG")
                    continue
                if txt == "PONG":
                    continue

                self._dispatch_message(msg)

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        main_task = asyncio.current_task()
        wake_event = asyncio.Event()
        with self._async_lock:
            self._loop = loop
            self._main_task = main_task
            self._wake_event = wake_event

        self._attempt = 0
        try:
            while not self._stop_event.is_set():
                tokens, _ = self._snapshot_tokens()
                if not tokens:
                    await asyncio.sleep(0.3)
                    continue
                session_task = asyncio.create_task(self._run_session())
                with self._async_lock:
                    self._session_task = session_task
                    self._force_reconnect_flag = False
                try:
                    await session_task
                    self._attempt = 0
                except asyncio.CancelledError:
                    if self._stop_event.is_set():
                        raise
                    with self._async_lock:
                        forced = self._force_reconnect_flag
                        self._force_reconnect_flag = False
                    if forced:
                        self._attempt = 0
                        self.connected_changed.emit(False, "WS 正在重连...")
                        continue
                    raise
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    delay = _BACKOFF_DELAYS[min(self._attempt, len(_BACKOFF_DELAYS) - 1)]
                    self._attempt += 1
                    err_txt = str(exc) or exc.__class__.__name__
                    self.error_occurred.emit(err_txt)
                    self.connected_changed.emit(False, f"WS 断开 ({delay:.0f}s 后重连): {err_txt[:80]}")
                    with self._async_lock:
                        forced_early = self._force_reconnect_flag
                        self._force_reconnect_flag = False
                        wake_event.clear()
                    if forced_early:
                        self._attempt = 0
                        continue
                    try:
                        await asyncio.wait_for(wake_event.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    with self._async_lock:
                        if self._force_reconnect_flag:
                            self._force_reconnect_flag = False
                            self._attempt = 0
                finally:
                    with self._async_lock:
                        self._session_task = None
        except asyncio.CancelledError:
            pass
        finally:
            with self._async_lock:
                self._session_task = None
                self._main_task = None
                self._wake_event = None
                self._loop = None

    def run(self) -> None:
        try:
            asyncio.run(self._run_loop())
        except Exception as exc:
            if not self._stop_event.is_set():
                self.error_occurred.emit(str(exc))
        finally:
            self.connected_changed.emit(False, "WS 已停止")
