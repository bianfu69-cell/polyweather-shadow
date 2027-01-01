"""Ensemble calibration, Gaussian kernel dressing, METAR elimination, and Bayesian shrinkage."""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any
from zoneinfo import ZoneInfo

from polyweather.core.models import OrderBookSnapshot, WeatherEventData
from polyweather.storage.db import utc_now_iso

_SQRT2 = math.sqrt(2.0)


def _norm_cdf(x: float, mu: float, sigma: float) -> float:
    if math.isinf(x):
        return 0.0 if x < 0 else 1.0
    if sigma <= 1e-9:
        return 1.0 if x >= mu else 0.0
    return 0.5 * (1.0 + math.erf((x - mu) / (sigma * _SQRT2)))


def _extract_from_single_payload(payload: dict[str, Any], target_date_str: str, prefix: str) -> list[float]:
    daily = payload.get("daily")
    if not isinstance(daily, dict):
        return []
    times = daily.get("time")
    if not isinstance(times, list):
        return []
    try:
        idx = times.index(target_date_str)
    except ValueError:
        return []

    out: list[float] = []
    for key, vals in daily.items():
        if key == "time" or not str(key).startswith(prefix):
            continue
        if not isinstance(vals, list) or idx >= len(vals):
            continue
        val = vals[idx]
        if val is None:
            continue
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fval):
            out.append(fval)
    return out


def _classify_model_family(key: str) -> str | None:
    kl = str(key).lower()
    if "ecmwf" in kl:
        return "ecmwf"
    if "gefs" in kl or "gfs" in kl:
        return "gefs"
    if "icon" in kl:
        return "icon"
    return None


def _extract_by_model_single_payload(
    payload: dict[str, Any],
    target_date_str: str,
    prefix: str,
    groups: dict[str, list[float]],
) -> None:
    daily = payload.get("daily")
    if not isinstance(daily, dict):
        return
    times = daily.get("time")
    if not isinstance(times, list):
        return
    try:
        idx = times.index(target_date_str)
    except ValueError:
        return

    for key, vals in daily.items():
        key_str = str(key)
        if key_str == "time" or not key_str.startswith(prefix):
            continue
        fam = _classify_model_family(key_str)
        if fam is None:
            continue
        if not isinstance(vals, list) or idx >= len(vals):
            continue
        val = vals[idx]
        if val is None:
            continue
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fval):
            groups[fam].append(fval)


def extract_ensemble_by_model(
    ens_json: dict | list,
    target_date_str: str,
    temp_mode: str,
) -> dict[str, list[float]]:
    """Group finite Open-Meteo ensemble member values by model family (ecmwf/gefs/icon)."""
    groups: dict[str, list[float]] = {"ecmwf": [], "gefs": [], "icon": []}
    if not ens_json:
        return groups
    prefix = "temperature_2m_max" if str(temp_mode).upper() == "HIGH" else "temperature_2m_min"
    if isinstance(ens_json, list):
        for item in ens_json:
            if isinstance(item, dict):
                _extract_by_model_single_payload(item, target_date_str, prefix, groups)
    elif isinstance(ens_json, dict):
        _extract_by_model_single_payload(ens_json, target_date_str, prefix, groups)
    return groups


def extract_ensemble_members(ens_json: dict | list, target_date_str: str, temp_mode: str) -> list[float]:
    """Collect all finite Open-Meteo ensemble member values for target_date_str."""
    if not ens_json:
        return []
    prefix = "temperature_2m_max" if str(temp_mode).upper() == "HIGH" else "temperature_2m_min"
    if isinstance(ens_json, list):
        members: list[float] = []
        for item in ens_json:
            if isinstance(item, dict):
                members.extend(_extract_from_single_payload(item, target_date_str, prefix))
        return members
    if isinstance(ens_json, dict):
        return _extract_from_single_payload(ens_json, target_date_str, prefix)
    return []


def _bucket_bounds(low: float, high: float) -> tuple[float, float]:
    lo = -math.inf if (math.isinf(low) or low <= -500.0) else float(low) - 0.5
    hi = math.inf if (math.isinf(high) or high >= 500.0) else float(high) + 0.5
    return lo, hi


