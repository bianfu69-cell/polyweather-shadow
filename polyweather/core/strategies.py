"""Three-engine signal generation, taker fee calculation, and Polymarket minSize sizing."""

from __future__ import annotations

import datetime as dt
import math
import re
from zoneinfo import ZoneInfo

from polyweather.config import (
    ENGINE_MERGE_SANDBOX,
    ENGINE_METAR_ARB,
    ENGINE_WEATHER_MAKER,
    TICK_SIZE,
    WEATHER_TAKER_FEE_RATE,
    RiskConfig,
)
from polyweather.core.models import OrderBookSnapshot, SignalCard, WeatherEventData
from polyweather.storage.db import utc_now_iso

_GRADE_RANK = {
    "DET": 0,
    "A+": 1,
    "A": 2,
    "SANDBOX": 3,
}


def _floor_tick(price: float, tick_size: float = TICK_SIZE) -> float:
    tick = float(tick_size) if tick_size and float(tick_size) > 0.0 else TICK_SIZE
    floored = math.floor((float(price) + 1e-12) / tick) * tick
    clamped = max(tick, min(1.0 - tick, floored))
    return round(clamped, 6)


def _taker_fee_per_share(price: float) -> float:
    if price <= 0.0 or price >= 1.0:
        return 0.0
    return WEATHER_TAKER_FEE_RATE * float(price) * (1.0 - float(price))


def calc_weather_taker_fee(shares: float, price: float) -> float:
    """Official Polymarket weather taker fee: shares * 0.01 * p * (1 - p)."""
    if shares <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    return round(float(shares) * _taker_fee_per_share(float(price)), 4)


def compute_valid_order_size(
    price: float,
    cfg: RiskConfig,
    target_usd: float | None = None,
    min_shares: float | None = None,
    include_taker_fee: bool = False,
) -> tuple[float, float, str]:
    """Enforce Polymarket minSize within [min_trade_usd, max_trade_usd] without overflow."""
    if price <= 0.0 or price >= 1.0:
        return 0.0, 0.0, f"无效价格 {price:.4f}"

    if target_usd is None:
        target = cfg.min_trade_usd + 0.5 * (cfg.max_trade_usd - cfg.min_trade_usd)
    else:
        target = max(cfg.min_trade_usd, min(cfg.max_trade_usd, float(target_usd)))

    req_min = max(cfg.min_order_shares, float(min_shares or 0.0))
    fee_per_sh = _taker_fee_per_share(price) if include_taker_fee else 0.0

    shares = math.floor(((target / float(price)) + 1e-12) * 100.0) / 100.0
    if include_taker_fee and shares > req_min and shares * (float(price) + fee_per_sh) > cfg.max_trade_usd + 1e-6:
        shares = math.floor(((cfg.max_trade_usd / (float(price) + fee_per_sh)) + 1e-12) * 100.0) / 100.0

    if shares < req_min:
        shares = req_min

    cost = round(shares * (float(price) + fee_per_sh), 4)
    if cost > cfg.max_trade_usd + 1e-6:
        return (
            0.0,
            cost,
            f"不满足最低{req_min:.0f}份且超单笔${cfg.max_trade_usd:.2f}上限(需${cost:.2f})",
        )
    return shares, cost, ""


def _passive_maker_bid(
    best_bid: float | None,
    best_ask: float | None,
    tick_size: float = TICK_SIZE,
) -> float | None:
    if best_bid is None or best_ask is None:
        return None
    if best_ask <= best_bid:
        return None
    tick = float(tick_size) if tick_size and float(tick_size) > 0.0 else TICK_SIZE
    spread = best_ask - best_bid
    if spread >= max(0.04, 3.0 * tick) - 1e-9:
        bid_px = _floor_tick(best_bid + tick, tick)
    else:
        bid_px = _floor_tick(best_bid, tick)

    if bid_px >= best_ask - 1e-9:
        bid_px = _floor_tick(best_bid, tick)
    if bid_px >= best_ask - 1e-9 or bid_px <= 0.0:
        return None
    return bid_px


