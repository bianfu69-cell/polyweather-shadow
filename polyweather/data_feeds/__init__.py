"""Data feed clients for Polymarket Gamma, CLOB REST/WS, AWC METAR, Open-Meteo, NWS, and station metadata."""

from polyweather.data_feeds.clob_rest import (
    clear_network_error,
    configure_proxy,
    fetch_market_resolution,
    fetch_orderbook,
    fetch_orderbooks_parallel,
    get_last_network_error,
    http_get_json,
    http_post_json,
)
from polyweather.data_feeds.gamma_client import (
    CITY_COORDS,
    clear_gamma_error,
    fetch_active_weather_events,
    get_last_gamma_error,
    parse_bucket_bounds,
    parse_target_date_from_event,
)
from polyweather.data_feeds.metar_client import (
    c_to_f,
    extract_metar_icao,
    fetch_metar_batch,
    fetch_metar_json,
    parse_metar_temp_c,
    round_half_up,
    summarize_metar,
)
from polyweather.data_feeds.station_meta import (
    STATION_META_BY_CITY,
    STATION_META_BY_ICAO,
    StationMeta,
    fetch_awc_stationinfo,
    is_us_icao,
    normalize_city_key,
    resolve_http_proxy,
    resolve_station,
    resolve_ws_proxy,
)
from polyweather.data_feeds.weather_models import (
    compute_station_bias,
    fetch_nws_forecast,
    fetch_open_meteo_ensemble,
    fetch_open_meteo_ensemble_batch,
    fetch_open_meteo_hourly,
    fetch_open_meteo_hourly_batch,
)

__all__ = [
    "CITY_COORDS",
    "ClobWebSocketWorker",
    "LocalOrderBookStore",
    "STATION_META_BY_CITY",
    "STATION_META_BY_ICAO",
    "StationMeta",
    "c_to_f",
    "clear_gamma_error",
    "clear_network_error",
    "compute_station_bias",
    "configure_proxy",
    "extract_metar_icao",
    "fetch_active_weather_events",
    "fetch_awc_stationinfo",
    "fetch_market_resolution",
    "fetch_metar_batch",
    "fetch_metar_json",
    "fetch_nws_forecast",
    "fetch_open_meteo_ensemble",
    "fetch_open_meteo_ensemble_batch",
    "fetch_open_meteo_hourly",
    "fetch_open_meteo_hourly_batch",
    "fetch_orderbook",
    "fetch_orderbooks_parallel",
    "get_last_gamma_error",
    "get_last_network_error",
    "http_get_json",
    "http_post_json",
    "is_us_icao",
    "normalize_city_key",
    "parse_bucket_bounds",
    "parse_metar_temp_c",
    "parse_target_date_from_event",
    "resolve_http_proxy",
    "resolve_station",
    "resolve_ws_proxy",
    "round_half_up",
    "summarize_metar",
]


def __getattr__(name: str):
    """Lazily import Qt-dependent WebSocket classes so headless cloud runs need zero PySide6."""
    if name in ("ClobWebSocketWorker", "LocalOrderBookStore"):
        from polyweather.data_feeds import clob_ws

        return getattr(clob_ws, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
