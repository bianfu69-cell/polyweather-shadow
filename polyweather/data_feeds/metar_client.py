"""AviationWeather.gov (AWC) METAR parser, batch client, and DST-aware daily summary builder."""

from __future__ import annotations

import calendar
import datetime as dt
import math
import re
import time
import urllib.parse
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from polyweather.config import AWC_METAR_URL
from polyweather.core.models import MetarObs, MetarSummary
from polyweather.data_feeds.clob_rest import http_get_json

_SPECI_RE = re.compile(r"^SPECI(?:\s|$)", re.IGNORECASE)
_RMK_SPLIT_RE = re.compile(r"\bRMK\b", re.IGNORECASE)
_TEMPO_BECMG_SPLIT_RE = re.compile(r"\b(?:TEMPO|BECMG)\b", re.IGNORECASE)
_T_GROUP_RE = re.compile(r"\bT([01])(\d{3})\d{4}\b")
_BODY_TEMP_RE = re.compile(r"(?:^|\s)(M?\d{2})/(M?\d{2}|/{2}|XX)?(?=\s|=|$)")
_AWC_URL_ICAO_RE = re.compile(r"aviationweather\.gov/api/data/metar\?[^\s]*ids=([A-Z0-9]{4})", re.IGNORECASE)
_PAREN_ICAO_RE = re.compile(r"\(([A-Z]{4})\)")
_DDHHMMZ_RE = re.compile(r"\b(\d{2})(\d{2})(\d{2})Z\b")
_COR_RE = re.compile(r"\bCOR\b", re.IGNORECASE)

_NON_ICAO_ACRONYMS: frozenset[str] = frozenset(
    {
        "NOAA", "CEST", "NZDT", "HKST", "ASOS", "AEDT", "AWOS", "USDC",
        "ADDT", "ACDT", "ACST", "AEST", "AWST", "CDST", "MDST", "PDST",
        "EDST", "TIME", "TEMP", "INFO", "NOTE", "AUTO", "CORR", "DATA", "TEST",
    }
)
_BATCH_ICAO_CHUNK = 3


def round_half_up(x: float) -> int:
    """Polymarket official rounding rule: half values round up toward +infinity."""
    return math.floor(x + 0.5)


def c_to_f(c: float) -> float:
    """Convert Celsius to Fahrenheit."""
    return c * 9.0 / 5.0 + 32.0


def parse_metar_temp_c(raw_ob: str) -> tuple[float | None, bool]:
    """Parse METAR temperature in Celsius strictly per Polymarket's official rule.

    Returns (temp_c, used_t_group):
      1) If stripped raw_ob starts with case-insensitive SPECI, return (None, False).
      2) Split strictly on RMK; search 8-digit T-group ONLY in rmk_part.
      3) Strip TEMPO/BECMG suffixes from body_part and fall back to body XX/YY group.
    """
    if not raw_ob:
        return None, False
    s = raw_ob.strip()
    if _SPECI_RE.match(s):
        return None, False

    parts = _RMK_SPLIT_RE.split(s, maxsplit=1)
    body_part = parts[0]
    rmk_part = parts[1] if len(parts) > 1 else ""

    mt = _T_GROUP_RE.search(rmk_part)
    if mt:
        sign = -1.0 if mt.group(1) == "1" else 1.0
        val = sign * (int(mt.group(2)) / 10.0)
        return val + 0.0, True

    body_clean = _TEMPO_BECMG_SPLIT_RE.split(body_part, maxsplit=1)[0]
    mb = _BODY_TEMP_RE.search(body_clean)
    if mb:
        t_str = mb.group(1)
        if t_str.startswith("M"):
            val = -float(int(t_str[1:]))
        else:
            val = float(int(t_str))
        return val + 0.0, False

    return None, False


def extract_metar_icao(text: str) -> str | None:
    """Extract 4-character ICAO station code from AWC URL or parenthesized station tag."""
    if not text:
        return None
    m = _AWC_URL_ICAO_RE.search(text)
    if m:
        return m.group(1).upper()
    for m2 in _PAREN_ICAO_RE.finditer(text):
        cand = m2.group(1).upper()
        if cand not in _NON_ICAO_ACRONYMS:
            return cand
    return None