def compute_e2_toxic_cutoff_utc(event: WeatherEventData) -> str:
    """Return UTC ISO timestamp (timespec='seconds') for Engine 2 local toxic-flow cutoff."""
    try:
        td = dt.date.fromisoformat(str(event.target_date))
    except ValueError:
        return ""
    cutoff_time = dt.time(0, 0) if str(event.temp_mode).upper() == "LOW" else dt.time(9, 0)
    tz: dt.tzinfo | None = None
    if event.tz_name:
        try:
            tz = ZoneInfo(event.tz_name)
        except Exception:
            tz = None
    if tz is None:
        tz = dt.timezone(dt.timedelta(seconds=int(event.utc_offset_sec or 0)))
    local_dt = dt.datetime.combine(td, cutoff_time, tzinfo=tz)
    return local_dt.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _e2_rank_key(s: SignalCard) -> tuple[bool, float, float]:
    ev_on_cost = (s.p_cal - s.limit_price) / max(s.limit_price, 0.05)
    return (s.rejected_reason == "", ev_on_cost, s.edge_pct)


def _l2_budget_shares(
    prof_levels: list[tuple[float, float, float]],
    budget_usd: float,
) -> float:
    rem_usd = max(0.0, float(budget_usd))
    total_shares = 0.0
    for lv_px, lv_sz, lv_fee in prof_levels:
        if rem_usd <= 1e-9:
            break
        unit_cost = lv_px + lv_fee
        if unit_cost <= 0.0:
            continue
        take = min(lv_sz, rem_usd / unit_cost)
        total_shares += take
        rem_usd -= take * unit_cost
    return math.floor((total_shares + 1e-12) * 100.0) / 100.0


def _parse_local_hour_min(local_now_str: str) -> tuple[int, int] | None:
    if not local_now_str:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", str(local_now_str))
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def _resolve_day_status_when_no_metar(event: WeatherEventData) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    local_today: dt.date | None = None
    if event.tz_name:
        try:
            local_today = now.astimezone(ZoneInfo(event.tz_name)).date()
        except Exception:
            local_today = None
    if local_today is None and event.tz_resolved:
        tz = dt.timezone(dt.timedelta(seconds=int(event.utc_offset_sec)))
        local_today = now.astimezone(tz).date()
    try:
        td = dt.date.fromisoformat(str(event.target_date))
    except ValueError:
        td = None
    if local_today is not None and td is not None:
        if td < local_today:
            return "PAST_NON_METAR"
        if td == local_today:
            return "IN_PROGRESS"
    return "FUTURE"


