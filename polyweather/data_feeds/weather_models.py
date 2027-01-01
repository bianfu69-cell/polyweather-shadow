"""Open-Meteo batched multi-model ensemble/hourly feeds, NWS US forecast, and station bias calibration."""

from __future__ import annotations

import datetime as dt
import math
import random
import threading
import time
import urllib.parse
from collections.abc import Iterable
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from polyweather.config import (
    ENSEMBLE_REFRESH_SEC,
    NWS_POINTS_URL,
    NWS_USER_AGENT,
    OPEN_METEO_ENSEMBLE_URL,
    OPEN_METEO_FORECAST_URL,
)
from polyweather.data_feeds.clob_rest import http_get_json
from polyweather.data_feeds.metar_client import _parse_obs_epoch, c_to_f, parse_metar_temp_c
from polyweather.data_feeds.station_meta import STATION_META_BY_ICAO, is_us_icao

_CACHE_LOCK = threading.Lock()
# Cache entries store (stored_at_mono, ttl_with_jitter_sec, payload)
_ENS_CACHE: dict[tuple[float, float, str, int, int], tuple[float, float, dict[str, Any]]] = {}
_HOURLY_CACHE: dict[tuple[float, float, str], tuple[float, float, dict[str, Any]]] = {}
_NWS_POINTS_CACHE: dict[tuple[float, float], tuple[float, str, str]] = {}
_NWS_FORECAST_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_TTL_SEC = float(ENSEMBLE_REFRESH_SEC)  # 900s
_CACHE_JITTER_MAX_SEC = 60.0
_NWS_POINTS_TTL_SEC = 86400.0
_NWS_FORECAST_TTL_SEC = 300.0
_OPEN_METEO_MODELS = "ecmwf_ifs025,gfs_seamless,icon_seamless"

_NWS_HEADERS = {
    "User-Agent": NWS_USER_AGENT,
    "Accept": "application/geo+json, application/json",
}


def _f_to_c(f: float) -> float:
    return (f - 32.0) * 5.0 / 9.0


def _jittered_ttl() -> float:
    return _TTL_SEC + random.uniform(0.0, _CACHE_JITTER_MAX_SEC)


def _evict_expired_locked(now_m: float) -> None:
    expired_ens = [k for k, (ts, ttl, _) in _ENS_CACHE.items() if (now_m - ts) >= ttl]
    for k in expired_ens:
        del _ENS_CACHE[k]
    expired_hr = [k for k, (ts, ttl, _) in _HOURLY_CACHE.items() if (now_m - ts) >= ttl]
    for k in expired_hr:
        del _HOURLY_CACHE[k]
    expired_pts = [k for k, (ts, _, _) in _NWS_POINTS_CACHE.items() if (now_m - ts) >= _NWS_POINTS_TTL_SEC]
    for k in expired_pts:
        del _NWS_POINTS_CACHE[k]
    expired_fc = [k for k, (ts, _) in _NWS_FORECAST_CACHE.items() if (now_m - ts) >= _NWS_FORECAST_TTL_SEC]
    for k in expired_fc:
        del _NWS_FORECAST_CACHE[k]


def _parse_retry_after(exc: httpx.HTTPStatusError) -> float:
    raw = exc.response.headers.get("Retry-After")
    if raw:
        try:
            return max(1.0, min(30.0, float(raw.strip())))
        except ValueError:
            pass
    return 2.0


def _fetch_json_with_retry(
    url: str,
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
    max_retries: int = 2,
) -> Any:
    for attempt in range(max_retries + 1):
        try:
            return http_get_json(url, timeout=timeout, headers=headers)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if attempt < max_retries and code == 429:
                time.sleep(_parse_retry_after(exc))
                continue
            if attempt < max_retries and code >= 500:
                time.sleep(1.0 * (attempt + 1))
                continue
            return None
        except Exception:
            if attempt < max_retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            return None
    return None


def _norm_coord_key(lat: float, lon: float, unit: str) -> tuple[float, float, str]:
    u = "F" if str(unit).upper() == "F" else "C"
    return (round(float(lat), 3), round(float(lon), 3), u)


