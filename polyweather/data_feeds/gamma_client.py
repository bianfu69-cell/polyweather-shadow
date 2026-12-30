"""Polymarket Gamma API client for active temperature weather events."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import threading
import time
import unicodedata
import urllib.parse
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from polyweather.config import GAMMA_BASE, MIN_ORDER_SHARES, TICK_SIZE
from polyweather.core.models import BucketData, WeatherEventData
from polyweather.data_feeds.clob_rest import http_get_json
from polyweather.data_feeds.metar_client import extract_metar_icao
from polyweather.data_feeds.station_meta import (
    STATION_META_BY_CITY,
    fetch_awc_stationinfo,
    is_us_icao,
    resolve_station,
)

MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# Exported for backward compatibility; sourced from authoritative station_meta
CITY_COORDS: dict[str, tuple[float, float]] = {
    city: (meta.lat, meta.lon) for city, meta in STATION_META_BY_CITY.items()
}

_SORTED_CITY_KEYS = sorted(CITY_COORDS.keys(), key=len, reverse=True)
_MONTH_PATTERN = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
_DATE_RE = re.compile(
    rf"\b({_MONTH_PATTERN})\b[\s.-]+(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:[\s,.-]+(20\d{{2}}))?",
    flags=re.IGNORECASE,
)

_BETWEEN_RANGE_RE = re.compile(
    r"\bbetween\s+(-?\d+(?:\.\d+)?)\s*(?:°\s*[CF])?\s*(?:and|to|-)\s*(-?\d+(?:\.\d+)?)\s*°?\s*([CF])\b",
    flags=re.IGNORECASE,
)
_DASH_RANGE_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*(?:°\s*[CF])?\s*(?:-|to)\s*(-?\d+(?:\.\d+)?)\s*°?\s*([CF])\b",
    flags=re.IGNORECASE,
)
_SINGLE_TEMP_RE = re.compile(
    r"(<=|≤|>=|≥)?\s*(-?\d+(?:\.\d+)?)\s*(?:\+\s*°?\s*([CF])\b|°?\s*([CF])\s*\+|°?\s*([CF])\b)",
    flags=re.IGNORECASE,
)
_LOWER_BOUND_RE = re.compile(
    r"(?:<=|≤|\bor\s+(?:below|lower|less)\b|\bbelow\b|\bunder\b|\blower\s+than\b)",
    flags=re.IGNORECASE,
)
_UPPER_BOUND_RE = re.compile(
    r"(?:>=|≥|\bor\s+(?:higher|above|more)\b|\babove\b|\bhigher\s+than\b)",
    flags=re.IGNORECASE,
)

_GAMMA_ERR_LOCK = threading.Lock()
_last_gamma_error: str = ""


def get_last_gamma_error() -> str:
    """Return the most recent Gamma API error message, or empty string if healthy."""
    with _GAMMA_ERR_LOCK:
        return _last_gamma_error


def clear_gamma_error() -> None:
    """Clear the last recorded Gamma API error."""
    global _last_gamma_error
    with _GAMMA_ERR_LOCK:
        _last_gamma_error = ""


def _set_gamma_error(msg: str) -> None:
    global _last_gamma_error
    with _GAMMA_ERR_LOCK:
        _last_gamma_error = msg


def _normalize_ascii(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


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


def _to_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_end_date(end_date_raw: Any) -> dt.date | None:
    if not isinstance(end_date_raw, str) or not end_date_raw.strip():
        return None
    txt = end_date_raw.strip()
    try:
        return dt.datetime.fromisoformat(txt.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return dt.date.fromisoformat(txt[:10])
        except ValueError:
            return None


def parse_target_date_from_event(ev: dict[str, Any]) -> dt.date | None:
    """Parse target date safely across year boundaries, rejecting monthly titles without a day."""
    today = dt.datetime.now(dt.timezone.utc).date()
    slug = (ev.get("slug") or "").lower()
    title = (ev.get("title") or "").lower()

    m = _DATE_RE.search(slug)
    if not m or not m.group(3):
        m_title = _DATE_RE.search(title)
        if m_title and (m_title.group(3) or not m):
            m = m_title
    if not m:
        return None

    month = MONTH_MAP[m.group(1).lower()]
    day = int(m.group(2))
    if m.group(3):
        year = int(m.group(3))
    else:
        end_d = _parse_end_date(ev.get("endDate"))
        if end_d is not None:
            candidates: list[dt.date] = []
            for y in (end_d.year - 1, end_d.year, end_d.year + 1):
                try:
                    candidates.append(dt.date(y, month, day))
                except ValueError:
                    continue
            if candidates:
                best = min(candidates, key=lambda d: abs((d - end_d).days))
                return best
        if month < today.month - 2:
            year = today.year + 1
        elif month > today.month + 9:
            year = today.year - 1
        else:
            year = today.year
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def parse_bucket_bounds(label: str) -> tuple[float, float, str] | None:
    """Parse Polymarket weather bucket label into (low, high, unit 'F'|'C').

    Anchors numbers to °?[CF] so dates inside full question texts are never misread.
    """
    s = (label or "").replace("−", "-").replace("–", "-").replace("—", "-").strip()
    if not s:
        return None

    m_between = _BETWEEN_RANGE_RE.search(s)
    if m_between:
        a, b = float(m_between.group(1)), float(m_between.group(2))
        unit = m_between.group(3).upper()
        return (min(a, b), max(a, b), unit)

    m_range = _DASH_RANGE_RE.search(s)
    if m_range:
        a, b = float(m_range.group(1)), float(m_range.group(2))
        unit = m_range.group(3).upper()
        return (min(a, b), max(a, b), unit)

    m_single = _SINGLE_TEMP_RE.search(s)
    if not m_single:
        return None

    op = m_single.group(1) or ""
    val = float(m_single.group(2)) + 0.0
    unit = (m_single.group(3) or m_single.group(4) or m_single.group(5) or "").upper()
    if unit not in ("C", "F"):
        return None

    has_plus = bool(m_single.group(3) or m_single.group(4))
    if op in ("<=", "≤") or _LOWER_BOUND_RE.search(s):
        return (-math.inf, val, unit)
    if op in (">=", "≥") or has_plus or _UPPER_BOUND_RE.search(s):
        return (val, math.inf, unit)
    return (val, val, unit)


def _extract_city(title: str) -> str:
    m = re.search(r"temperature\s+in\s+(.+?)\s+on\s+", title or "", flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    norm = _normalize_ascii(title)
    for key in _SORTED_CITY_KEYS:
        if re.search(rf"\b{re.escape(key)}\b", norm):
            return key.upper() if key == "nyc" else key.title()
    return "Unknown"


def _compute_utc_offset_sec(tz_name: str, target_date: dt.date) -> int:
    if not tz_name:
        return 0
    try:
        tz = ZoneInfo(tz_name)
        noon_local = dt.datetime.combine(target_date, dt.time(12, 0), tzinfo=tz)
        off = noon_local.utcoffset()
        return int(off.total_seconds()) if off is not None else 0
    except (ZoneInfoNotFoundError, ValueError):
        return 0


def _fetch_gamma_page(params: dict[str, Any]) -> Any:
    url = f"{GAMMA_BASE}/events?{urllib.parse.urlencode(params)}"
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            return http_get_json(url, timeout=15.0)
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.8)
    assert last_exc is not None
    raise last_exc


def fetch_active_weather_events(limit: int = 50, pages: int = 6) -> list[WeatherEventData]:
    """Fetch active Polymarket highest/lowest temperature events from Gamma API.

    Note: Gamma rejects limit=100 with HTTP 406, so limit is strictly capped at 50.
    Retries transient errors once and propagates page-0 errors instead of swallowing silently.
    """
    safe_limit = max(1, min(int(limit), 50))
    safe_pages = max(1, int(pages))
    raw_events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for page in range(safe_pages):
        params = {
            "active": "true",
            "closed": "false",
            "limit": safe_limit,
            "offset": page * safe_limit,
            "tag_slug": "weather",
            "order": "volume24hr",
            "ascending": "false",
        }
        try:
            batch = _fetch_gamma_page(params)
        except Exception as exc:
            _set_gamma_error(str(exc) or exc.__class__.__name__)
            if page == 0:
                raise
            break

        if page == 0:
            clear_gamma_error()

        if not isinstance(batch, list) or not batch:
            break
        for ev in batch:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("id") or "")
            if eid and eid not in seen_ids:
                seen_ids.add(eid)
                raw_events.append(ev)
        if len(batch) < safe_limit:
            break

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    results: list[WeatherEventData] = []

    for ev in raw_events:
        title = str(ev.get("title") or "").strip()
        title_low = title.lower()
        if "highest temperature" not in title_low and "lowest temperature" not in title_low:
            continue
        temp_mode = "LOW" if "lowest temperature" in title_low else "HIGH"

        target_date = parse_target_date_from_event(ev)
        if target_date is None:
            continue

        raw_mkts = ev.get("markets") or []
        buckets: list[BucketData] = []
        unit: str | None = None
        meta_text_parts: list[str] = []

        for m in raw_mkts:
            if not isinstance(m, dict):
                continue
            if (
                not m.get("active")
                or m.get("closed")
                or not m.get("acceptingOrders", True)
                or m.get("enableOrderBook") is False
            ):
                continue
            outcomes = _parse_json_list(m.get("outcomes"))
            prices = [_to_float(x) for x in _parse_json_list(m.get("outcomePrices"))]
            token_ids = _parse_json_list(m.get("clobTokenIds"))
            if len(outcomes) != 2 or len(prices) != 2 or len(token_ids) != 2:
                continue

            o0 = str(outcomes[0] or "").strip().lower()
            o1 = str(outcomes[1] or "").strip().lower()
            if o0 == "yes" and o1 == "no":
                yes_idx, no_idx = 0, 1
            elif o0 == "no" and o1 == "yes":
                yes_idx, no_idx = 1, 0
            else:
                continue

            label = str(m.get("groupItemTitle") or m.get("question") or "").strip()
            parsed = parse_bucket_bounds(label)
            if not parsed and m.get("question"):
                parsed = parse_bucket_bounds(str(m.get("question") or ""))
            if not parsed:
                continue
            lo, hi, u = parsed
            unit = unit or u

            res_src = str(m.get("resolutionSource") or "").strip()
            desc = str(m.get("description") or "").strip()
            if res_src or desc:
                meta_text_parts.append(f"{res_src} {desc}")

            yes_p = prices[yes_idx] if prices[yes_idx] is not None else 0.5
            no_p = prices[no_idx] if prices[no_idx] is not None else max(0.0, 1.0 - yes_p)
            order_min = _to_float(m.get("orderMinSize"), MIN_ORDER_SHARES) or MIN_ORDER_SHARES
            tick_val = _to_float(m.get("orderPriceMinTickSize"), TICK_SIZE)
            tick_size = tick_val if (tick_val is not None and tick_val > 0.0) else TICK_SIZE

            buckets.append(
                BucketData(
                    market_id=str(m.get("id") or ""),
                    condition_id=str(m.get("conditionId") or ""),
                    question=str(m.get("question") or ""),
                    label=label,
                    low=lo,
                    high=hi,
                    unit=u,
                    yes_token_id=str(token_ids[yes_idx]),
                    no_token_id=str(token_ids[no_idx]),
                    order_min_size=order_min,
                    fees_enabled=bool(m.get("feesEnabled", False)),
                    neg_risk=bool(m.get("negRisk", False)),
                    tick_size=tick_size,
                    gamma_yes_price=yes_p,
                    gamma_no_price=no_p,
                )
            )

        if len(buckets) < 2 or not unit:
            continue
        buckets.sort(key=lambda b: (b.low, b.high))

        meta_text = "\n".join(meta_text_parts[:2])
        is_metar_official = "aviationweather.gov" in meta_text.lower()
        icao = extract_metar_icao(meta_text)

        city = _extract_city(title)
        resolved = resolve_station(city, icao)
        if resolved is None and city == "Unknown":
            resolved = resolve_station(title, icao)

        if resolved is not None:
            lat, lon, tz_name, is_us_station = resolved
            tz_resolved = bool(tz_name)
            utc_offset_sec = _compute_utc_offset_sec(tz_name, target_date)
        elif icao:
            awc_coords = fetch_awc_stationinfo(icao)
            if awc_coords is None:
                continue
            lat, lon = awc_coords
            tz_name = ""
            tz_resolved = False
            is_us_station = is_us_icao(icao)
            utc_offset_sec = 0
        else:
            continue

        slug = str(ev.get("slug") or "").strip()
        results.append(
            WeatherEventData(
                event_id=str(ev.get("id") or ""),
                slug=slug,
                title=title,
                city=city,
                temp_mode=temp_mode,
                target_date=target_date.isoformat(),
                unit=unit,
                icao=icao,
                is_metar_official=is_metar_official,
                lat=lat,
                lon=lon,
                utc_offset_sec=utc_offset_sec,
                volume_24h=_to_float(ev.get("volume24hr"), 0.0) or 0.0,
                end_date=str(ev.get("endDate") or ""),
                url=f"https://polymarket.com/event/{slug}" if slug else "",
                tz_name=tz_name,
                tz_resolved=tz_resolved,
                is_us_station=is_us_station,
                buckets=buckets,
                updated_at=now_iso,
            )
        )

    return results
