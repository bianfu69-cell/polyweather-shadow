"""Authoritative weather station metadata, IANA timezone resolution, and proxy normalization."""

from __future__ import annotations

import re
import threading
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from polyweather.config import AWC_STATIONINFO_URL

US_ICAO_PREFIXES: tuple[str, ...] = ("K", "PA", "PH", "TJ", "PG")

_CITY_ALIASES: dict[str, str] = {
    "nyc": "new york",
    "new york city": "new york",
    "washington dc": "washington",
    "washington d.c": "washington",
    "washington d c": "washington",
    "cdmx": "mexico city",
    "ciudad de mexico": "mexico city",
    "munchen": "munich",
    "zurich": "zurich",
    "sao paulo": "sao paulo",
    "bogota": "bogota",
}


@dataclass(frozen=True)
class StationMeta:
    lat: float
    lon: float
    iana_tz: str
    icao: str
    is_us: bool


# Authoritative station definitions: city_key -> (lat, lon, iana_tz, icao, is_us)
_RAW_STATIONS: dict[str, tuple[float, float, str, str, bool]] = {
    # United States (including AK, HI, PR, GU)
    "new york": (40.7772, -73.8726, "America/New_York", "KLGA", True),
    "miami": (25.7959, -80.2870, "America/New_York", "KMIA", True),
    "chicago": (41.9742, -87.9073, "America/Chicago", "KORD", True),
    "houston": (29.6458, -95.2821, "America/Chicago", "KHOU", True),
    "dallas": (32.8384, -96.8358, "America/Chicago", "KDAL", True),
    "atlanta": (33.6407, -84.4277, "America/New_York", "KATL", True),
    "seattle": (47.4502, -122.3088, "America/Los_Angeles", "KSEA", True),
    "los angeles": (33.9416, -118.4085, "America/Los_Angeles", "KLAX", True),
    "san francisco": (37.6213, -122.3790, "America/Los_Angeles", "KSFO", True),
    "austin": (30.1975, -97.6664, "America/Chicago", "KAUS", True),
    "denver": (39.8561, -104.6737, "America/Denver", "KDEN", True),
    "boston": (42.3656, -71.0096, "America/New_York", "KBOS", True),
    "phoenix": (33.4373, -112.0078, "America/Phoenix", "KPHX", True),
    "las vegas": (36.0840, -115.1537, "America/Los_Angeles", "KLAS", True),
    "philadelphia": (39.8744, -75.2424, "America/New_York", "KPHL", True),
    "washington": (38.8512, -77.0402, "America/New_York", "KDCA", True),
    "portland": (45.5898, -122.5951, "America/Los_Angeles", "KPDX", True),
    "minneapolis": (44.8848, -93.2223, "America/Chicago", "KMSP", True),
    "detroit": (42.2162, -83.3554, "America/Detroit", "KDTW", True),
    "anchorage": (61.1744, -149.9964, "America/Anchorage", "PANC", True),
    "honolulu": (21.3187, -157.9225, "Pacific/Honolulu", "PHNL", True),
    "san juan": (18.4394, -66.0018, "America/Puerto_Rico", "TJSJ", True),
    "guam": (13.4834, 144.7960, "Pacific/Guam", "PGUM", True),
    # Americas (non-US)
    "toronto": (43.6777, -79.6248, "America/Toronto", "CYYZ", False),
    "vancouver": (49.1967, -123.1815, "America/Vancouver", "CYVR", False),
    "montreal": (45.4706, -73.7408, "America/Toronto", "CYUL", False),
    "mexico city": (19.4361, -99.0719, "America/Mexico_City", "MMMX", False),
    "panama city": (8.9733, -79.5556, "America/Panama", "MPMG", False),
    "sao paulo": (-23.4356, -46.4731, "America/Sao_Paulo", "SBGR", False),
    "buenos aires": (-34.8222, -58.5358, "America/Argentina/Buenos_Aires", "SAEZ", False),
    "santiago": (-33.3930, -70.7858, "America/Santiago", "SCEL", False),
    "bogota": (4.7016, -74.1469, "America/Bogota", "SKBO", False),
    "lima": (-12.0219, -77.1143, "America/Lima", "SPJC", False),
    # Europe
    "london": (51.5053, 0.0553, "Europe/London", "EGLC", False),
    "paris": (48.9670, 2.4280, "Europe/Paris", "LFPB", False),
    "milan": (45.6301, 8.7255, "Europe/Rome", "LIMC", False),
    "rome": (41.8003, 12.2389, "Europe/Rome", "LIRF", False),
    "munich": (48.3538, 11.7750, "Europe/Berlin", "EDDM", False),
    "berlin": (52.3667, 13.5033, "Europe/Berlin", "EDDB", False),
    "frankfurt": (50.0379, 8.5622, "Europe/Berlin", "EDDF", False),
    "madrid": (40.4983, -3.5676, "Europe/Madrid", "LEMD", False),
    "barcelona": (41.2974, 2.0833, "Europe/Madrid", "LEBL", False),
    "lisbon": (38.7742, -9.1342, "Europe/Lisbon", "LPPT", False),
    "amsterdam": (52.3105, 4.7683, "Europe/Amsterdam", "EHAM", False),
    "brussels": (50.9014, 4.4844, "Europe/Brussels", "EBBR", False),
    "zurich": (47.4647, 8.5492, "Europe/Zurich", "LSZH", False),
    "vienna": (48.1103, 16.5697, "Europe/Vienna", "LOWW", False),
    "warsaw": (52.1657, 20.9671, "Europe/Warsaw", "EPWA", False),
    "prague": (50.1008, 14.2600, "Europe/Prague", "LKPR", False),
    "budapest": (47.4369, 19.2556, "Europe/Budapest", "LHBP", False),
    "dublin": (53.4264, -6.2499, "Europe/Dublin", "EIDW", False),
    "stockholm": (59.6519, 17.9186, "Europe/Stockholm", "ESSA", False),
    "oslo": (60.1939, 11.1004, "Europe/Oslo", "ENGM", False),
    "copenhagen": (55.6180, 12.6508, "Europe/Copenhagen", "EKCH", False),
    "helsinki": (60.3172, 24.9633, "Europe/Helsinki", "EFHK", False),
    "athens": (37.9364, 23.9445, "Europe/Athens", "LGAV", False),
    "ankara": (40.1281, 32.9951, "Europe/Istanbul", "LTAC", False),
    "istanbul": (41.2753, 28.7519, "Europe/Istanbul", "LTFM", False),
    "moscow": (55.5915, 37.2615, "Europe/Moscow", "UUWW", False),
    # Middle East & Africa
    "tel aviv": (32.0055, 34.8854, "Asia/Jerusalem", "LLBG", False),
    "dubai": (25.2532, 55.3657, "Asia/Dubai", "OMDB", False),
    "abu dhabi": (24.4330, 54.6511, "Asia/Dubai", "OMAA", False),
    "doha": (25.2731, 51.6081, "Asia/Qatar", "OTHH", False),
    "riyadh": (24.9576, 46.6988, "Asia/Riyadh", "OERK", False),
    "jeddah": (21.6796, 39.1565, "Asia/Riyadh", "OEJN", False),
    "cairo": (30.1219, 31.4056, "Africa/Cairo", "HECA", False),
    "cape town": (-33.9715, 18.6021, "Africa/Johannesburg", "FACT", False),
    "johannesburg": (-26.1367, 28.2411, "Africa/Johannesburg", "FAOR", False),
    "lagos": (6.5774, 3.3212, "Africa/Lagos", "DNMM", False),
    "nairobi": (-1.3192, 36.9278, "Africa/Nairobi", "HKJK", False),
    # Asia-Pacific
    "karachi": (24.9065, 67.1608, "Asia/Karachi", "OPKC", False),
    "mumbai": (19.0896, 72.8656, "Asia/Kolkata", "VABB", False),
    "delhi": (28.5562, 77.1000, "Asia/Kolkata", "VIDP", False),
    "lucknow": (26.7606, 80.8893, "Asia/Kolkata", "VILK", False),
    "bangkok": (13.6900, 100.7501, "Asia/Bangkok", "VTBS", False),
    "kuala lumpur": (2.7456, 101.7099, "Asia/Kuala_Lumpur", "WMKK", False),
    "singapore": (1.3644, 103.9915, "Asia/Singapore", "WSSS", False),
    "jakarta": (-6.1256, 106.6559, "Asia/Jakarta", "WIII", False),
    "manila": (14.5086, 121.0198, "Asia/Manila", "RPLL", False),
    "hong kong": (22.3019, 114.1742, "Asia/Hong_Kong", "", False),
    "taipei": (25.0690, 121.5520, "Asia/Taipei", "RCSS", False),
    "guangzhou": (23.3924, 113.2988, "Asia/Shanghai", "ZGGG", False),
    "shenzhen": (22.6393, 113.8107, "Asia/Shanghai", "ZGSZ", False),
    "beijing": (40.0799, 116.6031, "Asia/Shanghai", "ZBAA", False),
    "shanghai": (31.1443, 121.8083, "Asia/Shanghai", "ZSPD", False),
    "qingdao": (36.3661, 120.0970, "Asia/Shanghai", "ZSQD", False),
    "wuhan": (30.7838, 114.2081, "Asia/Shanghai", "ZHHH", False),
    "chengdu": (30.5785, 103.9471, "Asia/Shanghai", "ZUUU", False),
    "chongqing": (29.7192, 106.6417, "Asia/Shanghai", "ZUCK", False),
    "seoul": (37.4602, 126.4407, "Asia/Seoul", "RKSI", False),
    "busan": (35.1795, 128.9382, "Asia/Seoul", "RKPK", False),
    "tokyo": (35.5494, 139.7798, "Asia/Tokyo", "RJTT", False),
    "osaka": (34.4320, 135.2304, "Asia/Tokyo", "RJBB", False),
    "sydney": (-33.9399, 151.1753, "Australia/Sydney", "YSSY", False),
    "melbourne": (-37.6690, 144.8410, "Australia/Melbourne", "YMML", False),
    "wellington": (-41.3272, 174.8053, "Pacific/Auckland", "NZWN", False),
    "auckland": (-37.0082, 174.7850, "Pacific/Auckland", "NZAA", False),
}