def fetch_open_meteo_ensemble_batch(
    coords: Iterable[tuple[float, float, str]],
    forecast_days: int = 5,
    past_days: int = 1,
    force_refresh: bool = False,
) -> dict[tuple[float, float, str], dict[str, Any] | None]:
    """Fetch ECMWF/GFS/ICON daily ensemble temperatures batched by temperature unit."""
    days = max(1, int(forecast_days))
    p_days = max(0, int(past_days))
    unique_coords: list[tuple[float, float, str]] = list(
        dict.fromkeys(_norm_coord_key(lat, lon, unit) for (lat, lon, unit) in coords)
    )
    out: dict[tuple[float, float, str], dict[str, Any] | None] = {ck: None for ck in unique_coords}
    if not unique_coords:
        return out

    now_m = time.monotonic()
    pending_by_unit: dict[str, list[tuple[float, float, str]]] = {"C": [], "F": []}
    with _CACHE_LOCK:
        _evict_expired_locked(now_m)
        for ck in unique_coords:
            c_key = (ck[0], ck[1], ck[2], days, p_days)
            hit = None if force_refresh else _ENS_CACHE.get(c_key)
            if hit is not None and (now_m - hit[0]) < hit[1]:
                out[ck] = hit[2]
            else:
                pending_by_unit[ck[2]].append(ck)

    for u, group in pending_by_unit.items():
        if not group:
            continue
        temp_unit = "fahrenheit" if u == "F" else "celsius"
        params = urllib.parse.urlencode(
            {
                "latitude": ",".join(f"{ck[0]:.4f}" for ck in group),
                "longitude": ",".join(f"{ck[1]:.4f}" for ck in group),
                "daily": "temperature_2m_max,temperature_2m_min",
                "models": _OPEN_METEO_MODELS,
                "temperature_unit": temp_unit,
                "timezone": "auto",
                "forecast_days": days,
                "past_days": p_days,
            }
        )
        data = _fetch_json_with_retry(f"{OPEN_METEO_ENSEMBLE_URL}?{params}", timeout=18.0, max_retries=2)
        items: list[Any]
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict) and "daily" in data and len(group) == 1:
            items = [data]
        else:
            items = []

        if len(items) == len(group):
            store_m = time.monotonic()
            with _CACHE_LOCK:
                for ck, payload in zip(group, items):
                    if isinstance(payload, dict) and "daily" in payload:
                        c_key = (ck[0], ck[1], ck[2], days, p_days)
                        _ENS_CACHE[c_key] = (store_m, _jittered_ttl(), payload)
                        out[ck] = payload

    return out


