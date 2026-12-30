"""Core quant engine exports for PolyWeather Terminal."""

from polyweather.core.calibration import (
    calibrate_event_buckets,
    compute_brier_skill_score,
    extract_ensemble_members,
)
from polyweather.core.shadow_broker import ShadowBroker
from polyweather.core.strategies import (
    calc_weather_taker_fee,
    compute_valid_order_size,
    generate_signals,
)

__all__ = [
    "extract_ensemble_members",
    "calibrate_event_buckets",
    "compute_brier_skill_score",
    "calc_weather_taker_fee",
    "compute_valid_order_size",
    "generate_signals",
    "ShadowBroker",
    "LiveClobAdapter",
]


def __getattr__(name: str):
    """Lazily import LiveClobAdapter so headless shadow runs never load vault/clob deps."""
    if name == "LiveClobAdapter":
        from polyweather.core.live_adapter import LiveClobAdapter

        return LiveClobAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
