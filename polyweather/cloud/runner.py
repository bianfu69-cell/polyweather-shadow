"""Pure-Python headless V2 shadow runner for GitHub Actions (zero PySide6 dependency)."""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from polyweather.config import ENGINE_WEATHER_MAKER
from polyweather.core.calibration import calibrate_event_buckets, extract_ensemble_by_model
from polyweather.core.models import BucketData, GateStatus, TradePrint, WeatherEventData
from polyweather.core.shadow_broker import ShadowBroker
from polyweather.core.strategies import generate_signals
from polyweather.data_feeds.clob_rest import (
    fetch_market_resolution,
    fetch_market_trades_v2,
    fetch_orderbooks_parallel,
)
from polyweather.data_feeds.gamma_client import fetch_active_weather_events, get_last_gamma_error
from polyweather.data_feeds.metar_client import fetch_metar_batch, summarize_metar
from polyweather.data_feeds.station_meta import is_us_icao
from polyweather.data_feeds.weather_models import (
    compute_station_bias,
    fetch_nws_forecast,
    fetch_open_meteo_ensemble_batch,
    fetch_open_meteo_hourly_batch,
)
from polyweather.storage.db import TerminalDB, utc_now_iso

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


def _parse_iso_ms(ts: str) -> int | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return max(0, int(parsed.timestamp() * 1000))
    except ValueError:
        return None


def _apply_cloud_runtime_overrides(cfg: Any) -> None:
    """Apply non-destructive runtime safety overrides for cloud cron shadow mode."""
    cfg.trading_mode = "SHADOW"
    cfg.engine3_sandbox_enabled = False
    cfg.auto_shadow_execute = True
    cfg.proxy_url = ""
    cfg.e2_order_ttl_sec = max(int(cfg.e2_order_ttl_sec), 10800)
    cfg.clamp_bounds()


def _call_fetch_nws_forecast(ev: WeatherEventData, target_date: dt.date) -> tuple[float | None, str]:
    kwargs: dict[str, Any] = {}
    if "is_us" in _NWS_PARAMS:
        kwargs["is_us"] = True
    return fetch_nws_forecast(
        ev.icao or "",
        ev.lat,
        ev.lon,
        target_date,
        ev.temp_mode,
        ev.unit,
        **kwargs,
    )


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
        by_model = {
            str(k): [float(x) for x in (vals or [])]
            for k, vals in res.items()
        }
        healthy = sum(1 for vals in by_model.values() if vals)
        flat = [x for vals in by_model.values() for x in vals]
        return by_model, flat, healthy
    if isinstance(res, tuple) and len(res) >= 2:
        raw_m, healthy = res[0], int(res[1])
        if isinstance(raw_m, dict):
            by_model = {
                str(k): [float(x) for x in (vals or [])]
                for k, vals in raw_m.items()
            }
            flat = [x for vals in by_model.values() for x in vals]
            return by_model, flat, healthy
        flat = [float(x) for x in (raw_m or [])]
        by_model = {"default": flat} if flat else {}
        return by_model, flat, healthy
    flat = [float(x) for x in (res or [])]
    by_model = {"default": flat} if flat else {}
    return by_model, flat, (1 if flat else 0)


