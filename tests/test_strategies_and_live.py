"""Red-team tests for strategy signal generation (Engines 1/2/3) and LiveClobAdapter."""

from __future__ import annotations

import math
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from polyweather.config import (
    ENGINE_MERGE_SANDBOX,
    ENGINE_METAR_ARB,
    ENGINE_WEATHER_MAKER,
    RiskConfig,
)
from polyweather.core.live_adapter import LiveClobAdapter
from polyweather.core.models import (
    BucketData,
    L2Level,
    MetarSummary,
    OrderBookSnapshot,
    SignalCard,
    WeatherEventData,
)
from polyweather.core.strategies import generate_signals
from polyweather.storage.vault import LocalVault

SAMPLE_PK = "0x" + "a1b2c3d4" * 8
SAMPLE_FUNDER = "0x1234567890abcdef1234567890abcdef12345678"


def _make_book(
    token_id: str,
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    tick_size: float = 0.001,
) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        token_id=token_id,
        bids=[L2Level(price=p, size=s) for p, s in sorted(bids, key=lambda x: -x[0])],
        asks=[L2Level(price=p, size=s) for p, s in sorted(asks, key=lambda x: x[0])],
        timestamp_ms=1700000000000,
        source="WS",
        tick_size=tick_size,
    )


def _make_event_for_strategies(
    *,
    day_status: str = "FUTURE",
    local_now_str: str = "2026-12-29 10:00",
    icao: str = "EGLL",
    is_us_station: bool = False,
    nws_temp: float | None = None,
    nws_agrees: bool | None = None,
    tick_size: float = 0.001,
    status_tag: str = "",
    p_cal: float = 0.55,
    p_market: float = 0.35,
) -> WeatherEventData:
    b = BucketData(
        market_id="mkt-1",
        condition_id="cond-1",
        question="16°C?",
        label="16°C",
        low=16.0,
        high=16.0,
        unit="C",
        yes_token_id="y-1",
        no_token_id="n-1",
        order_min_size=5.0,
        fees_enabled=True,
        neg_risk=True,
        tick_size=tick_size,
        p_ens=p_cal,
        p_market=p_market,
        p_cal=p_cal,
        status_tag=status_tag,
    )
    metar = MetarSummary(
        icao=icao,
        is_official=True,
        target_date="2026-12-29",
        local_now_str=local_now_str,
        utc_offset_sec=0,
        obs_count_today=10,
        obs_max_raw=17.0,
        obs_max_rounded=17,
        day_status=day_status,
    )
    return WeatherEventData(
        event_id="evt-1",
        slug="london-high-dec-29",
        title="Highest temperature in London on Dec 29",
        city="London",
        temp_mode="HIGH",
        target_date="2026-12-29",
        unit="C",
        icao=icao,
        is_metar_official=True,
        lat=51.47,
        lon=-0.45,
        utc_offset_sec=0,
        volume_24h=10000.0,
        end_date="2026-12-30T00:00:00Z",
        url="https://polymarket.com/event/london-high-dec-29",
        tz_name="Europe/London",
        tz_resolved=True,
        is_us_station=is_us_station,
        calibrated=True,
        healthy_models=3,
        ensemble_count=120,
        nws_temp=nws_temp,
        nws_agrees=nws_agrees,
        buckets=[b],
        metar=metar,
    )