STATION_META_BY_CITY: dict[str, StationMeta] = {
    city: StationMeta(lat=lat, lon=lon, iana_tz=tz, icao=icao, is_us=is_us)
    for city, (lat, lon, tz, icao, is_us) in _RAW_STATIONS.items()
}
# Include common city aliases in CITY lookup for convenience
for _alias, _target in _CITY_ALIASES.items():
    if _target in STATION_META_BY_CITY and _alias not in STATION_META_BY_CITY:
        STATION_META_BY_CITY[_alias] = STATION_META_BY_CITY[_target]

STATION_META_BY_ICAO: dict[str, StationMeta] = {
    meta.icao: meta for meta in STATION_META_BY_CITY.values() if meta.icao
}

_SORTED_CITY_KEYS: list[str] = sorted(STATION_META_BY_CITY.keys(), key=len, reverse=True)

_AWC_STATION_LOCK = threading.Lock()
_AWC_STATION_CACHE: dict[str, tuple[float, float] | None] = {}


def is_us_icao(icao: str | None) -> bool:
    """Return True if ICAO belongs to US NWS-covered territories (K, PA, PH, TJ, PG)."""
    code = (icao or "").strip().upper()
    return bool(code) and code.startswith(US_ICAO_PREFIXES)


def normalize_city_key(city: str) -> str:
    """ASCII-fold, lowercase, strip punctuation noise, and collapse canonical city aliases."""
    nfkd = unicodedata.normalize("NFKD", city or "")
    ascii_txt = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    cleaned = re.sub(r"[.,]+", " ", ascii_txt)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return _CITY_ALIASES.get(cleaned, cleaned)


