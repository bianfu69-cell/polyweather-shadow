"""Configuration, constants, and RiskConfig defaults for PolyWeather Terminal."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "polyweather.db"
VAULT_PATH = DATA_DIR / "vault.enc"
ICON_PATH = DATA_DIR / "polyweather.ico"
LOG_PATH = DATA_DIR / "terminal.log"
LOCAL_PREFS_PATH = DATA_DIR / "local_prefs.json"

# Polymarket Public Endpoints
GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
DATA_API_V2_BASE = "https://data-api.polymarket.com/v2"
CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

# GitHub Cloud Shadow Sync Defaults
CLOUD_SYNC_DEFAULT_TAG = "cloud-state"
CLOUD_SYNC_INTERVAL_SEC = 120
AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
AWC_STATIONINFO_URL = "https://aviationweather.gov/api/data/stationinfo"
OPEN_METEO_ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
NWS_POINTS_URL = "https://api.weather.gov/points"
NWS_USER_AGENT = "PolyWeatherTerminal/1.0 (+https://polymarket.com; ops@polyweather.app)"

# Official Polymarket Weather Market Constants (verified 2026-12)
WEATHER_TAKER_FEE_RATE = 0.01  # shares * 0.01 * p * (1 - p)
MAKER_FEE_RATE = 0.0
MIN_ORDER_SHARES = 5.0         # Default Polymarket orderMinSize for weather markets
TICK_SIZE = 0.001              # Fallback default tick size; prefer per-market tick_size!

# Refresh intervals (seconds)
GAMMA_REFRESH_SEC = 180
METAR_REFRESH_SEC = 45
ENSEMBLE_REFRESH_SEC = 900     # 15 min (NWP runs update every 6h)
STRATEGY_TICK_SEC = 10
SETTLEMENT_CHECK_SEC = 120
EQUITY_SNAPSHOT_SEC = 60
STALE_BOOK_MAX_AGE_SEC = 90

# Engine identifiers
ENGINE_METAR_ARB = "METAR_ARB"
ENGINE_WEATHER_MAKER = "WEATHER_MAKER"
ENGINE_MERGE_SANDBOX = "MERGE_SANDBOX"

ENGINE_LABELS_CN = {
    ENGINE_METAR_ARB: "引擎一 · METAR 实况套利",
    ENGINE_WEATHER_MAKER: "引擎二 · 气象校准 Maker",
    ENGINE_MERGE_SANDBOX: "引擎三 · 双边 MERGE 沙盒",
}

# Isolated Engine 3 virtual sandbox bankroll
SANDBOX_INITIAL_BANKROLL_USD = 100.0

# Graduation Gate thresholds (locked via /grill-me — strictly live-eligible Engines 1 & 2)
GATE_MIN_SETTLED_TRADES = 30
GATE_MIN_NET_PNL_USD = 0.0
GATE_MIN_ENGINE2_BSS = 0.0
GATE_MIN_ENGINE2_BSS_SAMPLES = 30
GATE_MAX_DRAWDOWN_PCT = 12.0


def _coerce_value(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(default, bool):
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return default
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(val)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return float(val)
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return str(val)
    return val


@dataclass
class RiskConfig:
    """Default: 极简学费档 ($100 / $2-$5 / $12 city / $6 daily CB)."""

    initial_bankroll_usd: float = 100.0
    sandbox_bankroll_usd: float = SANDBOX_INITIAL_BANKROLL_USD
    min_trade_usd: float = 2.0
    max_trade_usd: float = 5.0
    max_city_exposure_usd: float = 12.0
    daily_loss_limit_usd: float = 6.0  # 6% of $100
    max_total_deployed_usd: float = 65.0
    max_open_orders: int = 24
    min_order_shares: float = MIN_ORDER_SHARES

    # Optional explicit network proxy override (e.g. "http://127.0.0.1:7890" or "socks5://127.0.0.1:7891")
    proxy_url: str = ""

    # Strategy parameters
    engine1_enabled: bool = True
    engine2_enabled: bool = True
    engine3_sandbox_enabled: bool = True  # Shadow-only isolated $100 ledger; NEVER live

    # Execution & safety
    auto_shadow_execute: bool = True
    minimize_to_tray: bool = True
    desktop_notifications: bool = True
    kill_switch_tripped: bool = False
    kill_switch_reason: str = ""
    trading_mode: str = "SHADOW"  # "SHADOW" | "LIVE"

    # Strategy edge & spread thresholds
    e1_min_edge: float = 0.015       # 1.5% after taker fee for deterministic METAR arb
    e2_yes_min_edge: float = 0.060   # 6.0% post-shrinkage for passive YES Maker (12c-55c)
    e2_no_min_edge: float = 0.065    # 6.5% post-shrinkage for passive NO Maker (70c-82c)
    e2_min_alpha: float = 0.025      # 2.5% min alpha vs unified market mid (prevents wide-spread illusion)
    e2_max_spread_yes: float = 0.08  # 8c max spread for YES Maker
    e2_max_spread_no: float = 0.06   # 6c max spread for NO Maker
    e2_min_depth_usd: float = 15.0
    e2_order_ttl_sec: int = 1200     # 20 min resting TTL

    # Engine 3 isolated sandbox parameters
    e3_max_pair_sum: float = 0.980   # YES + NO <= 98.0c (spread >= 2c)
    e3_min_spread: float = 0.02      # 2c min spread
    e3_max_spread: float = 0.05      # 5c max spread (reject thin 30c-spread traps!)
    e3_max_adverse_drift: float = 0.025  # spread-relative adverse drift stop-loss
    e3_max_active_pairs: int = 3
    e3_one_leg_timeout_sec: int = 180
    e3_unwind_cross_threshold: float = 1.02  # kept for legacy config compatibility

    def clamp_bounds(self) -> "RiskConfig":
        self.initial_bankroll_usd = max(10.0, float(self.initial_bankroll_usd))
        self.sandbox_bankroll_usd = max(10.0, float(self.sandbox_bankroll_usd))
        self.min_trade_usd = max(0.5, float(self.min_trade_usd))
        self.max_trade_usd = max(self.min_trade_usd, float(self.max_trade_usd))
        self.max_city_exposure_usd = max(self.max_trade_usd, float(self.max_city_exposure_usd))
        self.max_total_deployed_usd = max(self.max_city_exposure_usd, float(self.max_total_deployed_usd))
        self.daily_loss_limit_usd = max(1.0, float(self.daily_loss_limit_usd))
        self.max_open_orders = max(1, int(self.max_open_orders))
        self.min_order_shares = max(1.0, float(self.min_order_shares))
        self.e1_min_edge = max(0.001, min(0.5, float(self.e1_min_edge)))
        self.e2_yes_min_edge = max(0.005, min(0.5, float(self.e2_yes_min_edge)))
        self.e2_no_min_edge = max(0.005, min(0.5, float(self.e2_no_min_edge)))
        self.e2_min_alpha = max(0.0, min(0.3, float(self.e2_min_alpha)))
        self.e2_max_spread_yes = max(0.01, min(0.30, float(self.e2_max_spread_yes)))
        self.e2_max_spread_no = max(0.01, min(0.30, float(self.e2_max_spread_no)))
        self.e2_min_depth_usd = max(1.0, float(self.e2_min_depth_usd))
        self.e2_order_ttl_sec = max(60, int(self.e2_order_ttl_sec))
        self.e3_min_spread = max(0.01, min(0.20, float(self.e3_min_spread)))
        self.e3_max_spread = max(self.e3_min_spread, min(0.25, float(self.e3_max_spread)))
        self.e3_max_pair_sum = max(0.75, min(0.99, float(self.e3_max_pair_sum)))
        self.e3_max_adverse_drift = max(0.005, min(0.20, float(self.e3_max_adverse_drift)))
        self.e3_max_active_pairs = max(1, int(self.e3_max_active_pairs))
        self.e3_one_leg_timeout_sec = max(30, int(self.e3_one_leg_timeout_sec))
        self.trading_mode = "LIVE" if str(self.trading_mode).upper() == "LIVE" else "SHADOW"
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RiskConfig":
        defaults = cls()
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in data:
                kwargs[f.name] = _coerce_value(data[f.name], getattr(defaults, f.name))
        return cls(**kwargs).clamp_bounds()