# ----------------------------------------------------------------------
# Strategies tests
# ----------------------------------------------------------------------
def test_per_market_tick_size_001_produces_legal_2_decimal_prices() -> None:
    cfg = RiskConfig(engine1_enabled=False, engine2_enabled=True, engine3_sandbox_enabled=False)
    ev = _make_event_for_strategies(tick_size=0.01, p_cal=0.14, p_market=0.22)
    # NO side: p_no_cal = 0.86, bids=[(0.74, 50)], asks=[(0.78, 50)] -> spread 0.04 >= 3*tick -> 0.75 (never 0.741!)
    books = {
        "y-1": _make_book("y-1", bids=[(0.22, 10.0)], asks=[(0.26, 10.0)], tick_size=0.01),
        "n-1": _make_book("n-1", bids=[(0.74, 50.0)], asks=[(0.78, 50.0)], tick_size=0.01),
    }

    sigs = generate_signals([ev], books, cfg)
    assert len(sigs) == 1
    sig = sigs[0]
    assert sig.side == "NO"
    assert sig.tick_size == 0.01
    assert sig.limit_price == pytest.approx(0.75, abs=1e-6)
    assert round(sig.limit_price * 100.0, 6) == int(round(sig.limit_price * 100.0))

    # NO bids above new 82c risk-reward ceiling (e.g. 87c) are rejected cleanly
    ev_hi = _make_event_for_strategies(tick_size=0.01, p_cal=0.04, p_market=0.12)
    books_hi = {
        "y-1": _make_book("y-1", bids=[(0.10, 10.0)], asks=[(0.15, 10.0)], tick_size=0.01),
        "n-1": _make_book("n-1", bids=[(0.87, 50.0)], asks=[(0.90, 50.0)], tick_size=0.01),
    }
    assert generate_signals([ev_hi], books_hi, cfg) == []


def test_engine3_combined_cost_capped_at_5_dollars() -> None:
    cfg = RiskConfig(
        engine1_enabled=False,
        engine2_enabled=False,
        engine3_sandbox_enabled=True,
        min_trade_usd=2.0,
        max_trade_usd=5.0,
        min_order_shares=5.0,
    )
    ev = _make_event_for_strategies(day_status="FUTURE")
    # y_bid=0.48, n_bid=0.49 -> pair_sum=0.97, spread=0.03 in [0.02, 0.05]
    # L1 depth >= $25 per leg (e.g. 100 shares * 0.48 = $48)
    books = {
        "y-1": _make_book("y-1", bids=[(0.48, 100.0)], asks=[(0.51, 100.0)]),
        "n-1": _make_book("n-1", bids=[(0.49, 100.0)], asks=[(0.52, 100.0)]),
    }

    sigs = generate_signals([ev], books, cfg)
    e3 = [s for s in sigs if s.engine == ENGINE_MERGE_SANDBOX]
    assert len(e3) == 1
    assert e3[0].rejected_reason == ""
    assert e3[0].est_cost_usd <= 5.00 + 1e-6