def _raw_market_prob(b: Any, books: dict[str, OrderBookSnapshot] | None = None) -> float:
    """Compute unified YES market probability combining yes_book and no_book."""
    yes_book = (books.get(b.yes_token_id) if books else None) or b.yes_book
    no_book = (books.get(b.no_token_id) if books else None) or b.no_book

    yb = float(yes_book.best_bid) if (yes_book is not None and yes_book.best_bid is not None) else None
    ya = float(yes_book.best_ask) if (yes_book is not None and yes_book.best_ask is not None) else None
    nb = float(no_book.best_bid) if (no_book is not None and no_book.best_bid is not None) else None
    na = float(no_book.best_ask) if (no_book is not None and no_book.best_ask is not None) else None

    bid_cands = [x for x in (yb, (1.0 - na) if na is not None else None) if x is not None]
    ask_cands = [x for x in (ya, (1.0 - nb) if nb is not None else None) if x is not None]

    y_bid = max(bid_cands) if bid_cands else None
    y_ask = min(ask_cands) if ask_cands else None

    if y_bid is not None and y_ask is not None:
        p = 0.5 * (y_bid + y_ask)
    elif y_bid is not None:
        p = y_bid
    elif y_ask is not None:
        if y_ask <= 0.005:
            return 0.0
        p = min(0.5 * y_ask, float(b.gamma_yes_price))
    else:
        p = float(b.gamma_yes_price)

    return max(0.0, min(1.0, p))


def _resolve_local_today(event: WeatherEventData, now_utc: dt.datetime | None = None) -> dt.date | None:
    now = now_utc if now_utc is not None else dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    if event.tz_name:
        try:
            return now.astimezone(ZoneInfo(event.tz_name)).date()
        except Exception:
            pass
    if event.tz_resolved:
        tz = dt.timezone(dt.timedelta(seconds=int(event.utc_offset_sec)))
        return now.astimezone(tz).date()
    return None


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