def fetch_metar_batch(
    icaos: list[str],
    hours: int = 48,
    date_utc: str | None = None,
) -> dict[str, list[dict[str, Any]] | None]:
    """Fetch METAR JSON observations in chunks of 3 ICAOs with retries and truncation splitting.

    Returns {ICAO: list[dict]} on success ([] on HTTP 204/no obs), or {ICAO: None} if that chunk failed.
    """
    unique_icaos = list(dict.fromkeys((c or "").strip().upper() for c in icaos if c and c.strip()))
    out: dict[str, list[dict[str, Any]] | None] = {}
    if not unique_icaos:
        return out

    safe_hours = max(1, int(hours))
    retry_backoffs = (0.6, 1.2)

    def _fetch_chunk(chunk: list[str]) -> dict[str, list[dict[str, Any]] | None]:
        params: dict[str, Any] = {
            "ids": ",".join(chunk),
            "hours": safe_hours,
            "format": "json",
        }
        if date_utc:
            params["date"] = str(date_utc).strip()
        url = f"{AWC_METAR_URL}?{urllib.parse.urlencode(params)}"

        data: Any = None
        succeeded = False
        for attempt in range(len(retry_backoffs) + 1):
            try:
                data = http_get_json(url, timeout=12.0)
                succeeded = True
                break
            except Exception:
                if attempt < len(retry_backoffs):
                    time.sleep(retry_backoffs[attempt])

        if not succeeded:
            return {code: None for code in chunk}

        if isinstance(data, list) and len(data) >= 400 and len(chunk) > 1:
            mid = len(chunk) // 2
            split_out: dict[str, list[dict[str, Any]] | None] = {}
            split_out.update(_fetch_chunk(chunk[:mid]))
            split_out.update(_fetch_chunk(chunk[mid:]))
            return split_out

        chunk_out: dict[str, list[dict[str, Any]] | None] = {code: [] for code in chunk}
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, dict):
                    continue
                station = str(row.get("icaoId") or "").strip().upper()
                if station in chunk_out and chunk_out[station] is not None:
                    chunk_out[station].append(row)
                elif len(chunk) == 1 and not station:
                    chunk_out[chunk[0]].append(row)  # type: ignore[union-attr]
        return chunk_out

    for i in range(0, len(unique_icaos), _BATCH_ICAO_CHUNK):
        chunk = unique_icaos[i : i + _BATCH_ICAO_CHUNK]
        out.update(_fetch_chunk(chunk))
    return out


def fetch_metar_json(icao: str, hours: int = 48) -> list[dict[str, Any]] | None:
    """Fetch METAR JSON observations for a single ICAO; returns None on network/HTTP error."""
    station = (icao or "").strip().upper()
    if not station:
        return []
    res = fetch_metar_batch([station], hours=hours)
    return res.get(station)