def test_engine2_spread_alpha_single_side_time_and_us_station_guards() -> None:
    cfg = RiskConfig(
        engine1_enabled=False,
        engine2_enabled=True,
        engine3_sandbox_enabled=False,
        e2_max_spread_yes=0.08,
        e2_min_alpha=0.025,
    )

    # 1) Wide spread (> 0.08) rejected
    ev_wide = _make_event_for_strategies(p_cal=0.55, p_market=0.35)
    wide_books = {
        "y-1": _make_book("y-1", bids=[(0.30, 100.0)], asks=[(0.42, 100.0)]),  # spread=0.12 > 0.08
        "n-1": _make_book("n-1", bids=[(0.58, 100.0)], asks=[(0.70, 100.0)]),
    }
    assert generate_signals([ev_wide], wide_books, cfg) == []

    # 2) Low alpha vs market mid (< e2_min_alpha=0.025) rejected even if edge vs bid >= 0.06
    ev_low_alpha = _make_event_for_strategies(p_cal=0.45, p_market=0.44)
    alpha_books = {
        # bid=0.38, ask=0.46 (spread=0.08 ok), mid=0.42 -> alpha = 0.45-0.42 = 0.03 ok;
        # make mid=0.43 -> bid=0.39, ask=0.47 -> edge=0.06, alpha=0.45-0.43=0.02 < 0.025 -> REJECTED!
        "y-1": _make_book("y-1", bids=[(0.39, 100.0)], asks=[(0.47, 100.0)]),
    }
    assert generate_signals([ev_low_alpha], alpha_books, cfg) == []

    # 3) Never emits simultaneous YES and NO on same condition_id
    ev_both = _make_event_for_strategies(p_cal=0.55, p_market=0.35)
    both_books = {
        "y-1": _make_book("y-1", bids=[(0.30, 100.0)], asks=[(0.34, 100.0)]),  # y_bid=0.301, edge=+0.249
        "n-1": _make_book("n-1", bids=[(0.70, 100.0)], asks=[(0.74, 100.0)]),  # p_no_cal=0.45 -> no edge, force both:
    }
    # Even if p_cal makes neither impossible, make artificial mispriced cross books where both look profitable
    ev_both.buckets[0].p_cal = 0.30  # p_no_cal = 0.70
    cross_books = {
        "y-1": _make_book("y-1", bids=[(0.18, 100.0)], asks=[(0.22, 100.0)]),  # edge_y = 0.30-0.181 = 0.119
        "n-1": _make_book("n-1", bids=[(0.70, 100.0)], asks=[(0.74, 100.0)]),  # no edge; try bid=0.60 no
    }
    # Note NO range is 0.70..0.92; if y_bid=0.20 (edge=0.10) and n_bid=0.70 (p_no_cal=0.80 -> p_cal=0.20):
    ev_both.buckets[0].p_cal = 0.28
    cross_books2 = {
        "y-1": _make_book("y-1", bids=[(0.15, 100.0)], asks=[(0.18, 100.0)]),  # y_bid=0.151 -> edge=0.129
        "n-1": _make_book("n-1", bids=[(0.66, 100.0)], asks=[(0.71, 100.0)]),  # below 0.70
    }
    # Use y_bid=0.15..0.55 and n_bid=0.70..0.92 -> sum > 1.0 can happen in two independent books:
    ev_both.buckets[0].p_cal = 0.24  # YES edge at 0.15 = 0.09, NO edge at 0.70 = 0.76-0.701 = 0.059
    cross_books3 = {
        "y-1": _make_book("y-1", bids=[(0.15, 100.0)], asks=[(0.18, 100.0)]),
        "n-1": _make_book("n-1", bids=[(0.70, 100.0)], asks=[(0.73, 100.0)]),
    }
    sigs_both = generate_signals([ev_both], cross_books3, cfg)
    assert len([s for s in sigs_both if s.condition_id == "cond-1"]) <= 1

    # 4) Blocks IN_PROGRESS HIGH at/after 09:00 local (toxic flow) and IN_PROGRESS LOW at any hour
    ev_midday = _make_event_for_strategies(day_status="IN_PROGRESS", local_now_str="2026-12-29 09:00", p_cal=0.55)
    good_books = {"y-1": _make_book("y-1", bids=[(0.30, 100.0)], asks=[(0.34, 100.0)])}
    assert generate_signals([ev_midday], good_books, cfg) == []

    ev_morning_ok = _make_event_for_strategies(day_status="IN_PROGRESS", local_now_str="2026-12-29 08:30", p_cal=0.55)
    assert len(generate_signals([ev_morning_ok], good_books, cfg)) == 1

    ev_low_inprog = _make_event_for_strategies(day_status="IN_PROGRESS", local_now_str="2026-12-29 02:00", p_cal=0.55)
    ev_low_inprog.temp_mode = "LOW"
    assert generate_signals([ev_low_inprog], good_books, cfg) == []

    # 5) Checks is_us_station even if ICAO doesn't start with K (e.g., PANC / TJSJ or explicit flag)
    ev_us = _make_event_for_strategies(
        icao="PANC",
        is_us_station=True,
        nws_temp=None,  # missing NWS veto!
        nws_agrees=None,
        p_cal=0.55,
    )
    assert generate_signals([ev_us], good_books, cfg) == []