def resolve_station(city: str, icao: str | None = None) -> tuple[float, float, str, bool] | None:
    """Resolve station metadata to (lat, lon, tz_name, is_us) from ICAO or city name."""
    code = (icao or "").strip().upper()
    if code and code in STATION_META_BY_ICAO:
        meta = STATION_META_BY_ICAO[code]
        return (meta.lat, meta.lon, meta.iana_tz, meta.is_us or is_us_icao(code))

    norm_city = normalize_city_key(city)
    if norm_city:
        if norm_city in STATION_META_BY_CITY:
            meta = STATION_META_BY_CITY[norm_city]
            return (meta.lat, meta.lon, meta.iana_tz, meta.is_us or is_us_icao(code))
        for key in _SORTED_CITY_KEYS:
            if re.search(rf"\b{re.escape(key)}\b", norm_city):
                meta = STATION_META_BY_CITY[key]
                return (meta.lat, meta.lon, meta.iana_tz, meta.is_us or is_us_icao(code))

    return None


def fetch_awc_stationinfo(icao: str) -> tuple[float, float] | None:
    """Fetch (lat, lon) for an unknown ICAO from AWC stationinfo, cached in memory."""
    code = (icao or "").strip().upper()
    if not code:
        return None
    with _AWC_STATION_LOCK:
        if code in _AWC_STATION_CACHE:
            return _AWC_STATION_CACHE[code]

    url = f"{AWC_STATIONINFO_URL}?ids={urllib.parse.quote(code)}&format=json"
    coords: tuple[float, float] | None = None
    try:
        from polyweather.data_feeds.clob_rest import http_get_json

        data = http_get_json(url, timeout=8.0)
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, dict):
                    continue
                lat_raw = row.get("lat") if row.get("lat") is not None else row.get("latitude")
                lon_raw = row.get("lon") if row.get("lon") is not None else row.get("longitude")
                if lat_raw is not None and lon_raw is not None:
                    coords = (float(lat_raw), float(lon_raw))
                    break
    except Exception:
        return None

    with _AWC_STATION_LOCK:
        _AWC_STATION_CACHE[code] = coords
    return coords


