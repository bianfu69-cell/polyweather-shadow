"""Shared pooled HTTPX JSON client and Polymarket CLOB REST client (orderbooks & resolution)."""

from __future__ import annotations

import json
import ssl
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import httpx

from polyweather.config import CLOB_BASE, DATA_API_V2_BASE, GAMMA_BASE, TICK_SIZE
from polyweather.core.models import L2Level, OrderBookSnapshot
from polyweather.data_feeds.station_meta import resolve_http_proxy

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PolyWeatherTerminal/1.0"
_BATCH_BOOK_CHUNK = 100

_CLIENT_LOCK = threading.Lock()
_CLIENT: httpx.Client | None = None
_PROXY_SETTING: str = ""

_ERR_LOCK = threading.Lock()
_last_error: str = ""


def _build_client(proxy_url: str) -> httpx.Client:
    resolved_proxy = resolve_http_proxy(proxy_url)
    return httpx.Client(
        http2=True,
        timeout=12.0,
        follow_redirects=True,
        proxy=resolved_proxy,
        trust_env=False,
    )


def _get_client() -> httpx.Client:
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = _build_client(_PROXY_SETTING)
        return _CLIENT


def configure_proxy(proxy_url: str = "") -> None:
    """Reconfigure the shared pooled HTTP client with a new explicit or system proxy."""
    global _CLIENT, _PROXY_SETTING
    new_setting = (proxy_url or "").strip()
    new_client = _build_client(new_setting)
    with _CLIENT_LOCK:
        old_client = _CLIENT
        _PROXY_SETTING = new_setting
        _CLIENT = new_client
    if old_client is not None:
        try:
            old_client.close()
        except Exception:
            pass


def get_last_network_error() -> str:
    """Return the most recent classified network error string, or empty if healthy."""
    with _ERR_LOCK:
        return _last_error


def clear_network_error() -> None:
    """Clear the last recorded network error."""
    global _last_error
    with _ERR_LOCK:
        _last_error = ""


def _set_network_error(msg: str) -> None:
    global _last_error
    with _ERR_LOCK:
        _last_error = msg


def _is_ssl_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLError):
            return True
        txt = str(cur).lower()
        if "ssl" in txt or "tls" in txt or "certificate" in txt:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _classify_and_record_error(exc: Exception) -> None:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 451:
            _set_network_error("HTTP 451: 地理封锁/地区受限，请切换合规代理节点")
        elif code == 403:
            _set_network_error("HTTP 403: Cloudflare/WAF 拦截")
        elif code == 429:
            _set_network_error("HTTP 429: 接口请求限流")
        else:
            _set_network_error(f"HTTP {code}: {exc}")
        return
    if isinstance(exc, httpx.ProxyError):
        _set_network_error(f"代理连接失败: {exc}")
        return
    if _is_ssl_error(exc):
        _set_network_error(f"SSL 错误: {exc}")
        return
    if isinstance(exc, httpx.TimeoutException):
        _set_network_error(f"请求超时: {exc}")
        return
    txt = str(exc).lower()
    if "proxy" in txt:
        _set_network_error(f"代理连接失败: {exc}")
    else:
        _set_network_error(f"网络异常: {exc}")


def _request_json(
    method: str,
    url: str,
    timeout: float = 12.0,
    headers: dict[str, str] | None = None,
    payload: Any = None,
) -> Any:
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)
    client = _get_client()
    try:
        if method == "POST":
            resp = client.post(url, json=payload, headers=req_headers, timeout=timeout)
        else:
            resp = client.get(url, headers=req_headers, timeout=timeout)
        if resp.status_code == 204:
            clear_network_error()
            return None
        resp.raise_for_status()
        clear_network_error()
        if not resp.content or not resp.content.strip():
            return None
        return resp.json()
    except Exception as exc:
        _classify_and_record_error(exc)
        raise


def http_get_json(url: str, timeout: float = 12.0, headers: dict[str, str] | None = None) -> Any:
    """Fetch JSON over pooled HTTP/2 client; returns None on HTTP 204."""
    return _request_json("GET", url, timeout=timeout, headers=headers)