def _parse_ddhhmmz_epoch(raw_ob: str, now_utc: dt.datetime) -> int | None:
    m = _DDHHMMZ_RE.search(raw_ob or "")
    if not m:
        return None
    day = int(m.group(1))
    hour = int(m.group(2))
    minute = int(m.group(3))
    if not (1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    ref = now_utc.astimezone(dt.timezone.utc)
    candidates: list[dt.datetime] = []
    for delta_m in (-1, 0, 1):
        y = ref.year
        mon = ref.month + delta_m
        if mon < 1:
            y -= 1
            mon = 12
        elif mon > 12:
            y += 1
            mon = 1
        max_day = calendar.monthrange(y, mon)[1]
        if day <= max_day:
            candidates.append(dt.datetime(y, mon, day, hour, minute, tzinfo=dt.timezone.utc))

    if not candidates:
        return None
    best = min(candidates, key=lambda c: abs((c - ref).total_seconds()))
    return int(best.timestamp())


def _parse_iso_epoch(val: Any) -> float | None:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            return float(s)
        except ValueError:
            pass
        try:
            parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.timestamp()
        except ValueError:
            return None
    return None


def _parse_obs_epoch(row: dict[str, Any], now_utc: dt.datetime | None = None) -> int | None:
    """Resolve observation UTC epoch from obsTime, METAR DDHHMMZ relative to now_utc, or reportTime."""
    raw_epoch = row.get("obsTime")
    if raw_epoch is not None and raw_epoch != "":
        try:
            return int(float(raw_epoch))
        except (TypeError, ValueError):
            pass

    ref_now = now_utc if now_utc is not None else dt.datetime.now(dt.timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=dt.timezone.utc)

    raw_ob = str(row.get("rawOb") or "")
    dd_epoch = _parse_ddhhmmz_epoch(raw_ob, ref_now)
    if dd_epoch is not None:
        return dd_epoch

    rt = _parse_iso_epoch(row.get("reportTime"))
    return int(rt) if rt is not None else None


def _resolve_tz(tz_name: str, utc_offset_sec: int) -> dt.tzinfo:
    name = (tz_name or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return dt.timezone(dt.timedelta(seconds=int(utc_offset_sec)))


def summarize_metar(
    icao: str,
    is_official: bool,
    target_date: dt.date,
    unit: str,
    utc_offset_sec: int,
    metar_rows: list[dict[str, Any]],
    now_utc: dt.datetime | None = None,
    tz_name: str = "",
    fetch_window_start_utc: dt.datetime | None = None,
) -> MetarSummary:
    """Build a MetarSummary for target_date in station local time (IANA DST-aware when tz_name provided).

    SPECI reports are excluded from temperature calculations (speci_skipped incremented)
    but included in recent_obs with is_speci=True for UI transparency.
    """
    now = now_utc if now_utc is not None else dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)

    station_tz = _resolve_tz(tz_name, utc_offset_sec)
    local_now = now.astimezone(station_tz)
    local_today = local_now.date()
    eff_offset = local_now.utcoffset()
    effective_offset_sec = int(eff_offset.total_seconds()) if eff_offset is not None else int(utc_offset_sec)
    unit_norm = "F" if str(unit).upper() == "F" else "C"

    # Deduplicate by (obs_epoch, is_speci), preferring COR and latest receiptTime
    deduped: dict[tuple[int, bool], tuple[tuple[int, float, int], dict[str, Any], str, bool]] = {}
    for idx, row in enumerate(metar_rows or []):
        if not isinstance(row, dict):
            continue
        raw_ob = str(row.get("rawOb") or "")
        is_speci = bool(_SPECI_RE.match(raw_ob.strip()))
        obs_epoch = _parse_obs_epoch(row, now_utc=now)
        if obs_epoch is None:
            continue
        is_cor = bool(
            _COR_RE.search(raw_ob)
            or str(row.get("metarType") or "").strip().upper() == "COR"
            or row.get("isCor")
        )
        receipt_epoch = _parse_iso_epoch(row.get("receiptTime")) or 0.0
        rank = (1 if is_cor else 0, receipt_epoch, idx)
        key = (obs_epoch, is_speci)
        if key not in deduped or rank > deduped[key][0]:
            deduped[key] = (rank, row, raw_ob, is_speci)

    all_obs: list[MetarObs] = []
    obs_temps_unit: list[float] = []
    obs_count_today = 0
    speci_skipped = 0
    has_next_day_routine = False

    for (obs_epoch, is_speci), (_, _row, raw_ob, _) in deduped.items():
        if is_speci:
            speci_skipped += 1
            temp_c: float | None = None
            used_t = False
        else:
            temp_c, used_t = parse_metar_temp_c(raw_ob)

        obs_local = dt.datetime.fromtimestamp(obs_epoch, tz=dt.timezone.utc).astimezone(station_tz)
        all_obs.append(
            MetarObs(
                raw_ob=raw_ob,
                obs_time_epoch=obs_epoch,
                local_iso=obs_local.strftime("%Y-%m-%d %H:%M"),
                temp_c=temp_c,
                used_t_group=used_t,
                is_speci=is_speci,
            )
        )

        if not is_speci and temp_c is not None:
            if obs_local.date() == target_date:
                t_val = c_to_f(temp_c) if unit_norm == "F" else temp_c
                obs_temps_unit.append(t_val)
                obs_count_today += 1
            elif obs_local.date() > target_date:
                has_next_day_routine = True

    all_obs.sort(key=lambda o: o.obs_time_epoch, reverse=True)
    recent_obs = all_obs[:30]

    latest_routine = next((o for o in all_obs if not o.is_speci and o.temp_c is not None), None)
    if latest_routine is not None and latest_routine.temp_c is not None:
        latest_raw = latest_routine.raw_ob
        latest_temp_c: float | None = latest_routine.temp_c
        latest_temp_unit: float | None = c_to_f(latest_routine.temp_c) if unit_norm == "F" else latest_routine.temp_c
        latest_used_t_group = latest_routine.used_t_group
    else:
        latest_raw = all_obs[0].raw_ob if all_obs else ""
        latest_temp_c = None
        latest_temp_unit = None
        latest_used_t_group = False

    obs_max_raw = max(obs_temps_unit) if obs_temps_unit else None
    obs_max_rounded = round_half_up(obs_max_raw) if obs_max_raw is not None else None
    obs_min_raw = min(obs_temps_unit) if obs_temps_unit else None
    obs_min_rounded = round_half_up(obs_min_raw) if obs_min_raw is not None else None

    window_ok = True
    if fetch_window_start_utc is not None:
        win_start = (
            fetch_window_start_utc.replace(tzinfo=dt.timezone.utc)
            if fetch_window_start_utc.tzinfo is None
            else fetch_window_start_utc.astimezone(dt.timezone.utc)
        )
        target_start_local = dt.datetime.combine(target_date, dt.time(0, 0), tzinfo=station_tz)
        target_start_utc = target_start_local.astimezone(dt.timezone.utc)
        window_ok = win_start <= target_start_utc

    if target_date < local_today and is_official and obs_count_today > 0 and has_next_day_routine and window_ok:
        day_status = "COMPLETED_METAR"
    elif target_date == local_today:
        day_status = "IN_PROGRESS"
    elif target_date > local_today:
        day_status = "FUTURE"
    else:
        day_status = "PAST_NON_METAR"

    return MetarSummary(
        icao=icao,
        is_official=is_official,
        target_date=target_date.isoformat(),
        local_now_str=local_now.strftime("%Y-%m-%d %H:%M"),
        utc_offset_sec=effective_offset_sec,
        obs_count_today=obs_count_today,
        latest_raw=latest_raw,
        latest_temp_c=latest_temp_c,
        latest_temp_unit=latest_temp_unit,
        latest_used_t_group=latest_used_t_group,
        obs_max_raw=obs_max_raw,
        obs_max_rounded=obs_max_rounded,
        obs_min_raw=obs_min_raw,
        obs_min_rounded=obs_min_rounded,
        has_next_day_routine=has_next_day_routine,
        speci_skipped=speci_skipped,
        day_status=day_status,
        recent_obs=recent_obs,
    )