def _normalize_proxy_url(raw: str) -> str | None:
    val = (raw or "").strip()
    if not val:
        return None
    if "://" not in val:
        val = f"http://{val}"
    low = val.lower()
    if low.startswith("socks://"):
        return "socks5h://" + val[len("socks://") :]
    if low.startswith("socks5://"):
        return "socks5h://" + val[len("socks5://") :]
    if low.startswith("socks4://") or low.startswith("socks4a://"):
        prefix_len = val.index("://") + 3
        return "socks5h://" + val[prefix_len:]
    return val


def _pick_system_proxy() -> str | None:
    proxies: dict[str, Any] = urllib.request.getproxies() or {}
    # Prefer explicit http/https entries over raw socks:// (fixes Clash split-port Windows registry crash)
    for key in ("https", "http", "all"):
        raw = proxies.get(key)
        if isinstance(raw, str) and raw.strip():
            low = raw.strip().lower()
            if low.startswith(("http://", "https://")) or "://" not in low:
                return _normalize_proxy_url(raw)
    for key in ("https", "http", "all", "socks5h", "socks5", "socks"):
        raw = proxies.get(key)
        if isinstance(raw, str) and raw.strip():
            return _normalize_proxy_url(raw)
    return None


def resolve_http_proxy(explicit_proxy: str = "") -> str | None:
    """Resolve HTTP client proxy URL, preferring http/https and normalizing socks schemes to socks5h."""
    if explicit_proxy and explicit_proxy.strip():
        return _normalize_proxy_url(explicit_proxy)
    return _pick_system_proxy()


def resolve_ws_proxy(explicit_proxy: str = "") -> str | None:
    """Resolve WebSocket client proxy URL, preferring http/https and normalizing socks schemes to socks5h."""
    if explicit_proxy and explicit_proxy.strip():
        return _normalize_proxy_url(explicit_proxy)
    return _pick_system_proxy()