def http_post_json(
    url: str,
    payload: Any,
    timeout: float = 12.0,
    headers: dict[str, str] | None = None,
) -> Any:
    """POST JSON payload over pooled HTTP/2 client; returns None on HTTP 204."""
    return _request_json("POST", url, timeout=timeout, headers=headers, payload=payload)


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


def _parse_book_snapshot(data: dict[str, Any], fallback_tid: str = "") -> OrderBookSnapshot | None:
    if not isinstance(data, dict):
        return None
    tid = str(data.get("asset_id") or data.get("token_id") or fallback_tid).strip()
    if not tid:
        return None

    bid_map: dict[float, float] = {}
    for row in data.get("bids") or []:
        if not isinstance(row, dict):
            continue
        p = _to_float(row.get("price"))
        s = _to_float(row.get("size"))
        if p is None or s is None or p <= 0.0 or s <= 0.0:
            continue
        bid_map[p] = bid_map.get(p, 0.0) + s

    ask_map: dict[float, float] = {}
    for row in data.get("asks") or []:
        if not isinstance(row, dict):
            continue
        p = _to_float(row.get("price"))
        s = _to_float(row.get("size"))
        if p is None or s is None or p <= 0.0 or s <= 0.0:
            continue
        ask_map[p] = ask_map.get(p, 0.0) + s

    tick = _to_float(data.get("tick_size") or data.get("minimum_tick_size"))
    tick_size = tick if (tick is not None and tick > 0.0) else TICK_SIZE

    bids = [L2Level(price=p, size=bid_map[p]) for p in sorted(bid_map.keys(), reverse=True)]
    asks = [L2Level(price=p, size=ask_map[p]) for p in sorted(ask_map.keys())]
    return OrderBookSnapshot(
        token_id=tid,
        bids=bids,
        asks=asks,
        timestamp_ms=_parse_ts_ms(data.get("timestamp")),
        source="REST",
        tick_size=tick_size,
    )


def fetch_orderbook(token_id: str, timeout: float = 8.0) -> OrderBookSnapshot | None:
    """Fetch live CLOB orderbook snapshot for a single token via pooled GET /book."""
    tid = str(token_id).strip()
    if not tid:
        return None
    url = f"{CLOB_BASE}/book?token_id={urllib.parse.quote(tid)}"
    try:
        data = http_get_json(url, timeout=timeout)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return _parse_book_snapshot(data, fallback_tid=tid)


