"""Dataclasses shared across feeds, calibration, strategies, broker, and Qt UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class L2Level:
    price: float
    size: float  # shares

    @property
    def usd(self) -> float:
        return self.price * self.size


@dataclass
class OrderBookSnapshot:
    token_id: str
    bids: list[L2Level] = field(default_factory=list)  # sorted descending by price
    asks: list[L2Level] = field(default_factory=list)  # sorted ascending by price
    timestamp_ms: int = 0
    source: str = "REST"  # "WS" | "REST"
    tick_size: float = 0.001

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_bid_size(self) -> float:
        return self.bids[0].size if self.bids else 0.0

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def best_ask_size(self) -> float:
        return self.asks[0].size if self.asks else 0.0

    @property
    def mid(self) -> float | None:
        if self.best_bid is not None and self.best_ask is not None:
            return 0.5 * (self.best_bid + self.best_ask)
        return self.best_bid if self.best_bid is not None else self.best_ask

    @property
    def spread(self) -> float | None:
        if self.best_bid is not None and self.best_ask is not None:
            return max(0.0, self.best_ask - self.best_bid)
        return None

    def top_bid_usd(self, levels: int = 5) -> float:
        return sum(lv.usd for lv in self.bids[:levels])

    def top_ask_usd(self, levels: int = 5) -> float:
        return sum(lv.usd for lv in self.asks[:levels])

    def resting_bid_size_at(self, price: float, tol: float = 1e-6) -> float:
        return sum(lv.size for lv in self.bids if abs(lv.price - price) <= tol)


@dataclass
class TradePrint:
    token_id: str
    price: float
    size: float
    side: str  # "BUY" | "SELL" (aggressor side)
    timestamp_ms: int = 0
    market: str = ""


@dataclass
class MetarObs:
    raw_ob: str
    obs_time_epoch: int
    local_iso: str
    temp_c: float | None
    used_t_group: bool
    is_speci: bool = False


@dataclass
class MetarSummary:
    icao: str
    is_official: bool
    target_date: str
    local_now_str: str
    utc_offset_sec: int
    obs_count_today: int
    latest_raw: str = ""
    latest_temp_c: float | None = None
    latest_temp_unit: float | None = None
    latest_used_t_group: bool = False
    obs_max_raw: float | None = None
    obs_max_rounded: int | None = None
    obs_min_raw: float | None = None
    obs_min_rounded: int | None = None
    has_next_day_routine: bool = False
    speci_skipped: int = 0
    day_status: str = "FUTURE"  # "FUTURE" | "IN_PROGRESS" | "COMPLETED_METAR" | "PAST_NON_METAR"
    recent_obs: list[MetarObs] = field(default_factory=list)


@dataclass
class BucketData:
    market_id: str
    condition_id: str
    question: str
    label: str
    low: float
    high: float
    unit: str
    yes_token_id: str
    no_token_id: str
    order_min_size: float
    fees_enabled: bool
    neg_risk: bool
    tick_size: float = 0.001
    yes_book: OrderBookSnapshot | None = None
    no_book: OrderBookSnapshot | None = None
    gamma_yes_price: float = 0.5
    gamma_no_price: float = 0.5
    p_ens: float = 0.0        # raw equal-model-weighted ensemble prob (YES)
    p_market: float = 0.0     # normalized unified market consensus prob (YES)
    p_cal: float = 0.0        # post-Bayesian-shrinkage prob (YES)
    status_tag: str = ""      # "" | "DEAD" | "LOCKED_WIN" | "LOCKED_LOSE"


@dataclass
class WeatherEventData:
    event_id: str
    slug: str
    title: str
    city: str
    temp_mode: str            # "HIGH" | "LOW"
    target_date: str
    unit: str                 # "C" | "F"
    icao: str | None
    is_metar_official: bool
    lat: float
    lon: float
    utc_offset_sec: int
    volume_24h: float
    end_date: str
    url: str
    tz_name: str = ""
    tz_resolved: bool = False
    is_us_station: bool = False
    calibrated: bool = False
    healthy_models: int = 0
    buckets: list[BucketData] = field(default_factory=list)
    metar: MetarSummary | None = None
    ensemble_count: int = 0
    ensemble_mean: float | None = None
    ensemble_std: float | None = None
    raw_bias: float = 0.0
    applied_bias: float = 0.0
    nws_temp: float | None = None
    nws_desc: str = ""
    nws_agrees: bool | None = None
    shrinkage_w: float = 0.45
    updated_at: str = ""


@dataclass
class SignalCard:
    signal_id: str
    engine: str               # METAR_ARB | WEATHER_MAKER | MERGE_SANDBOX
    event_slug: str
    event_title: str
    event_url: str
    city: str
    condition_id: str
    market_id: str
    bucket_label: str
    token_id: str
    pair_token_id: str        # used by MERGE_SANDBOX (NO token id)
    side: str                 # "YES" | "NO" | "YES+NO"
    order_type: str           # "MAKER" | "TAKER" | "MAKER_PAIR"
    limit_price: float        # YES/NO price, or pair_yes_price for MAKER_PAIR
    pair_no_price: float = 0.0
    target_shares: float = 5.0
    est_cost_usd: float = 0.0
    est_fee_usd: float = 0.0
    depth_usd: float = 0.0
    p_ens: float = 0.0
    p_market: float = 0.0
    p_cal: float = 0.0        # calibrated win probability of chosen side
    edge_pct: float = 0.0
    grade: str = "A"          # "DET" | "A+" | "A" | "SANDBOX"
    reason_cn: str = ""
    rejected_reason: str = ""
    created_at: str = ""
    tick_size: float = 0.001
    neg_risk: bool = True
    order_min_size: float = 5.0
    complement_token_id: str = ""
    entry_spread: float = 0.0
    vwap_price: float = 0.0
    p_side_mid: float = 0.0
    expires_cap_iso: str = ""


@dataclass
class GateStatus:
    settled_count: int
    settled_target: int
    settled_ok: bool

    net_pnl_usd: float
    net_pnl_ok: bool

    engine2_bss_pct: float | None
    engine2_bss_samples: int
    bss_ok: bool

    max_drawdown_pct: float
    max_drawdown_limit_pct: float
    drawdown_ok: bool

    engine2_bss_target: int = 30
    unrealized_pnl_usd: float = 0.0
    total_pnl_usd: float = 0.0
    sandbox_pnl_usd: float = 0.0

    @property
    def all_passed(self) -> bool:
        return self.settled_ok and self.net_pnl_ok and self.bss_ok and self.drawdown_ok

    @property
    def passed_count(self) -> int:
        return sum([self.settled_ok, self.net_pnl_ok, self.bss_ok, self.drawdown_ok])


def to_plain_dict(obj: Any) -> dict[str, Any]:
    return getattr(obj, "__dict__", {}).copy()