def generate_signals(
    events: list[WeatherEventData],
    books: dict[str, OrderBookSnapshot],
    cfg: RiskConfig,
) -> list[SignalCard]:
    """Generate actionable ranked signals across all enabled engines."""
    now = utc_now_iso()
    signals: list[SignalCard] = []
    e2_best_by_slug: dict[str, SignalCard] = {}

    for event in events:
        metar = event.metar
        day_status = metar.day_status if metar is not None else _resolve_day_status_when_no_metar(event)
        metar_official_ok = bool(
            event.is_metar_official
            and event.tz_resolved
            and metar is not None
            and metar.is_official
        )

        # Pre-compute Engine 2 event-level eligibility
        hm = _parse_local_hour_min(metar.local_now_str) if metar is not None else None
        local_hour = hm[0] if hm is not None else None
        local_min = hm[1] if hm is not None else None

        is_us_station = bool(
            event.is_us_station
            or (event.icao or "").upper().startswith(("K", "PA", "PH", "TJ", "PG"))
        )
        nws_veto = is_us_station and (event.nws_temp is None or event.nws_agrees is False)

        e2_time_blocked = False
        if day_status == "IN_PROGRESS":
            # Avoid midday/afternoon live METAR toxic-flow adverse selection (rain/clouds):
            # - Pre-METAR :48-:58 release blackout applies strictly to IN_PROGRESS days.
            # - LOW markets on IN_PROGRESS days are completely skipped (overnight min unfolding/done).
            # - HIGH markets on IN_PROGRESS days only allow early morning (< 09:00 local) pre-heating.
            if local_min is not None and 48 <= local_min <= 58:
                e2_time_blocked = True
            elif event.temp_mode.upper() == "LOW":
                e2_time_blocked = True
            elif local_hour is None or local_hour >= 9:
                e2_time_blocked = True

        e2_event_ok = bool(
            cfg.engine2_enabled
            and event.is_metar_official
            and event.tz_resolved
            and event.calibrated
            and event.healthy_models >= 2
            and event.ensemble_count >= 60
            and day_status not in ("COMPLETED_METAR", "PAST_NON_METAR")
            and not nws_veto
            and not e2_time_blocked
        )
        e2_expires_cap = compute_e2_toxic_cutoff_utc(event) if e2_event_ok else ""

        for b in event.buckets:
            yes_book = books.get(b.yes_token_id) or b.yes_book
            no_book = books.get(b.no_token_id) or b.no_book
            cond_key = b.condition_id or b.market_id
            tick = float(b.tick_size) if b.tick_size and float(b.tick_size) > 0.0 else TICK_SIZE
            req_min = max(cfg.min_order_shares, float(b.order_min_size or 0.0))

            # ------------------------------------------------------------------
            # Engine 1: METAR Deterministic Arbitrage (TAKER, L2 VWAP aware)
            # ------------------------------------------------------------------
            if (
                cfg.engine1_enabled
                and metar_official_ok
                and b.status_tag in ("DEAD", "LOCKED_LOSE", "LOCKED_WIN")
            ):
                if b.status_tag in ("DEAD", "LOCKED_LOSE"):
                    target_side = "NO"
                    target_book = no_book
                    target_token = b.no_token_id
                    other_tok = b.yes_token_id
                    p_mkt = max(0.0, min(1.0, 1.0 - b.p_market))
                    status_cn = "已锁定落选" if b.status_tag == "LOCKED_LOSE" else "METAR已击穿淘汰"
                else:
                    target_side = "YES"
                    target_book = yes_book
                    target_token = b.yes_token_id
                    other_tok = b.no_token_id
                    p_mkt = max(0.0, min(1.0, b.p_market))
                    status_cn = "METAR已锁定胜出"

                if target_book is not None and target_book.asks:
                    sorted_asks = sorted(target_book.asks, key=lambda lv: float(lv.price))
                    best_ask = float(sorted_asks[0].price)
                    if 0.01 <= best_ask < 1.0:
                        # Measure profitable share depth across ascending L2 ask levels
                        prof_levels: list[tuple[float, float, float]] = []
                        prof_shares = 0.0
                        prof_depth_usd = 0.0
                        for lv in sorted_asks:
                            lv_px = float(lv.price)
                            lv_sz = float(lv.size)
                            if lv_px <= 0.0 or lv_px >= 1.0 or lv_sz <= 0.0:
                                continue
                            lv_fee = _taker_fee_per_share(lv_px) if b.fees_enabled else 0.0
                            if (1.0 - lv_px - lv_fee) >= cfg.e1_min_edge:
                                prof_levels.append((lv_px, lv_sz, lv_fee))
                                prof_shares += lv_sz
                                prof_depth_usd += lv_px * lv_sz
                            else:
                                break

                        if prof_shares >= req_min - 1e-6:
                            target_budget = cfg.min_trade_usd + 0.5 * (cfg.max_trade_usd - cfg.min_trade_usd)
                            budget_shares = _l2_budget_shares(prof_levels, target_budget)
                            max_budget_shares = _l2_budget_shares(prof_levels, cfg.max_trade_usd)
                            prof_shares_cap = math.floor((prof_shares + 1e-12) * 100.0) / 100.0

                            fill_target = max(req_min, min(budget_shares, prof_shares_cap))
                            if max_budget_shares >= req_min - 1e-6:
                                fill_target = min(fill_target, max_budget_shares)
                            fill_target = max(req_min, min(fill_target, prof_shares_cap))

                            if fill_target >= req_min - 1e-6:
                                rem = fill_target
                                raw_cost = 0.0
                                marginal_ask_px = best_ask
                                for lv_px, lv_sz, _ in prof_levels:
                                    if rem <= 1e-9:
                                        break
                                    take = min(rem, lv_sz)
                                    raw_cost += take * lv_px
                                    marginal_ask_px = lv_px
                                    rem -= take

                                if rem <= 1e-6 and fill_target > 0.0:
                                    vwap = raw_cost / fill_target
                                    fee_per_sh = _taker_fee_per_share(vwap) if b.fees_enabled else 0.0
                                    net_edge = 1.0 - vwap - fee_per_sh
                                    if net_edge >= cfg.e1_min_edge:
                                        est_fee = round(fill_target * fee_per_sh, 4)
                                        est_cost = round(raw_cost + est_fee, 4)
                                        rej = ""
                                        shares_out = fill_target
                                        if est_cost > cfg.max_trade_usd + 1e-6:
                                            rej = (
                                                f"不满足最低{req_min:.0f}份且超单笔${cfg.max_trade_usd:.2f}上限(需${est_cost:.2f})"
                                            )
                                            shares_out = 0.0

                                        obs_txt = ""
                                        extreme = (
                                            metar.obs_max_rounded
                                            if event.temp_mode.upper() == "HIGH"
                                            else metar.obs_min_rounded
                                        )
                                        if extreme is not None:
                                            obs_txt = f" | 实况极值{extreme}°{event.unit}"

                                        signals.append(
                                            SignalCard(
                                                signal_id=f"{ENGINE_METAR_ARB}:{cond_key}:{target_side}",
                                                engine=ENGINE_METAR_ARB,
                                                event_slug=event.slug,
                                                event_title=event.title,
                                                event_url=event.url,
                                                city=event.city,
                                                condition_id=b.condition_id,
                                                market_id=b.market_id,
                                                bucket_label=b.label,
                                                token_id=target_token,
                                                pair_token_id="",
                                                side=target_side,
                                                order_type="TAKER",
                                                limit_price=round(marginal_ask_px, 6),
                                                target_shares=shares_out,
                                                est_cost_usd=est_cost,
                                                est_fee_usd=est_fee,
                                                depth_usd=round(prof_depth_usd, 2),
                                                p_ens=1.0,
                                                p_market=round(p_mkt, 4),
                                                p_cal=1.0,
                                                edge_pct=round(net_edge * 100.0, 2),
                                                grade="DET",
                                                reason_cn=(
                                                    f"{status_cn}{obs_txt} | L2 VWAP {vwap*100:.2f}¢(扫至{marginal_ask_px*100:.1f}¢) | "
                                                    f"吃单费{fee_per_sh*100:.2f}¢/份 | 扣费净优势+{net_edge*100:.2f}%"
                                                ),
                                                rejected_reason=rej,
                                                created_at=now,
                                                tick_size=tick,
                                                neg_risk=bool(b.neg_risk),
                                                order_min_size=req_min,
                                                complement_token_id=other_tok,
                                                vwap_price=round(vwap, 6),
                                            )
                                        )

            # Skip completed/past/eliminated buckets for Engines 2 & 3
            if day_status in ("COMPLETED_METAR", "PAST_NON_METAR"):
                continue
            if b.status_tag in ("DEAD", "LOCKED_LOSE", "LOCKED_WIN"):
                continue

            # ------------------------------------------------------------------
            # Engine 2: Weather Calibrated Passive Maker (0% fee)
            # ------------------------------------------------------------------
            if e2_event_ok:
                nws_txt = (
                    "一致✓"
                    if event.nws_agrees is True
                    else ("分歧✗" if event.nws_agrees is False else "无NWS")
                )

                bucket_candidates: list[SignalCard] = []

                # Passive YES (12c - 55c)
                if yes_book is not None and yes_book.best_bid is not None and yes_book.best_ask is not None:
                    y_spread = yes_book.best_ask - yes_book.best_bid
                    y_bid = _passive_maker_bid(yes_book.best_bid, yes_book.best_ask, tick)
                    y_mid = yes_book.mid
                    if (
                        y_bid is not None
                        and 0.12 <= y_bid <= 0.55
                        and y_spread <= cfg.e2_max_spread_yes + 1e-9
                        and y_mid is not None
                    ):
                        edge_y = b.p_cal - y_bid
                        alpha_y = b.p_cal - max(y_mid, float(b.p_market))
                        y_bid_usd = yes_book.top_bid_usd()
                        y_ask_usd = yes_book.top_ask_usd()
                        if (
                            edge_y >= cfg.e2_yes_min_edge
                            and alpha_y >= cfg.e2_min_alpha
                            and y_bid_usd >= cfg.e2_min_depth_usd * 0.5
                            and y_ask_usd >= cfg.e2_min_depth_usd * 0.5
                        ):
                            shares, cost, rej = compute_valid_order_size(
                                y_bid,
                                cfg,
                                min_shares=b.order_min_size,
                                include_taker_fee=False,
                            )
                            grade = "A+" if (event.nws_agrees is True or edge_y >= 0.10) else "A"
                            sig_y = SignalCard(
                                signal_id=f"{ENGINE_WEATHER_MAKER}:{cond_key}:YES",
                                engine=ENGINE_WEATHER_MAKER,
                                event_slug=event.slug,
                                event_title=event.title,
                                event_url=event.url,
                                city=event.city,
                                condition_id=b.condition_id,
                                market_id=b.market_id,
                                bucket_label=b.label,
                                token_id=b.yes_token_id,
                                pair_token_id="",
                                side="YES",
                                order_type="MAKER",
                                limit_price=y_bid,
                                target_shares=shares,
                                est_cost_usd=cost,
                                est_fee_usd=0.0,
                                depth_usd=round(y_bid_usd + y_ask_usd, 2),
                                p_ens=round(b.p_ens, 4),
                                p_market=round(b.p_market, 4),
                                p_cal=round(b.p_cal, 4),
                                edge_pct=round(edge_y * 100.0, 2),
                                grade=grade,
                                reason_cn=(
                                    f"{event.healthy_models}模型/{event.ensemble_count}成员集成{b.p_ens*100:.1f}% | "
                                    f"市场{b.p_market*100:.1f}% | 收缩后{b.p_cal*100:.1f}% | "
                                    f"挂单{y_bid*100:.1f}¢(中价Alpha+{alpha_y*100:.1f}%) | "
                                    f"净优势+{edge_y*100:.1f}% | NWS:{nws_txt}"
                                ),
                                rejected_reason=rej,
                                created_at=now,
                                tick_size=tick,
                                neg_risk=bool(b.neg_risk),
                                order_min_size=req_min,
                                complement_token_id=b.no_token_id,
                                p_side_mid=round(y_mid, 4),
                                expires_cap_iso=e2_expires_cap,
                            )
                            bucket_candidates.append(sig_y)

                # Passive NO (70c - 82c)
                if no_book is not None and no_book.best_bid is not None and no_book.best_ask is not None:
                    n_spread = no_book.best_ask - no_book.best_bid
                    n_bid = _passive_maker_bid(no_book.best_bid, no_book.best_ask, tick)
                    n_mid = no_book.mid
                    if (
                        n_bid is not None
                        and 0.70 <= n_bid <= 0.82
                        and n_spread <= cfg.e2_max_spread_no + 1e-9
                        and n_mid is not None
                    ):
                        p_no_ens = 1.0 - b.p_ens
                        p_no_mkt = 1.0 - b.p_market
                        p_no_cal = 1.0 - b.p_cal
                        edge_n = p_no_cal - n_bid
                        ev_on_cost_n = edge_n / max(n_bid, 0.05)
                        alpha_n = p_no_cal - max(n_mid, 1.0 - float(b.p_market))
                        n_bid_usd = no_book.top_bid_usd()
                        n_ask_usd = no_book.top_ask_usd()
                        if (
                            edge_n >= cfg.e2_no_min_edge
                            and ev_on_cost_n >= 0.08
                            and alpha_n >= cfg.e2_min_alpha
                            and n_bid_usd >= cfg.e2_min_depth_usd * 0.5
                            and n_ask_usd >= cfg.e2_min_depth_usd * 0.5
                        ):
                            shares, cost, rej = compute_valid_order_size(
                                n_bid,
                                cfg,
                                min_shares=b.order_min_size,
                                include_taker_fee=False,
                            )
                            grade = "A+" if (event.nws_agrees is True or edge_n >= 0.10) else "A"
                            sig_n = SignalCard(
                                signal_id=f"{ENGINE_WEATHER_MAKER}:{cond_key}:NO",
                                engine=ENGINE_WEATHER_MAKER,
                                event_slug=event.slug,
                                event_title=event.title,
                                event_url=event.url,
                                city=event.city,
                                condition_id=b.condition_id,
                                market_id=b.market_id,
                                bucket_label=b.label,
                                token_id=b.no_token_id,
                                pair_token_id="",
                                side="NO",
                                order_type="MAKER",
                                limit_price=n_bid,
                                target_shares=shares,
                                est_cost_usd=cost,
                                est_fee_usd=0.0,
                                depth_usd=round(n_bid_usd + n_ask_usd, 2),
                                p_ens=round(p_no_ens, 4),
                                p_market=round(p_no_mkt, 4),
                                p_cal=round(p_no_cal, 4),
                                edge_pct=round(edge_n * 100.0, 2),
                                grade=grade,
                                reason_cn=(
                                    f"{event.healthy_models}模型/{event.ensemble_count}成员集成{p_no_ens*100:.1f}% | "
                                    f"市场{p_no_mkt*100:.1f}% | 收缩后{p_no_cal*100:.1f}% | "
                                    f"挂单{n_bid*100:.1f}¢(中价Alpha+{alpha_n*100:.1f}%) | "
                                    f"净优势+{edge_n*100:.1f}% | NWS:{nws_txt}"
                                ),
                                rejected_reason=rej,
                                created_at=now,
                                tick_size=tick,
                                neg_risk=bool(b.neg_risk),
                                order_min_size=req_min,
                                complement_token_id=b.yes_token_id,
                                p_side_mid=round(n_mid, 4),
                                expires_cap_iso=e2_expires_cap,
                            )
                            bucket_candidates.append(sig_n)

                # At most 1 Engine 2 signal per event.slug (prevents correlated double-betting)
                if bucket_candidates:
                    chosen_sig = max(bucket_candidates, key=_e2_rank_key)
                    prev = e2_best_by_slug.get(event.slug)
                    if prev is None or _e2_rank_key(chosen_sig) > _e2_rank_key(prev):
                        e2_best_by_slug[event.slug] = chosen_sig

            # ------------------------------------------------------------------
            # Engine 3: Dual-sided Maker Pair MERGE Sandbox (Shadow-only)
            # ------------------------------------------------------------------
            if (
                cfg.engine3_sandbox_enabled
                and day_status == "FUTURE"
                and event.is_metar_official
                and yes_book is not None
                and no_book is not None
            ):
                y_bid, y_ask = yes_book.best_bid, yes_book.best_ask
                n_bid, n_ask = no_book.best_bid, no_book.best_ask
                if (
                    y_bid is not None
                    and y_ask is not None
                    and n_bid is not None
                    and n_ask is not None
                    and 0.15 <= y_bid <= 0.80
                    and 0.15 <= n_bid <= 0.80
                    and y_bid < y_ask
                    and n_bid < n_ask
                ):
                    pair_sum = y_bid + n_bid
                    spread = 1.0 - pair_sum
                    ts_ok = True
                    if yes_book.timestamp_ms > 0 and no_book.timestamp_ms > 0:
                        ts_ok = abs(yes_book.timestamp_ms - no_book.timestamp_ms) <= 5000
                    l1_min_usd = min(y_bid * yes_book.best_bid_size, n_bid * no_book.best_bid_size)

                    if (
                        cfg.e3_min_spread - 1e-9 <= spread <= cfg.e3_max_spread + 1e-9
                        and pair_sum <= cfg.e3_max_pair_sum + 1e-9
                        and l1_min_usd >= 25.0
                        and ts_ok
                    ):
                        target_pair = min(cfg.max_trade_usd, 0.5 * (cfg.min_trade_usd + cfg.max_trade_usd))
                        shares = math.floor(((target_pair / pair_sum) + 1e-12) * 100.0) / 100.0
                        if shares < req_min:
                            shares = req_min
                        est_cost = round(shares * pair_sum, 4)
                        if shares * pair_sum > cfg.max_trade_usd + 1e-6:
                            rej = (
                                f"双边最低{req_min:.0f}份组合成本${est_cost:.2f}"
                                f"超单笔${cfg.max_trade_usd:.2f}上限"
                            )
                            shares_out = 0.0
                        else:
                            rej = ""
                            shares_out = shares

                        depth = min(
                            yes_book.top_bid_usd() + yes_book.top_ask_usd(),
                            no_book.top_bid_usd() + no_book.top_ask_usd(),
                        )
                        signals.append(
                            SignalCard(
                                signal_id=f"{ENGINE_MERGE_SANDBOX}:{cond_key}:YES+NO",
                                engine=ENGINE_MERGE_SANDBOX,
                                event_slug=event.slug,
                                event_title=event.title,
                                event_url=event.url,
                                city=event.city,
                                condition_id=b.condition_id,
                                market_id=b.market_id,
                                bucket_label=b.label,
                                token_id=b.yes_token_id,
                                pair_token_id=b.no_token_id,
                                side="YES+NO",
                                order_type="MAKER_PAIR",
                                limit_price=y_bid,
                                pair_no_price=n_bid,
                                target_shares=shares_out,
                                est_cost_usd=est_cost,
                                est_fee_usd=0.0,
                                depth_usd=round(depth, 2),
                                p_ens=round(b.p_ens, 4),
                                p_market=round(b.p_market, 4),
                                p_cal=1.0,
                                edge_pct=round(spread * 100.0, 2),
                                grade="SANDBOX",
                                reason_cn=(
                                    f"沙盒双边挂买: YES {y_bid*100:.1f}¢ + NO {n_bid*100:.1f}¢ = {pair_sum*100:.1f}¢ | "
                                    f"理论MERGE差价+{spread*100:.2f}% | L1深度${l1_min_usd:.0f} | 仅限模拟盘"
                                ),
                                rejected_reason=rej,
                                created_at=now,
                                tick_size=tick,
                                neg_risk=bool(b.neg_risk),
                                order_min_size=req_min,
                                complement_token_id=b.no_token_id,
                                entry_spread=round(spread, 4),
                            )
                        )

    signals.extend(e2_best_by_slug.values())
    signals.sort(key=lambda s: (s.rejected_reason != "", _GRADE_RANK.get(s.grade, 9), -s.edge_pct))
    return signals