def test_engine1_walks_l2_asks_vwap_rejects_thin_top_of_book_trap() -> None:
    cfg = RiskConfig(engine1_enabled=True, engine2_enabled=False, engine3_sandbox_enabled=False, e1_min_edge=0.015)
    ev = _make_event_for_strategies(status_tag="DEAD")

    # Trap 1: top ask 0.80 has only 1 share, remaining 4 shares sit at 0.995 -> prof_shares=1 < 5 min_order_shares!
    trap_book_1 = {
        "n-1": _make_book("n-1", bids=[(0.75, 10.0)], asks=[(0.80, 1.0), (0.995, 50.0)]),
    }
    assert generate_signals([ev], trap_book_1, cfg) == []

    # Trap 2: top ask 0.80 has 1 share, second ask 0.985 has 50 shares -> prof_shares=51,
    # Wait: (1.0 - 0.985 - fee) = 0.015 - 0.00015 < 0.015 so 0.985 stops prof_shares at 1 < 5!
    # Also test 0.80 (1sh) + 0.98 (50sh) -> both pass per-level? 1 - 0.98 - 0.0002 = 0.0198 >= 0.015!
    # Here VWAP for 5 shares = (0.80 + 4*0.98)/5 = 0.944 -> legal VWAP signal!
    valid_l2_book = {
        "n-1": _make_book("n-1", bids=[(0.75, 10.0)], asks=[(0.80, 1.0), (0.98, 50.0)]),
    }
    sigs = generate_signals([ev], valid_l2_book, cfg)
    assert len(sigs) == 1
    assert sigs[0].vwap_price == pytest.approx(0.944, abs=1e-4)
    assert sigs[0].limit_price == pytest.approx(0.98, abs=1e-4)


# ----------------------------------------------------------------------
# LiveClobAdapter mocked tests
# ----------------------------------------------------------------------
def _install_fake_clob_module(monkeypatch: pytest.MonkeyPatch, client_cls):
    fake_pkg = types.ModuleType("py_clob_client")
    fake_client_mod = types.ModuleType("py_clob_client.client")
    fake_types_mod = types.ModuleType("py_clob_client.clob_types")
    fake_const_mod = types.ModuleType("py_clob_client.order_builder.constants")
    fake_ob_mod = types.ModuleType("py_clob_client.order_builder")

    class OrderArgs:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class MarketOrderArgs:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class PartialCreateOrderOptions:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class OrderType:
        GTC = "GTC"
        GTD = "GTD"
        FOK = "FOK"

    class AssetType:
        COLLATERAL = "COLLATERAL"

    class BalanceAllowanceParams:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    fake_client_mod.ClobClient = client_cls
    fake_types_mod.OrderArgs = OrderArgs
    fake_types_mod.MarketOrderArgs = MarketOrderArgs
    fake_types_mod.PartialCreateOrderOptions = PartialCreateOrderOptions
    fake_types_mod.OrderType = OrderType
    fake_types_mod.AssetType = AssetType
    fake_types_mod.BalanceAllowanceParams = BalanceAllowanceParams
    fake_const_mod.BUY = "BUY"

    monkeypatch.setitem(sys.modules, "py_clob_client", fake_pkg)
    monkeypatch.setitem(sys.modules, "py_clob_client.client", fake_client_mod)
    monkeypatch.setitem(sys.modules, "py_clob_client.clob_types", fake_types_mod)
    monkeypatch.setitem(sys.modules, "py_clob_client.order_builder", fake_ob_mod)
    monkeypatch.setitem(sys.modules, "py_clob_client.order_builder.constants", fake_const_mod)


def _setup_vault(tmp_path: Path) -> LocalVault:
    vault = LocalVault(tmp_path / "vault.enc")
    vault.save_credentials(private_key=SAMPLE_PK, funder_address=SAMPLE_FUNDER, signature_type=2)
    return vault