def calibrate_event_buckets(
    event: WeatherEventData,
    members: list[float],
    books: dict[str, OrderBookSnapshot],
    model_groups: dict[str, list[float]] | None = None,
) -> WeatherEventData:
    """Apply bias shift, equal-model dressing, METAR elimination, and Bayesian shrinkage."""
    if not event.buckets:
        event.calibrated = False
        event.updated_at = utc_now_iso()
        return event

    is_c = event.unit.upper() == "C"
    bias = float(event.applied_bias or 0.0)

    # Attach latest books
    for b in event.buckets:
        if b.yes_token_id in books:
            b.yes_book = books[b.yes_token_id]
        if b.no_token_id in books:
            b.no_book = books[b.no_token_id]

    # Group members by model family when supplied; otherwise infer healthy_models count
    if model_groups is not None:
        shifted_groups = {
            k: [float(m) + bias for m in (v or []) if m is not None and math.isfinite(float(m))]
            for k, v in model_groups.items()
        }
        healthy_families = [vals for vals in shifted_groups.values() if vals]
        event.healthy_models = len(healthy_families)
        shifted = [x for fv in healthy_families for x in fv]
    else:
        shifted = [float(m) + bias for m in members if m is not None and math.isfinite(float(m))]
        healthy_families = [shifted] if shifted else []
        n_mem = len(shifted)
        if n_mem >= 90:
            event.healthy_models = 3
        elif n_mem >= 40:
            event.healthy_models = 2
        elif n_mem > 0:
            event.healthy_models = 1
        else:
            event.healthy_models = 0

    # Equal-family-weighted ensemble stats
    event.ensemble_count = len(shifted)
    if healthy_families:
        fam_means = [sum(fv) / len(fv) for fv in healthy_families]
        mean_val = sum(fam_means) / len(healthy_families)
        event.ensemble_mean = round(mean_val, 3)
        if len(healthy_families) == 1:
            fv = healthy_families[0]
            if len(fv) >= 2:
                var = sum((x - mean_val) ** 2 for x in fv) / (len(fv) - 1)
                event.ensemble_std = round(math.sqrt(max(0.0, var)), 3)
            else:
                event.ensemble_std = 0.0
        else:
            var = sum(
                sum((x - mean_val) ** 2 for x in fv) / len(fv) for fv in healthy_families
            ) / len(healthy_families)
            event.ensemble_std = round(math.sqrt(max(0.0, var)), 3)
    else:
        event.ensemble_mean = None
        event.ensemble_std = None

    # NWS cross-check agreement
    if event.nws_temp is not None and event.ensemble_mean is not None:
        agree_tol = 1.8 if is_c else 3.2
        event.nws_agrees = abs(float(event.nws_temp) - event.ensemble_mean) <= agree_tol
    else:
        event.nws_agrees = None

    metar = event.metar
    temp_mode = event.temp_mode.upper()

    local_today: dt.date | None = None
    if metar is not None and metar.local_now_str:
        m_date = re.match(r"(\d{4}-\d{2}-\d{2})", str(metar.local_now_str).strip())
        if m_date:
            try:
                local_today = dt.date.fromisoformat(m_date.group(1))
            except ValueError:
                local_today = None
    if local_today is None:
        local_today = _resolve_local_today(event)

    try:
        td: dt.date | None = dt.date.fromisoformat(str(event.target_date))
    except ValueError:
        td = None

    if metar is not None:
        day_status = metar.day_status
    else:
        if local_today is not None and td is not None:
            if td < local_today:
                day_status = "PAST_NON_METAR"
            elif td == local_today:
                day_status = "IN_PROGRESS"
            else:
                day_status = "FUTURE"
        else:
            day_status = "FUTURE"

    can_metar_eliminate = bool(
        event.is_metar_official
        and event.tz_resolved
        and metar is not None
        and metar.is_official
    )

    # Check fully completed deterministic METAR outcome (strictly gated)
    if can_metar_eliminate and day_status == "COMPLETED_METAR" and metar.has_next_day_routine:
        win_val = metar.obs_max_rounded if temp_mode == "HIGH" else metar.obs_min_rounded
        if win_val is not None:
            matched_idx = None
            for i, b in enumerate(event.buckets):
                if b.low <= win_val <= b.high:
                    matched_idx = i
                    break
            if matched_idx is not None:
                for i, b in enumerate(event.buckets):
                    if i == matched_idx:
                        b.status_tag = "LOCKED_WIN"
                        b.p_market = 1.0
                        b.p_ens = 1.0
                        b.p_cal = 1.0
                    else:
                        b.status_tag = "LOCKED_LOSE"
                        b.p_market = 0.0
                        b.p_ens = 0.0
                        b.p_cal = 0.0
                event.shrinkage_w = 1.0
                event.calibrated = True
                event.updated_at = utc_now_iso()
                return event

    # Hard METAR deterministic elimination for in-progress / completed days (strictly gated)
    alive_indices: list[int] = []
    for i, b in enumerate(event.buckets):
        eliminated = False
        if can_metar_eliminate and day_status in ("IN_PROGRESS", "COMPLETED_METAR"):
            if temp_mode == "HIGH" and metar.obs_max_rounded is not None:
                if b.high < metar.obs_max_rounded:
                    eliminated = True
            elif temp_mode == "LOW" and metar.obs_min_rounded is not None:
                if b.low > metar.obs_min_rounded:
                    eliminated = True

        if eliminated:
            b.status_tag = "DEAD"
            b.p_market = 0.0
            b.p_ens = 0.0
            b.p_cal = 0.0
        else:
            b.status_tag = ""
            alive_indices.append(i)

    # Guard against accidental elimination of all buckets (e.g. bad station mapping)
    if not alive_indices:
        for i, b in enumerate(event.buckets):
            b.status_tag = ""
            alive_indices.append(i)

    # Normalized unified market consensus probabilities strictly over alive buckets
    raw_mkt_alive = {i: _raw_market_prob(event.buckets[i], books) for i in alive_indices}
    mkt_sum = sum(raw_mkt_alive.values())
    if mkt_sum > 1e-12:
        for i in alive_indices:
            event.buckets[i].p_market = round(raw_mkt_alive[i] / mkt_sum, 6)
    else:
        u_mkt = round(1.0 / len(alive_indices), 6)
        for i in alive_indices:
            event.buckets[i].p_market = u_mkt

    # Horizon-aware Gaussian kernel dressing bandwidth
    if day_status == "IN_PROGRESS":
        sigma_floor = 0.95 if is_c else 1.7
    else:
        day_offset = (td - local_today).days if (td is not None and local_today is not None) else 1
        if day_offset <= 1:
            sigma_floor = 1.50 if is_c else 2.7
        else:
            sigma_floor = 1.85 if is_c else 3.3

    ens_std = float(event.ensemble_std or 0.0)
    sigma_dress = math.sqrt(max(sigma_floor ** 2 - ens_std ** 2, (0.45 * sigma_floor) ** 2))

    # Late-evening intraday tightening & tail-center pull for IN_PROGRESS days
    dressed_families = healthy_families
    if can_metar_eliminate and day_status == "IN_PROGRESS" and healthy_families:
        hm = _parse_local_hour_min(metar.local_now_str)
        local_hour = hm[0] if hm is not None else None
        rem_hours = (24.0 - (hm[0] + hm[1] / 60.0)) if hm is not None else None

        if temp_mode == "HIGH" and metar.obs_max_raw is not None and local_hour is not None and local_hour >= 18:
            drop_thresh = 1.5 if is_c else 2.7
            cooled = (
                metar.latest_temp_unit is not None
                and float(metar.latest_temp_unit) <= float(metar.obs_max_raw) - drop_thresh
            )
            near_midnight = rem_hours is not None and rem_hours <= 3.0
            if cooled or near_midnight:
                cap = 0.35 if is_c else 0.65
                floor_tight = 0.15 if is_c else 0.25
                sigma_dress = min(cap, max(floor_tight, 0.25 * sigma_dress))
                obs_max_raw = float(metar.obs_max_raw)
                if cooled and metar.latest_temp_unit is not None:
                    drop = max(0.0, obs_max_raw - float(metar.latest_temp_unit))
                    shift_down = min(0.5 if is_c else 0.9, 0.15 * drop)
                    dressed_families = [
                        [min(m, obs_max_raw) - shift_down for m in fv] for fv in healthy_families
                    ]
                else:
                    dressed_families = [
                        [min(m, obs_max_raw) for m in fv]
                        for fv in healthy_families
                    ]

        elif temp_mode == "LOW" and metar.obs_min_raw is not None and local_hour is not None and local_hour >= 18:
            rise_thresh = 1.5 if is_c else 2.7
            warmed = (
                metar.latest_temp_unit is not None
                and float(metar.latest_temp_unit) >= float(metar.obs_min_raw) + rise_thresh
            )
            near_midnight = rem_hours is not None and rem_hours <= 3.0
            if warmed or near_midnight:
                cap = 0.35 if is_c else 0.65
                floor_tight = 0.15 if is_c else 0.25
                sigma_dress = min(cap, max(floor_tight, 0.25 * sigma_dress))
                obs_min_raw = float(metar.obs_min_raw)
                if warmed and metar.latest_temp_unit is not None:
                    rise = max(0.0, float(metar.latest_temp_unit) - obs_min_raw)
                    shift_up = min(0.5 if is_c else 0.9, 0.15 * rise)
                    dressed_families = [
                        [max(m, obs_min_raw) + shift_up for m in fv] for fv in healthy_families
                    ]
                else:
                    dressed_families = [
                        [max(m, obs_min_raw) for m in fv]
                        for fv in healthy_families
                    ]

    # Bayesian shrinkage weight (require healthy multi-model consensus & NWS agreement for full weight)
    std_tight_thresh = 1.2 if is_c else 2.2
    std_tight_non_us = 1.0 if is_c else 1.8
    if event.nws_agrees is False:
        w = 0.25
    elif event.healthy_models >= 2 and event.ensemble_count >= 60:
        if event.nws_agrees is True:
            w = 0.55
        elif (
            event.healthy_models >= 3
            and event.ensemble_std is not None
            and event.ensemble_std <= std_tight_non_us
        ):
            w = 0.45
        elif event.ensemble_std is not None and event.ensemble_std <= std_tight_thresh:
            w = 0.42
        else:
            w = 0.40
    else:
        w = 0.40
    event.shrinkage_w = w

    if dressed_families:
        n_fam = float(len(dressed_families))
        raw_ens: dict[int, float] = {}
        for i in alive_indices:
            b = event.buckets[i]
            lo, hi = _bucket_bounds(b.low, b.high)

            # Intraday boundary folding: absorb all censored mass into the achieved boundary bucket
            if can_metar_eliminate and day_status == "IN_PROGRESS":
                if (
                    temp_mode == "HIGH"
                    and metar.obs_max_rounded is not None
                    and b.low <= metar.obs_max_rounded <= b.high
                ):
                    lo = -math.inf
                elif (
                    temp_mode == "LOW"
                    and metar.obs_min_rounded is not None
                    and b.low <= metar.obs_min_rounded <= b.high
                ):
                    hi = math.inf

            fam_probs = [
                sum(_norm_cdf(hi, m, sigma_dress) - _norm_cdf(lo, m, sigma_dress) for m in fv) / len(fv)
                for fv in dressed_families
            ]
            raw_ens[i] = max(0.0, sum(fam_probs) / n_fam)

        ens_sum = sum(raw_ens.values())
        if ens_sum > 1e-12:
            for i in alive_indices:
                event.buckets[i].p_ens = raw_ens[i] / ens_sum
        else:
            u = 1.0 / len(alive_indices)
            for i in alive_indices:
                event.buckets[i].p_ens = u

        # Shrinkage blend with alive-renormalized market consensus -> effective weight equals w exactly
        raw_cal = {
            i: w * event.buckets[i].p_ens + (1.0 - w) * event.buckets[i].p_market
            for i in alive_indices
        }
        cal_sum = sum(raw_cal.values())
        for i in alive_indices:
            event.buckets[i].p_cal = raw_cal[i] / cal_sum if cal_sum > 1e-12 else event.buckets[i].p_ens
    else:
        alive_mkt_sum = sum(event.buckets[i].p_market for i in alive_indices)
        u = 1.0 / len(alive_indices)
        for i in alive_indices:
            event.buckets[i].p_ens = u
            event.buckets[i].p_cal = (
                event.buckets[i].p_market / alive_mkt_sum if alive_mkt_sum > 1e-12 else u
            )

    # Round cleanly while preserving exact 1.000000 normalization across alive buckets
    if alive_indices:
        for i in alive_indices:
            b = event.buckets[i]
            b.p_ens = round(b.p_ens, 6)
            b.p_cal = round(b.p_cal, 6)

        ens_diff = 1.0 - sum(event.buckets[i].p_ens for i in alive_indices)
        top_ens = max(alive_indices, key=lambda idx: event.buckets[idx].p_ens)
        event.buckets[top_ens].p_ens = round(max(0.0, event.buckets[top_ens].p_ens + ens_diff), 6)

        cal_diff = 1.0 - sum(event.buckets[i].p_cal for i in alive_indices)
        top_cal = max(alive_indices, key=lambda idx: event.buckets[idx].p_cal)
        event.buckets[top_cal].p_cal = round(max(0.0, event.buckets[top_cal].p_cal + cal_diff), 6)

    event.calibrated = True
    event.updated_at = utc_now_iso()
    return event


def compute_brier_skill_score(samples: list[dict[str, Any]]) -> tuple[float | None, int]:
    """Compute Brier Skill Score (%) vs market consensus on settled samples."""
    valid = [s for s in samples if s.get("outcome") is not None]
    if not valid:
        return None, 0

    bs_model = sum((float(s["p_model"]) - float(s["outcome"])) ** 2 for s in valid) / len(valid)
    bs_market = sum((float(s["p_market"]) - float(s["outcome"])) ** 2 for s in valid) / len(valid)
    if bs_market <= 1e-9:
        return None, 0

    bss_pct = round((1.0 - bs_model / bs_market) * 100.0, 2)
    return bss_pct, len(valid)