def _select_balanced_events(
    events: list[WeatherEventData],
    top_n: int,
    now_utc: dt.datetime | None = None,
) -> list[WeatherEventData]:
    """Allocate up to half of slots to today/yesterday (preferring official METAR) and the rest to FUTURE."""
    cap = max(1, int(top_n))
    if len(events) <= cap:
        return sorted(events, key=lambda e: float(e.volume_24h or 0.0), reverse=True)

    ref_now = now_utc or dt.datetime.now(dt.timezone.utc)
    current_group: list[WeatherEventData] = []
    future_group: list[WeatherEventData] = []

    for ev in events:
        if ev.metar is not None:
            is_cur = ev.metar.day_status in ("IN_PROGRESS", "COMPLETED_METAR", "PAST_NON_METAR")
        else:
            td = _parse_date(ev.target_date)
            local_today = ref_now.astimezone(_station_tz(ev)).date()
            is_cur = td is not None and td <= local_today
        if is_cur:
            current_group.append(ev)
        else:
            future_group.append(ev)

    current_group.sort(
        key=lambda e: (bool(e.is_metar_official), float(e.volume_24h or 0.0)),
        reverse=True,
    )
    future_group.sort(key=lambda e: float(e.volume_24h or 0.0), reverse=True)

    cur_quota = cap // 2
    selected: list[WeatherEventData] = []
    selected_ids: set[int] = set()

    for ev in current_group[:cur_quota]:
        selected.append(ev)
        selected_ids.add(id(ev))

    rem_for_future = cap - len(selected)
    for ev in future_group[:rem_for_future]:
        selected.append(ev)
        selected_ids.add(id(ev))

    if len(selected) < cap:
        leftover = [ev for ev in events if id(ev) not in selected_ids]
        leftover.sort(key=lambda e: float(e.volume_24h or 0.0), reverse=True)
        selected.extend(leftover[: cap - len(selected)])

    return selected


def cancel_invalidated_e2_orders(
    db: TerminalDB,
    broker: ShadowBroker,
    events: list[WeatherEventData],
    skip_cids: set[str] | None = None,
) -> int:
    """Cancel resting Engine 2 Maker orders whose bucket invalidated or entered toxic window.

    Returns the number of cancelled orders.
    """
    if not events:
        return 0
    bucket_lookup: dict[str, tuple[WeatherEventData, BucketData]] = {}
    for ev in events:
        if not ev.calibrated:
            continue
        for b in ev.buckets:
            if b.condition_id:
                bucket_lookup[b.condition_id] = (ev, b)

    if not bucket_lookup:
        return 0

    open_orders = db.get_orders(statuses=("OPEN_ORDER",), limit=1000)
    cancelled_cnt = 0
    for o in open_orders:
        if o.get("engine") != ENGINE_WEATHER_MAKER:
            continue
        cid = str(o.get("condition_id") or "").strip()
        if skip_cids and cid in skip_cids:
            continue
        hit = bucket_lookup.get(cid)
        if hit is None:
            continue
        ev, b = hit
        day_status = ev.metar.day_status if ev.metar is not None else "FUTURE"
        if b.status_tag in ("DEAD", "LOCKED_WIN", "LOCKED_LOSE") or day_status in (
            "COMPLETED_METAR",
            "PAST_NON_METAR",
        ):
            ok, _ = broker.cancel_order(
                o["order_id"],
                f"自动撤单: 分桶已失效 ({b.status_tag or day_status})",
                apply_cooldown=False,
            )
            if ok:
                cancelled_cnt += 1
            continue

        # Cancel resting Engine 2 Maker orders once event enters daytime toxic-flow window
        if day_status == "IN_PROGRESS":
            cancel_toxic = False
            if ev.temp_mode.upper() == "LOW":
                cancel_toxic = True
            elif ev.metar is not None and ev.metar.local_now_str:
                try:
                    hh_part = ev.metar.local_now_str.replace("T", " ").split(" ")[1][:2]
                    if int(hh_part) >= 9:
                        cancel_toxic = True
                except Exception:
                    pass
            if cancel_toxic:
                ok, _ = broker.cancel_order(
                    o["order_id"],
                    "自动撤单: 进入盘中实况毒流禁挂时段 (≥09:00 / LOW进行中)",
                    apply_cooldown=False,
                )
                if ok:
                    cancelled_cnt += 1
                continue

        if ev.ensemble_count > 0:
            p_side_cal = float(b.p_cal) if str(o["side"]).upper() == "YES" else (1.0 - float(b.p_cal))
            limit_px = float(o["limit_price"])
            if p_side_cal - limit_px < 0.01:
                ok, _ = broker.cancel_order(
                    o["order_id"],
                    f"自动撤单: 校准优势收窄 ({p_side_cal*100:.1f}¢ - {limit_px*100:.1f}¢ < 1.0¢)",
                    apply_cooldown=False,
                )
                if ok:
                    cancelled_cnt += 1

    return cancelled_cnt


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _gate_to_dict(gate: GateStatus) -> dict[str, Any]:
    return {
        "settled_count": gate.settled_count,
        "settled_target": gate.settled_target,
        "settled_ok": gate.settled_ok,
        "net_pnl_usd": round(float(gate.net_pnl_usd), 4),
        "net_pnl_ok": gate.net_pnl_ok,
        "engine2_bss_pct": None if gate.engine2_bss_pct is None else round(float(gate.engine2_bss_pct), 2),
        "engine2_bss_samples": gate.engine2_bss_samples,
        "engine2_bss_target": gate.engine2_bss_target,
        "bss_ok": gate.bss_ok,
        "max_drawdown_pct": round(float(gate.max_drawdown_pct), 2),
        "max_drawdown_limit_pct": round(float(gate.max_drawdown_limit_pct), 2),
        "drawdown_ok": gate.drawdown_ok,
        "unrealized_pnl_usd": round(float(gate.unrealized_pnl_usd), 4),
        "total_pnl_usd": round(float(gate.total_pnl_usd), 4),
        "sandbox_pnl_usd": round(float(gate.sandbox_pnl_usd), 4),
        "passed_count": gate.passed_count,
        "all_passed": gate.all_passed,
    }