def test_live_adapter_passes_options_gtd_post_only_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_calls: list[dict] = []
    posted_calls: list[dict] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def create_or_derive_api_creds(self):
            return {"apiKey": "ak_live_123456"}

        def set_api_creds(self, creds):
            self.creds = creds

        def create_order(self, order_args, options=None):
            created_calls.append({"order_args": order_args, "options": options})
            return {"signed": True}

        def post_order(self, signed, order_type, post_only=False):
            posted_calls.append({"order_type": order_type, "post_only": post_only})
            return {"success": True, "orderID": "0xORD123"}

        def cancel_all(self):
            return {"canceled": ["0xORD123"]}

    _install_fake_clob_module(monkeypatch, FakeClient)
    adapter = LiveClobAdapter(_setup_vault(tmp_path))
    cfg = RiskConfig(trading_mode="LIVE", e2_order_ttl_sec=900)

    sig = SignalCard(
        signal_id="e2:cond-1:YES",
        engine=ENGINE_WEATHER_MAKER,
        event_slug="test",
        event_title="Test",
        event_url="",
        city="London",
        condition_id="cond-1",
        market_id="mkt-1",
        bucket_label="16°C",
        token_id="tok-y",
        pair_token_id="",
        side="YES",
        order_type="MAKER",
        limit_price=0.42,
        target_shares=6.0,
        est_cost_usd=2.52,
        tick_size=0.01,
        neg_risk=True,
    )

    ok, msg = adapter.place_live_order(sig, cfg)
    assert ok
    assert "0xORD123" in msg
    assert len(created_calls) == 1
    opts = created_calls[0]["options"]
    assert opts.tick_size == "0.01"
    assert opts.neg_risk is True
    assert created_calls[0]["order_args"].expiration > 0
    assert posted_calls[0] == {"order_type": "GTD", "post_only": True}

    # cancel_all() works
    ok_c, _ = adapter.cancel_all()
    assert ok_c


def test_live_adapter_fail_closed_on_post_only_type_error_and_success_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) TypeError when post_only kwarg unsupported MUST fail closed (NOT retry without post_only!)
    class OldClobClient:
        def __init__(self, *args, **kwargs):
            pass

        def create_or_derive_api_creds(self):
            return {"apiKey": "ak_123456"}

        def set_api_creds(self, creds):
            pass

        def create_order(self, order_args, options=None):
            return {"signed": True}

        def post_order(self, signed, order_type):  # no post_only param -> raises TypeError!
            return {"success": True, "orderID": "SHOULD_NOT_HAPPEN"}

    _install_fake_clob_module(monkeypatch, OldClobClient)
    adapter = LiveClobAdapter(_setup_vault(tmp_path / "v1"))
    cfg = RiskConfig(trading_mode="LIVE")
    sig = SignalCard(
        signal_id="e2:c:YES",
        engine=ENGINE_WEATHER_MAKER,
        event_slug="t",
        event_title="T",
        event_url="",
        city="London",
        condition_id="c",
        market_id="m",
        bucket_label="16°C",
        token_id="tok",
        pair_token_id="",
        side="YES",
        order_type="MAKER",
        limit_price=0.40,
        target_shares=6.0,
        est_cost_usd=2.40,
    )
    ok, _ = adapter.place_live_order(sig, cfg)
    assert not ok

    # 2) Rejects {"success": False} response from CLOB
    class RejectClient(OldClobClient):
        def post_order(self, signed, order_type, post_only=False):
            return {"success": False, "errorMsg": "not enough balance / allowance"}

    _install_fake_clob_module(monkeypatch, RejectClient)
    adapter2 = LiveClobAdapter(_setup_vault(tmp_path / "v2"))
    ok2, msg2 = adapter2.place_live_order(sig, cfg)
    assert not ok2
    assert "not enough balance" in msg2


def test_live_adapter_test_connection_rejects_creds_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NoneCredsClient:
        def __init__(self, *args, **kwargs):
            pass

        def create_or_derive_api_creds(self):
            return None

    _install_fake_clob_module(monkeypatch, NoneCredsClient)
    adapter = LiveClobAdapter(_setup_vault(tmp_path))
    ok, msg = adapter.test_connection()
    assert not ok
    assert "凭证" in msg or "空" in msg