def fetch_orderbooks_parallel(token_ids: list[str], max_workers: int = 12) -> dict[str, OrderBookSnapshot]:
    """Fetch multiple CLOB orderbooks using batch POST /books (chunks of 100), falling back to GET /book."""
    unique_ids = list(dict.fromkeys(str(t).strip() for t in token_ids if t and str(t).strip()))
    out: dict[str, OrderBookSnapshot] = {}
    if not unique_ids:
        return out

    chunks = [unique_ids[i : i + _BATCH_BOOK_CHUNK] for i in range(0, len(unique_ids), _BATCH_BOOK_CHUNK)]
    missing_ids: list[str] = []

    def _fetch_batch_chunk(chunk: list[str]) -> tuple[dict[str, OrderBookSnapshot], list[str]]:
        chunk_out: dict[str, OrderBookSnapshot] = {}
        body = [{"token_id": tid} for tid in chunk]
        try:
            resp = http_post_json(f"{CLOB_BASE}/books", body, timeout=12.0)
        except Exception:
            return chunk_out, list(chunk)
        if isinstance(resp, list):
            for item in resp:
                snap = _parse_book_snapshot(item) if isinstance(item, dict) else None
                if snap is not None:
                    chunk_out[snap.token_id] = snap
        missing = [tid for tid in chunk if tid not in chunk_out]
        return chunk_out, missing

    batch_workers = max(1, min(len(chunks), 4))
    with ThreadPoolExecutor(max_workers=batch_workers) as pool:
        futs = [pool.submit(_fetch_batch_chunk, ch) for ch in chunks]
        for fut in as_completed(futs):
            try:
                chunk_out, missing = fut.result()
                out.update(chunk_out)
                missing_ids.extend(missing)
            except Exception:
                continue

    if missing_ids:
        dedup_missing = list(dict.fromkeys(missing_ids))
        workers = max(1, min(max_workers, len(dedup_missing)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(fetch_orderbook, tid): tid for tid in dedup_missing}
            for fut in as_completed(futs):
                tid = futs[fut]
                try:
                    snap = fut.result()
                    if snap is not None:
                        out[tid] = snap
                except Exception:
                    continue

    return out


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _extract_resolution_from_payload(data: dict[str, Any]) -> dict[str, Any]:
    closed = bool(data.get("closed", False))
    tokens = data.get("tokens")
    tokens_list: list[dict[str, Any]] = tokens if isinstance(tokens, list) else []

    winning_outcome: str | None = None
    # Trust ONLY explicit tok.get("winner") is True for YES/NO winner settlement
    for tok in tokens_list:
        if not isinstance(tok, dict):
            continue
        if tok.get("winner") is True:
            outcome = str(tok.get("outcome") or "").strip().upper()
            if outcome in ("YES", "NO"):
                winning_outcome = outcome
                break

    uma_status = str(data.get("umaResolutionStatus") or data.get("uma_resolution_status") or "").strip().lower()
    explicit_split = bool(
        data.get("is_split")
        or data.get("split")
        or str(data.get("resolution") or "").strip().lower() in ("50/50", "split")
    )

    prices: list[float] = []
    for tok in tokens_list:
        if isinstance(tok, dict):
            p = _to_float(tok.get("price"))
            if p is not None:
                prices.append(p)
    if not prices and data.get("outcomePrices") is not None:
        for raw_p in _parse_json_list(data.get("outcomePrices")):
            p = _to_float(raw_p)
            if p is not None:
                prices.append(p)

    is_split = False
    if winning_outcome is None and closed and len(prices) >= 2:
        if all(abs(p - 0.5) < 0.02 for p in prices) and (uma_status == "resolved" or explicit_split):
            is_split = True
            winning_outcome = "SPLIT"

    pending_resolution = bool(closed and winning_outcome is None and not is_split)
    return {
        "closed": closed,
        "winning_outcome": winning_outcome,
        "pending_resolution": pending_resolution,
        "is_split": is_split,
        "uma_resolution_status": uma_status,
        "tokens": tokens_list,
        "raw": data,
    }


def fetch_market_resolution(condition_id: str, timeout: float = 7.0) -> dict[str, Any] | None:
    """Query Polymarket CLOB `/markets/{condition_id}` (with Gamma 404 fallback) for official resolution."""
    cid = str(condition_id).strip()
    if not cid:
        return None
    clob_url = f"{CLOB_BASE}/markets/{urllib.parse.quote(cid)}"
    try:
        data = http_get_json(clob_url, timeout=timeout)
        if isinstance(data, dict):
            return _extract_resolution_from_payload(data)
        return None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            return None
    except Exception:
        return None

    # Fallback on CLOB HTTP 404 -> Gamma /markets?condition_ids={cid}
    gamma_url = f"{GAMMA_BASE}/markets?condition_ids={urllib.parse.quote(cid)}"
    try:
        g_data = http_get_json(gamma_url, timeout=timeout)
    except Exception:
        return None
    if isinstance(g_data, list) and g_data and isinstance(g_data[0], dict):
        return _extract_resolution_from_payload(g_data[0])
    return None


def _parse_retry_after_sec(exc: httpx.HTTPStatusError, fallback: float) -> float:
    raw = exc.response.headers.get("Retry-After") if exc.response is not None else None
    if raw:
        try:
            return max(0.5, min(30.0, float(raw.strip())))
        except ValueError:
            pass
    return fallback


def _fetch_trades_page_with_retry(url: str, timeout: float) -> Any:
    backoffs = (1.0, 2.0)
    for attempt in range(len(backoffs) + 1):
        try:
            return http_get_json(url, timeout=timeout)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if attempt < len(backoffs) and code == 429:
                time.sleep(_parse_retry_after_sec(exc, backoffs[attempt]))
                continue
            if attempt < len(backoffs) and 500 <= code < 600:
                time.sleep(backoffs[attempt])
                continue
            raise
        except httpx.TimeoutException:
            if attempt < len(backoffs):
                time.sleep(backoffs[attempt])
                continue
            raise


def fetch_market_trades_v2(
    condition_id: str,
    limit: int = 500,
    timeout: float = 12.0,
    *,
    max_pages: int = 3,
    since_ms: int = 0,
    raise_on_error: bool = False,
) -> list[dict[str, Any]]:
    """Fetch recent public trades for a condition from Polymarket Data API v2.

    Supports cursor pagination and returns normalized trade dicts sorted
    ascending by ``(timestamp_ms, tx_key)``.
    """
    cid = str(condition_id or "").strip()
    if not cid:
        return []
    lim = max(1, min(1000, int(limit)))
    max_p = max(1, int(max_pages))
    out: list[dict[str, Any]] = []
    seen_counts: dict[str, int] = {}
    cursor = ""
    pages = 0

    while pages < max_p:
        url = f"{DATA_API_V2_BASE}/trades?condition={urllib.parse.quote(cid)}&limit={lim}"
        if cursor:
            url += f"&cursor={urllib.parse.quote(cursor)}"
        try:
            payload = _fetch_trades_page_with_retry(url, timeout=timeout)
        except Exception:
            if pages == 0 and raise_on_error:
                raise
            break

        pages += 1
        has_more = False
        next_cursor = ""
        if isinstance(payload, dict):
            raw_rows = payload.get("data")
            rows = raw_rows if isinstance(raw_rows, list) else []
            pag = payload.get("pagination")
            if isinstance(pag, dict):
                next_cursor = str(pag.get("next_cursor") or pag.get("nextCursor") or "").strip()
                has_more = (
                    bool(pag["has_more"])
                    if "has_more" in pag
                    else (bool(pag["hasMore"]) if "hasMore" in pag else bool(next_cursor))
                )
        elif isinstance(payload, list):
            rows = payload
        else:
            break

        page_oldest_ms: int | None = None
        for r in rows:
            if not isinstance(r, dict):
                continue
            token_id = str(r.get("token_id") or r.get("asset") or "").strip()
            side = str(r.get("side") or "").strip().upper()
            price = _to_float(r.get("price"))
            size = _to_float(r.get("size"))
            raw_ts = _to_float(r.get("timestamp"))
            if not token_id or side not in ("BUY", "SELL"):
                continue
            if price is None or size is None or raw_ts is None:
                continue
            if price <= 0.0 or price >= 1.0 or size <= 0.0 or raw_ts <= 0.0:
                continue
            ts_ms = int(raw_ts * 1000.0) if raw_ts < 1e11 else int(raw_ts)
            if ts_ms <= 0:
                continue
            if page_oldest_ms is None or ts_ms < page_oldest_ms:
                page_oldest_ms = ts_ms
            tx_hash = str(r.get("transaction_hash") or r.get("transactionHash") or "").strip()
            wallet = str(r.get("proxy_wallet") or r.get("proxyWallet") or "").strip().lower()
            base_key = f"{tx_hash}:{wallet}:{token_id}:{side}:{price:.6f}:{size:.4f}:{ts_ms}"
            occ = seen_counts.get(base_key, 0) + 1
            seen_counts[base_key] = occ
            tx_key = base_key if occ == 1 else f"{base_key}#{occ}"
            out.append(
                {
                    "tx_key": tx_key,
                    "token_id": token_id,
                    "condition_id": str(r.get("condition_id") or r.get("conditionId") or cid).strip(),
                    "side": side,
                    "price": float(price),
                    "size": float(size),
                    "timestamp_ms": ts_ms,
                    "tx_hash": tx_hash,
                }
            )

        if not has_more or not next_cursor or next_cursor == cursor:
            break
        if since_ms > 0 and page_oldest_ms is not None and page_oldest_ms < since_ms:
            break
        cursor = next_cursor

    out.sort(key=lambda item: (item["timestamp_ms"], item["tx_key"]))
    return out