def _build_summary_markdown(status: dict[str, Any]) -> str:
    s = status.get("summary") or {}
    g = status.get("gate") or {}
    st = status.get("cycle_stats") or {}
    bss_txt = "暂无样本" if g.get("engine2_bss_pct") is None else f"{g['engine2_bss_pct']:+.2f}%"
    lines = [
        "# PolyWeather Cloud Shadow State (V2)",
        "",
    ]
    if status.get("kill_switch_tripped"):
        reason = str(status.get("kill_switch_reason") or "Unknown reason")
        lines.extend(
            [
                "> [!WARNING]",
                f"> ⛔ **KILL SWITCH TRIPPED**: {reason} — Run GitHub Actions `PolyWeather Cloud Shadow (V2)` with `unlock_kill_switch=true` to re-anchor daily CB and resume trading.",
                "",
            ]
        )
    lines.extend(
        [
            f"- **Updated (UTC)**: `{status.get('updated_at', '')}`",
            f"- **Run ID**: `{status.get('run_id', '')}`",
            f"- **Mode**: `SHADOW` (Engine 3 disabled on cloud cron; zero secrets)",
            f"- **DB SHA-256**: `{status.get('db_sha256', '')}` ({status.get('db_size_bytes', 0):,} bytes)",
            "",
            "## Account & Graduation Gate",
            f"- **Equity**: `${float(s.get('equity_usd', 0.0)):.2f}` (Cash `${float(s.get('cash_usd', 0.0)):.2f}` | Reserved `${float(s.get('reserved_usd', 0.0)):.2f}` | Pos `${float(s.get('pos_value_usd', 0.0)):.2f}`)",
            f"- **Realized PnL**: `${float(s.get('realized_pnl_usd', 0.0)):+.2f}` | **Unrealized PnL**: `${float(s.get('unrealized_pnl_usd', 0.0)):+.2f}` | **Daily PnL**: `${float(s.get('daily_pnl_usd', 0.0)):+.2f}`",
            f"- **Max Drawdown**: `{float(g.get('max_drawdown_pct', 0.0)):.2f}%` (limit `{float(g.get('max_drawdown_limit_pct', 12.0)):.1f}%`)",
            f"- **Settled Trades**: `{g.get('settled_count', 0)}/{g.get('settled_target', 30)}` | **Engine 2 BSS**: `{bss_txt}` (`n={g.get('engine2_bss_samples', 0)}/{g.get('engine2_bss_target', 30)}`)",
            f"- **Gate Progress**: `{g.get('passed_count', 0)}/4`",
            "",
            "## Latest Cycle Stats",
            f"- Active Events: `{st.get('events_calibrated', 0)}/{st.get('events_fetched', 0)}` | Books: `{st.get('books_fetched', 0)}` | METAR: `{st.get('metar_ok', 0)}/{st.get('metar_total', 0)}` | NWP: `{st.get('nwp_ok', 0)}/{st.get('events_calibrated', 0)}`",
            f"- Replayed Trades: `{st.get('trades_replayed', 0)}` (fills: `{st.get('replay_fills', 0)}`) | Settled: `{st.get('settled_this_run', 0)}` | Cancelled E2: `{st.get('e2_cancelled', 0)}` | Signals: `{st.get('signals_total', 0)}` | Placed: `{st.get('orders_placed', 0)}`",
        ]
    )
    if st.get("warnings"):
        lines.append("")
        lines.append("## Warnings")
        for w in st["warnings"]:
            lines.append(f"- {w}")
    return "\n".join(lines) + "\n"


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def run_cloud_cycle(
    db_path: Path | str,
    out_dir: Path | str,
    *,
    run_id: str = "",
    top_n: int = 36,
    reset_fresh_bankroll: float | None = None,
    unlock_kill_switch: bool = False,
) -> dict[str, Any]:
    """Run one complete headless V2 shadow cycle and export DB + status artifacts."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    db = TerminalDB(db_path)

    stats: dict[str, Any] = {
        "trades_fetched": 0,
        "trades_replayed": 0,
        "replay_fills": 0,
        "settled_this_run": 0,
        "events_fetched": 0,
        "events_calibrated": 0,
        "books_fetched": 0,
        "metar_ok": 0,
        "metar_total": 0,
        "nwp_ok": 0,
        "book_events": 0,
        "housekeeping_events": 0,
        "e2_cancelled": 0,
        "signals_total": 0,
        "orders_placed": 0,
        "warnings": [],
    }

    try:
        cfg = db.load_risk_config()
        _apply_cloud_runtime_overrides(cfg)

        broker = ShadowBroker(db, cfg)
        if reset_fresh_bankroll is not None:
            broker.reset_shadow_account(float(reset_fresh_bankroll))
            _apply_cloud_runtime_overrides(broker.cfg)
            cfg = broker.cfg

        if unlock_kill_switch and broker.cfg.kill_switch_tripped:
            broker.reset_kill_switch()

        anomalies = broker.reconcile_on_startup(expire_orders=False)
        if anomalies:
            stats["warnings"].extend(anomalies[:5])

        # 1) Replay real Polymarket Data API v2 trades for existing OPEN_ORDERs
        failed_cids: set[str] = set()
        open_orders = db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
        cid_created_vals: dict[str, list[int]] = {}
        for o in open_orders:
            cid = str(o.get("condition_id") or "").strip()
            if not cid:
                continue
            ms = _parse_iso_ms(str(o.get("created_at") or ""))
            if ms is not None and ms > 0:
                cid_created_vals.setdefault(cid, []).append(ms)
            else:
                cid_created_vals.setdefault(cid, [])
        open_cids = sorted(cid_created_vals.keys())
        if open_cids:
            now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
            fetched_trades: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=min(6, len(open_cids))) as pool:
                futs = {}
                for cid in open_cids:
                    vals = cid_created_vals.get(cid) or []
                    cid_since_ms = min(vals) if vals else 0
                    max_pages = 5 if (now_ms - cid_since_ms) > 3_600_000 else 3
                    futs[
                        pool.submit(
                            fetch_market_trades_v2,
                            cid,
                            limit=500,
                            max_pages=max_pages,
                            since_ms=cid_since_ms,
                            raise_on_error=True,
                        )
                    ] = cid
                for fut in as_completed(futs):
                    cid = futs[fut]
                    try:
                        rows = fut.result() or []
                        fetched_trades.extend(rows)
                    except Exception as exc:
                        failed_cids.add(cid)
                        stats["warnings"].append(f"trades fetch err ({cid[:10]}): {exc}")

            stats["trades_fetched"] = len(fetched_trades)
            if fetched_trades:
                dedup_map: dict[str, dict[str, Any]] = {}
                for row in fetched_trades:
                    dedup_map[row["tx_key"]] = row
                all_keys = list(dedup_map.keys())
                seen_keys = db.get_replayed_trade_keys(all_keys)
                unseen = [dedup_map[k] for k in all_keys if k not in seen_keys]
                unseen.sort(key=lambda r: (r["timestamp_ms"], r["tx_key"]))

                processed_keys: list[str] = []
                for row in unseen:
                    tp = TradePrint(
                        token_id=row["token_id"],
                        price=float(row["price"]),
                        size=float(row["size"]),
                        side=str(row["side"]),
                        timestamp_ms=int(row["timestamp_ms"]),
                    )
                    fills = broker.on_trade_print(tp, replay_mode=True)
                    if fills:
                        stats["replay_fills"] += len(fills)
                    processed_keys.append(row["tx_key"])
                if processed_keys:
                    db.mark_replayed_trades(processed_keys)
                stats["trades_replayed"] = len(processed_keys)

        # 2) Official CLOB settlements (explicit winner=True only) & closed-market open-order cancels
        res_cache: dict[str, dict[str, Any] | None] = {}
        open_pos = db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=500)
        if open_pos:
            pos_cids = sorted({str(p["condition_id"]) for p in open_pos if p.get("condition_id")})
            for cid in pos_cids:
                if cid not in res_cache:
                    res_cache[cid] = fetch_market_resolution(cid)
                res = res_cache[cid]
                if not res or not res.get("closed"):
                    continue
                winner = res.get("winning_outcome")
                if winner not in ("YES", "NO"):
                    continue
                for p in open_pos:
                    if p["condition_id"] != cid:
                        continue
                    won = str(p["side"]).upper() == winner
                    ok, _ = broker.settle_position(
                        p["pos_id"], won, f"CLOB官方结算: 胜方={winner}"
                    )
                    if ok:
                        stats["settled_this_run"] += 1

        rem_open_orders = db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
        rem_order_cids = sorted({
            str(o.get("condition_id") or "").strip()
            for o in rem_open_orders
            if o.get("condition_id") and str(o.get("condition_id") or "").strip() not in failed_cids
        })
        for cid in rem_order_cids:
            if cid not in res_cache:
                res_cache[cid] = fetch_market_resolution(cid)
            res = res_cache[cid]
            if not res or not res.get("closed"):
                continue
            for o in rem_open_orders:
                if str(o.get("condition_id") or "").strip() != cid:
                    continue
                broker.cancel_order(
                    o["order_id"],
                    "市场已官方关闭结算，自动撤单",
                    apply_cooldown=False,
                )

        # 3) Fetch active weather events, METAR, Ensemble/Hourly & NWS, then orderbooks last
        gamma_err = False
        try:
            events = fetch_active_weather_events(limit=50, pages=6)
        except Exception as exc:
            events = []
            gamma_err = True
            stats["warnings"].append(f"Gamma err: {exc}")

        stats["events_fetched"] = len(events)
        primary_events: list[WeatherEventData] = []
        primary_tokens: list[str] = []
        metar_map: dict[str, Any] = {}
        ens_map: dict[Any, Any] = {}
        hourly_map: dict[Any, Any] = {}
        nws_map: dict[str, tuple[float | None, str]] = {}
        unique_icaos: list[str] = []
        now_utc_step3 = dt.datetime.now(dt.timezone.utc)
        metar_hours = 48
        fetch_window_start_utc = now_utc_step3 - dt.timedelta(hours=metar_hours)

        if not events:
            if not gamma_err:
                gerr = get_last_gamma_error() or "未获取到活跃气象事件"
                stats["warnings"].append(f"Gamma degraded: {gerr}")
        else:
            primary_events = _select_balanced_events(events, top_n, now_utc=now_utc_step3)
            local_today_utc = now_utc_step3.date()
            if any(
                (td := _parse_date(ev.target_date)) is not None and td < local_today_utc
                for ev in primary_events
            ):
                metar_hours = 72
                fetch_window_start_utc = now_utc_step3 - dt.timedelta(hours=metar_hours)

            for ev in primary_events:
                for b in ev.buckets:
                    if b.yes_token_id:
                        primary_tokens.append(b.yes_token_id)
                    if b.no_token_id:
                        primary_tokens.append(b.no_token_id)

            unique_icaos = sorted({ev.icao.upper() for ev in primary_events if ev.icao})
            ens_coords = sorted({(round(ev.lat, 3), round(ev.lon, 3), ev.unit) for ev in primary_events})
            hourly_coords = sorted({(round(ev.lat, 3), round(ev.lon, 3), "C") for ev in primary_events})
            stats["metar_total"] = len(unique_icaos)

            with ThreadPoolExecutor(max_workers=4) as pool:
                f_metar = pool.submit(fetch_metar_batch, unique_icaos, metar_hours)
                f_ens = pool.submit(fetch_open_meteo_ensemble_batch, ens_coords, 4)
                f_hourly = pool.submit(fetch_open_meteo_hourly_batch, hourly_coords)
                try:
                    metar_map = f_metar.result() or {}
                except Exception as exc:
                    metar_map = {}
                    stats["warnings"].append(f"METAR batch err: {exc}")
                try:
                    ens_map = f_ens.result() or {}
                except Exception as exc:
                    ens_map = {}
                    stats["warnings"].append(f"Ensemble batch err: {exc}")
                try:
                    hourly_map = f_hourly.result() or {}
                except Exception as exc:
                    hourly_map = {}
                    stats["warnings"].append(f"Hourly batch err: {exc}")

            nws_targets = [
                ev for ev in primary_events if ev.is_us_station or is_us_icao(ev.icao or "")
            ]
            if nws_targets:
                with ThreadPoolExecutor(max_workers=min(6, len(nws_targets))) as pool:
                    nf: dict[Any, str] = {}
                    for ev in nws_targets:
                        td = _parse_date(ev.target_date)
                        if td is not None:
                            nf[pool.submit(_call_fetch_nws_forecast, ev, td)] = ev.event_id
                    for fut in as_completed(nf):
                        eid = nf[fut]
                        try:
                            nws_map[eid] = fut.result()
                        except Exception:
                            nws_map[eid] = (None, "")

        # Always collect open-order/position exposure tokens & fetch orderbooks AFTER weather feeds
        exposure_tokens: list[str] = []
        for o in db.get_orders(statuses=("OPEN_ORDER",), limit=1000):
            if o.get("token_id"):
                exposure_tokens.append(str(o["token_id"]))
            if o.get("complement_token_id"):
                exposure_tokens.append(str(o["complement_token_id"]))
        for p in db.get_positions(statuses=("OPEN", "ONE_LEGGED_EXPOSED"), limit=1000):
            if p.get("token_id"):
                exposure_tokens.append(str(p["token_id"]))

        sub_tokens = list(dict.fromkeys(primary_tokens + exposure_tokens))
        rest_books = fetch_orderbooks_parallel(sub_tokens, max_workers=20) if sub_tokens else {}
        stats["books_fetched"] = len(rest_books)

        if primary_events:
            now_utc = dt.datetime.now(dt.timezone.utc)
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

                if td is not None and icao and metar_rows is not None:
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

                if icao:
                    priors = db.get_prior_biases(
                        icao, ev.temp_mode, local_today.isoformat(), limit=14, unit="C"
                    )
                    if (metar_rows and hourly_json is not None) or priors:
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
                        if n_samples >= 4:
                            db.save_bias(icao, local_today.isoformat(), ev.temp_mode, raw_c, n_samples, unit="C")
                        scale = 1.8 if ev.unit.upper() == "F" else 1.0
                        ev.applied_bias = round(applied_c * scale, 3)
                        ev.raw_bias = round(raw_c * scale, 3)

                if ev.event_id in nws_map:
                    ev.nws_temp, ev.nws_desc = nws_map[ev.event_id]

                by_model_dict, flat_members, healthy_models = _unpack_ensemble(
                    ens_json, ev.target_date, ev.temp_mode
                )
                ev.healthy_models = healthy_models
                calibrate_event_buckets(ev, flat_members, rest_books, model_groups=by_model_dict)
                ev.calibrated = bool(flat_members or ev.metar is not None or ev.buckets)

            stats["metar_ok"] = sum(1 for ic in unique_icaos if metar_map.get(ic) is not None)
            stats["nwp_ok"] = sum(1 for ev in primary_events if ev.ensemble_count > 0)
            stats["events_calibrated"] = sum(1 for ev in primary_events if ev.calibrated)

        # 4) Invalidated Engine 2 cancels & expiry housekeeping BEFORE book-cross updates
        if primary_events:
            stats["e2_cancelled"] = cancel_invalidated_e2_orders(
                db, broker, primary_events, skip_cids=failed_cids
            )

        hk_events = broker.tick_housekeeping(rest_books, skip_expire_cids=failed_cids)
        stats["housekeeping_events"] = len(hk_events)

        failed_order_tokens: set[str] = set()
        if failed_cids:
            for o in db.get_orders(statuses=("OPEN_ORDER",), limit=2000):
                if str(o.get("condition_id") or "").strip() in failed_cids:
                    if o.get("token_id"):
                        failed_order_tokens.add(str(o["token_id"]))

        for bk in rest_books.values():
            if bk.token_id not in failed_order_tokens and broker.has_active_interest(bk.token_id):
                ev_list = broker.on_book_update(bk)
                if ev_list:
                    stats["book_events"] += len(ev_list)
            else:
                broker.update_book_cache_only(bk)

        # 5) Signals & shadow placement (never places if kill switch is tripped)
        calibrated_events = [ev for ev in primary_events if ev.calibrated]
        if calibrated_events:
            signals = generate_signals(calibrated_events, rest_books, cfg)
            stats["signals_total"] = len(signals)
            if not broker.cfg.kill_switch_tripped:
                for sig in signals:
                    if sig.rejected_reason:
                        continue
                    ok, _ = broker.place_signal(sig, rest_books, auto_exec=True)
                    if ok:
                        stats["orders_placed"] += 1

        # 6) Record equity snapshot, prune old telemetry, export single-file DB + status JSON
        broker.record_equity_snapshot()
        db.prune_old_records()

        exported_db = db.export_snapshot(out_path / "polyweather.db")
        db_sha256 = _sha256_file(exported_db)
        db_size = int(exported_db.stat().st_size)

        summary = broker.get_account_summary()
        gate = broker.get_gate_status()
        status: dict[str, Any] = {
            "schema_version": 2,
            "updated_at": utc_now_iso(),
            "run_id": str(run_id or f"local-{int(dt.datetime.now(dt.timezone.utc).timestamp())}"),
            "mode": "SHADOW",
            "kill_switch_tripped": bool(broker.cfg.kill_switch_tripped),
            "kill_switch_reason": str(broker.cfg.kill_switch_reason or ""),
            "db_sha256": db_sha256,
            "db_size_bytes": db_size,
            "summary": summary,
            "gate": _gate_to_dict(gate),
            "cycle_stats": stats,
        }
        _write_text_atomic(
            out_path / "cloud_status.json",
            json.dumps(status, indent=2, ensure_ascii=False),
        )
        _write_text_atomic(
            out_path / "CLOUD_SUMMARY.md",
            _build_summary_markdown(status),
        )
        return status
    finally:
        db.close()