def fetch_open_meteo_ensemble(
    lat: float,
    lon: float,
    unit: str,
    forecast_days: int = 5,
    past_days: int = 1,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Backward-compatible single-coordinate wrapper over fetch_open_meteo_ensemble_batch."""
    ck = _norm_coord_key(lat, lon, unit)
    res = fetch_open_meteo_ensemble_batch(
        [ck],
        forecast_days=forecast_days,
        past_days=past_days,
        force_refresh=force_refresh,
    )
    return res.get(ck)


def fetch_open_meteo_hourly_batch(
    coords: Iterable[tuple[float, float, str]],
    force_refresh: bool = False,
) -> dict[tuple[float, float, str], dict[str, Any] | None]:
    """Fetch Open-Meteo hourly temperature_2m for the exact 3 ensemble models, batched by unit."""
    unique_coords: list[tuple[float, float, str]] = list(
        dict.fromkeys(_norm_coord_key(lat, lon, unit) for (lat, lon, unit) in coords)
    )
    out: dict[tuple[float, float, str], dict[str, Any] | None] = {ck: None for ck in unique_coords}
    if not unique_coords:
        return out

    now_m = time.monotonic()
    pending_by_unit: dict[str, list[tuple[float, float, str]]] = {"C": [], "F": []}
    with _CACHE_LOCK:
        _evict_expired_locked(now_m)
        for ck in unique_coords:
            hit = None if force_refresh else _HOURLY_CACHE.get(ck)
            if hit is not None and (now_m - hit[0]) < hit[1]:
                out[ck] = hit[2]
            else:
                pending_by_unit[ck[2]].append(ck)

    for u, group in pending_by_unit.items():
        if not group:
            continue
        temp_unit = "fahrenheit" if u == "F" else "celsius"
        params = urllib.parse.urlencode(
            {
                "latitude": ",".join(f"{ck[0]:.4f}" for ck in group),
                "longitude": ",".join(f"{ck[1]:.4f}" for ck in group),
                "hourly": "temperature_2m",
                "models": _OPEN_METEO_MODELS,
                "past_days": 2,
                "forecast_days": 3,
                "timezone": "UTC",
                "temperature_unit": temp_unit,
            }
        )
        data = _fetch_json_with_retry(f"{OPEN_METEO_FORECAST_URL}?{params}", timeout=18.0, max_retries=2)
        items: list[Any]
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict) and "hourly" in data and len(group) == 1:
            items = [data]
        else:
            items = []

        if len(items) == len(group):
            store_m = time.monotonic()
            with _CACHE_LOCK:
                for ck, payload in zip(group, items):
                    if isinstance(payload, dict) and "hourly" in payload:
                        _HOURLY_CACHE[ck] = (store_m, _jittered_ttl(), payload)
                        out[ck] = payload

    return out


def fetch_open_meteo_hourly(
    lat: float,
    lon: float,
    unit: str,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Backward-compatible single-coordinate wrapper over fetch_open_meteo_hourly_batch."""
    ck = _norm_coord_key(lat, lon, unit)
    res = fetch_open_meteo_hourly_batch([ck], force_refresh=force_refresh)
    return res.get(ck)


def _fetch_nws_payload(url: str) -> dict[str, Any] | None:
    now_m = time.monotonic()
    with _CACHE_LOCK:
        hit = _NWS_FORECAST_CACHE.get(url)
        if hit and (now_m - hit[0]) < _NWS_FORECAST_TTL_SEC:
            return hit[1]
    fetched = _fetch_json_with_retry(url, timeout=10.0, headers=_NWS_HEADERS, max_retries=2)
    if isinstance(fetched, dict):
        with _CACHE_LOCK:
            _NWS_FORECAST_CACHE[url] = (time.monotonic(), fetched)
        return fetched
    return None


def _convert_nws_temp(val: float, from_unit: str, target_unit: str) -> float:
    fu = from_unit.strip().upper()
    tu = target_unit.strip().upper()
    if fu == "F" and tu == "C":
        return _f_to_c(val)
    if fu == "C" and tu == "F":
        return c_to_f(val)
    return val


def _resolve_nws_local_today(icao: str, fallback_tz: dt.tzinfo | None = None) -> dt.date:
    meta = STATION_META_BY_ICAO.get((icao or "").strip().upper())
    if meta and meta.iana_tz:
        try:
            return dt.datetime.now(ZoneInfo(meta.iana_tz)).date()
        except (ZoneInfoNotFoundError, ValueError):
            pass
    tz = fallback_tz if fallback_tz is not None else dt.timezone.utc
    return dt.datetime.now(tz).date()


def fetch_nws_forecast(
    icao: str,
    lat: float,
    lon: float,
    target_date: dt.date,
    temp_mode: str,
    unit: str,
    is_us: bool = False,
) -> tuple[float | None, str]:
    """Fetch US NWS forecast for US stations (K/PA/PH/TJ/PG or is_us=True).

    Queries properties.forecastHourly over exact local calendar day target_date 00:00-23:59
    to avoid 24h LOW off-by-one and 18:00 disappearance bugs; falls back to properties.forecast.
    """
    if not (is_us or is_us_icao(icao)):
        return None, ""

    pt_key = (round(float(lat), 3), round(float(lon), 3))
    now_m = time.monotonic()
    forecast_hourly_url = ""
    forecast_url = ""
    with _CACHE_LOCK:
        pt_hit = _NWS_POINTS_CACHE.get(pt_key)
        if pt_hit and (now_m - pt_hit[0]) < _NWS_POINTS_TTL_SEC:
            forecast_hourly_url, forecast_url = pt_hit[1], pt_hit[2]

    if not forecast_hourly_url and not forecast_url:
        pt_data = _fetch_json_with_retry(
            f"{NWS_POINTS_URL}/{lat:.4f},{lon:.4f}",
            timeout=10.0,
            headers=_NWS_HEADERS,
            max_retries=2,
        )
        if isinstance(pt_data, dict):
            props = pt_data.get("properties") or {}
            forecast_hourly_url = str(props.get("forecastHourly") or "").strip()
            forecast_url = str(props.get("forecast") or "").strip()
            if forecast_hourly_url or forecast_url:
                with _CACHE_LOCK:
                    _NWS_POINTS_CACHE[pt_key] = (time.monotonic(), forecast_hourly_url, forecast_url)

    unit_norm = "F" if str(unit).upper() == "F" else "C"
    want_low = str(temp_mode).upper() == "LOW"

    # 1) Prefer forecastHourly for exact local calendar day 00:00-23:59 min/max
    if forecast_hourly_url:
        hr_data = _fetch_nws_payload(forecast_hourly_url)
        if hr_data:
            periods = (hr_data.get("properties") or {}).get("periods") or []
            day_samples: list[tuple[float, str]] = []
            sample_tz: dt.tzinfo | None = None
            for period in periods:
                if not isinstance(period, dict):
                    continue
                start_raw = str(period.get("startTime") or "").strip()
                if not start_raw:
                    continue
                try:
                    p_dt = dt.datetime.fromisoformat(start_raw)
                except ValueError:
                    continue
                if sample_tz is None and p_dt.tzinfo is not None:
                    sample_tz = p_dt.tzinfo
                if p_dt.date() != target_date:
                    continue
                raw_temp = period.get("temperature")
                if raw_temp is None:
                    continue
                try:
                    temp_val = float(raw_temp)
                except (TypeError, ValueError):
                    continue
                p_unit = str(period.get("temperatureUnit") or "F")
                conv = _convert_nws_temp(temp_val, p_unit, unit_norm)
                desc = str(period.get("shortForecast") or "").strip()
                day_samples.append((conv, desc))
            local_today = _resolve_nws_local_today(icao, fallback_tz=sample_tz)
            if target_date == local_today:
                if len(day_samples) >= 18:
                    chosen = min(day_samples, key=lambda x: x[0]) if want_low else max(day_samples, key=lambda x: x[0])
                    return round(chosen[0], 2), chosen[1]
                return None, ""
            if day_samples:
                chosen = min(day_samples, key=lambda x: x[0]) if want_low else max(day_samples, key=lambda x: x[0])
                return round(chosen[0], 2), chosen[1]

    # 2) Fallback to 12h period forecast only if forecastHourly fails or has no matching day
    if forecast_url:
        fc_data = _fetch_nws_payload(forecast_url)
        if fc_data:
            want_daytime = not want_low
            expected_date = (target_date - dt.timedelta(days=1)) if want_low else target_date
            periods = (fc_data.get("properties") or {}).get("periods") or []
            for period in periods:
                if not isinstance(period, dict):
                    continue
                start_raw = str(period.get("startTime") or "").strip()
                if not start_raw:
                    continue
                try:
                    p_date = dt.datetime.fromisoformat(start_raw).date()
                except ValueError:
                    if not start_raw.startswith(expected_date.isoformat()):
                        continue
                    p_date = expected_date
                if p_date != expected_date:
                    continue
                if bool(period.get("isDaytime", True)) != want_daytime:
                    continue
                raw_temp = period.get("temperature")
                if raw_temp is None:
                    continue
                try:
                    temp_val = float(raw_temp)
                except (TypeError, ValueError):
                    continue
                p_unit = str(period.get("temperatureUnit") or "F")
                conv = _convert_nws_temp(temp_val, p_unit, unit_norm)
                desc = str(period.get("shortForecast") or "").strip()
                return round(conv, 2), desc

    return None, ""


def _build_hourly_model_epoch_map(hourly_utc: dict[str, Any] | None) -> dict[int, float]:
    model_by_epoch: dict[int, float] = {}
    if not isinstance(hourly_utc, dict):
        return model_by_epoch
    hourly = hourly_utc.get("hourly") or {}
    times = hourly.get("time") or []
    if not isinstance(times, list) or not times:
        return model_by_epoch

    temp_series: list[list[Any]] = []
    if isinstance(hourly.get("temperature_2m"), list):
        temp_series.append(hourly["temperature_2m"])
    else:
        for k, v in hourly.items():
            if str(k).startswith("temperature_2m") and isinstance(v, list):
                temp_series.append(v)

    if not temp_series:
        return model_by_epoch

    for idx, t_str in enumerate(times):
        if not t_str:
            continue
        try:
            parsed = dt.datetime.fromisoformat(str(t_str).strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            epoch = int(parsed.timestamp())
        except ValueError:
            continue

        vals: list[float] = []
        for series in temp_series:
            if idx < len(series) and series[idx] is not None:
                try:
                    fv = float(series[idx])
                    if math.isfinite(fv):
                        vals.append(fv)
                except (TypeError, ValueError):
                    continue
        if vals:
            model_by_epoch[epoch] = sum(vals) / len(vals)
    return model_by_epoch


def _interpolate_model_temp(model_by_epoch: dict[int, float], obs_epoch: int) -> float | None:
    if obs_epoch in model_by_epoch:
        return model_by_epoch[obs_epoch]
    h0 = (obs_epoch // 3600) * 3600
    h1 = h0 + 3600
    v0 = model_by_epoch.get(h0)
    v1 = model_by_epoch.get(h1)
    if v0 is not None and v1 is not None:
        w = (obs_epoch - h0) / 3600.0
        return (1.0 - w) * v0 + w * v1
    if v0 is not None and (obs_epoch - h0) <= 1800:
        return v0
    if v1 is not None and (h1 - obs_epoch) <= 1800:
        return v1
    return None


def compute_station_bias(
    metar_rows: list[dict[str, Any]],
    hourly_utc: dict[str, Any] | None,
    unit: str,
    utc_offset_sec: int,
    local_today: dt.date,
    temp_mode: str,
    prior_biases: list[float] | None = None,
    tz_name: str = "",
    target_obs_date: dt.date | None = None,
) -> tuple[float, float, int]:
    """Estimate dampened station temperature bias (obs - model) in requested unit.

    Uses IANA ZoneInfo when tz_name is provided, linearly interpolates hourly model
    temperatures at exact METAR timestamps, and restricts to obs_local.date() == obs_date.
    Returns (applied_dampened_bias, raw_live_bias, sample_count).
    """
    unit_norm = "F" if str(unit).upper() == "F" else "C"
    cap = 4.5 if unit_norm == "F" else 2.5
    outlier_limit = 27.0 if unit_norm == "F" else 15.0

    model_by_epoch = _build_hourly_model_epoch_map(hourly_utc)

    station_tz: dt.tzinfo
    if (tz_name or "").strip():
        try:
            station_tz = ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            station_tz = dt.timezone(dt.timedelta(seconds=int(utc_offset_sec)))
    else:
        station_tz = dt.timezone(dt.timedelta(seconds=int(utc_offset_sec)))

    obs_date = target_obs_date if target_obs_date is not None else local_today
    diffs_window: list[float] = []
    mode = str(temp_mode).upper()
    seen_epochs: set[int] = set()

    for row in metar_rows or []:
        if not isinstance(row, dict):
            continue
        raw_ob = str(row.get("rawOb") or "")
        temp_c, _ = parse_metar_temp_c(raw_ob)
        if temp_c is None:
            continue
        obs_epoch = _parse_obs_epoch(row)
        if obs_epoch is None or obs_epoch in seen_epochs:
            continue
        seen_epochs.add(obs_epoch)

        obs_utc = dt.datetime.fromtimestamp(obs_epoch, tz=dt.timezone.utc)
        obs_local = obs_utc.astimezone(station_tz)
        if obs_local.date() != obs_date:
            continue

        model_val = _interpolate_model_temp(model_by_epoch, obs_epoch)
        if model_val is None:
            continue

        obs_val = c_to_f(temp_c) if unit_norm == "F" else temp_c
        diff = obs_val - model_val
        if abs(diff) > outlier_limit:
            continue

        hr = obs_local.hour
        if mode == "LOW" and (hr <= 8 or hr >= 22):
            diffs_window.append(diff)
        elif mode != "LOW" and 11 <= hr <= 18:
            diffs_window.append(diff)

    live_diffs = diffs_window
    sample_count = len(live_diffs)
    has_live_bias = sample_count >= 4
    raw_live_bias = (sum(live_diffs) / sample_count) if has_live_bias else 0.0

    clean_priors = [float(b) for b in (prior_biases or []) if abs(float(b)) <= outlier_limit]
    if has_live_bias and clean_priors:
        prior_mean = sum(clean_priors) / len(clean_priors)
        raw_blended = 0.65 * raw_live_bias + 0.35 * prior_mean
    elif has_live_bias:
        raw_blended = raw_live_bias
    elif clean_priors:
        raw_blended = sum(clean_priors) / len(clean_priors)
    else:
        raw_blended = 0.0

    applied_bias = max(-cap, min(cap, 0.5 * raw_blended))
    return round(applied_bias, 3), round(raw_live_bias, 3), sample_count
