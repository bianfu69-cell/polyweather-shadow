"""Red-team unit tests for strategies sizing/fees and strict-realism ShadowBroker."""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

import pytest

from polyweather.config import (
    ENGINE_MERGE_SANDBOX,
    ENGINE_METAR_ARB,
    ENGINE_WEATHER_MAKER,
    RiskConfig,
)
from polyweather.core.models import L2Level, OrderBookSnapshot, SignalCard, TradePrint
from polyweather.core.shadow_broker import ShadowBroker
from polyweather.core.strategies import calc_weather_taker_fee, compute_valid_order_size
from polyweather.storage.db import TerminalDB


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
        timestamp_ms=int(time.time() * 1000),
        source="WS",
        tick_size=tick_size,
    )


def _make_maker_signal(
    *,
    city: str = "New York",
    cond_id: str = "cond-1",
    label: str = "65°F",
    token_id: str = "tok-yes-1",
    complement_token_id: str = "tok-no-1",
    side: str = "YES",
    price: float = 0.40,
    shares: float = 10.0,
) -> SignalCard:
    return SignalCard(
        signal_id=f"{ENGINE_WEATHER_MAKER}:{cond_id}:{side}",
        engine=ENGINE_WEATHER_MAKER,
        event_slug=f"test-{cond_id}",
        event_title=f"Highest temp in {city}",
        event_url="https://polymarket.com/event/test",
        city=city,
        condition_id=cond_id,
        market_id=f"mkt-{cond_id}",
        bucket_label=label,
        token_id=token_id,
        pair_token_id="",
        complement_token_id=complement_token_id,
        side=side,
        order_type="MAKER",
        limit_price=price,
        target_shares=shares,
        est_cost_usd=round(shares * price, 4),
        est_fee_usd=0.0,
        depth_usd=100.0,
        p_ens=0.55,
        p_market=0.40,
        p_cal=0.50,
        edge_pct=10.0,
        grade="A+",
        reason_cn="test maker",
    )


def _make_pair_signal(
    *,
    city: str = "London",
    cond_id: str = "cond-pair",
    label: str = "18°C",
    yes_token: str = "tok-y-pair",
    no_token: str = "tok-n-pair",
    y_px: float = 0.45,
    n_px: float = 0.48,
    shares: float = 5.0,
) -> SignalCard:
    return SignalCard(
        signal_id=f"{ENGINE_MERGE_SANDBOX}:{cond_id}:YES+NO",
        engine=ENGINE_MERGE_SANDBOX,
        event_slug=f"test-{cond_id}",
        event_title=f"Highest temp in {city}",
        event_url="https://polymarket.com/event/test",
        city=city,
        condition_id=cond_id,
        market_id=f"mkt-{cond_id}",
        bucket_label=label,
        token_id=yes_token,
        pair_token_id=no_token,
        side="YES+NO",
        order_type="MAKER_PAIR",
        limit_price=y_px,
        pair_no_price=n_px,
        target_shares=shares,
        est_cost_usd=round(shares * (y_px + n_px), 4),
        est_fee_usd=0.0,
        depth_usd=100.0,
        p_ens=0.50,
        p_market=0.48,
        p_cal=1.0,
        edge_pct=round((1.0 - (y_px + n_px)) * 100.0, 2),
        grade="SANDBOX",
        reason_cn="test pair merge",
    )


def _assert_cash_conserved(db: TerminalDB, initial_bankroll: float = 100.0) -> None:
    """Assert cash + reserved + open_cost - realized_pnl == initial_bankroll for Engines 1 & 2."""
    cash = db.get_cash_usd(initial_bankroll)
    orders = [
        o for o in db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
        if o["engine"] != ENGINE_MERGE_SANDBOX
    ]
    reserved = sum(float(o["reserved_usd"] or 0.0) for o in orders)
    positions = [
        p for p in db.get_positions(limit=5000)
        if p["engine"] != ENGINE_MERGE_SANDBOX
    ]
    open_cost = sum(
        float(p["cost_usd"] or 0.0)
        for p in positions
        if p["status"] in ("OPEN", "ONE_LEGGED_EXPOSED")
    )
    realized_pnl = sum(
        float(p["pnl_usd"] or 0.0)
        for p in positions
        if p["status"] not in ("OPEN", "ONE_LEGGED_EXPOSED")
    )
    assert cash + reserved + open_cost - realized_pnl == pytest.approx(initial_bankroll, abs=1e-4)


def _assert_sandbox_cash_conserved(db: TerminalDB, sandbox_bankroll: float = 100.0) -> None:
    """Assert sandbox_cash + sandbox_reserved + sandbox_open_cost - sandbox_realized_pnl == sandbox_bankroll."""
    s_cash = db.get_sandbox_cash_usd(sandbox_bankroll)
    orders = [
        o for o in db.get_orders(statuses=("OPEN_ORDER",), limit=2000)
        if o["engine"] == ENGINE_MERGE_SANDBOX
    ]
    reserved = sum(float(o["reserved_usd"] or 0.0) for o in orders)
    positions = [
        p for p in db.get_positions(limit=5000)
        if p["engine"] == ENGINE_MERGE_SANDBOX
    ]
    open_cost = sum(
        float(p["cost_usd"] or 0.0)
        for p in positions
        if p["status"] in ("OPEN", "ONE_LEGGED_EXPOSED")
    )
    realized_pnl = sum(
        float(p["pnl_usd"] or 0.0)
        for p in positions
        if p["status"] not in ("OPEN", "ONE_LEGGED_EXPOSED")
    )
    assert s_cash + reserved + open_cost - realized_pnl == pytest.approx(sandbox_bankroll, abs=1e-4)


# ----------------------------------------------------------------------
# Fees & Polymarket minSize sizing
# ----------------------------------------------------------------------
def test_calc_weather_taker_fee() -> None:
    assert calc_weather_taker_fee(100.0, 0.50) == pytest.approx(0.25, abs=1e-6)
    assert calc_weather_taker_fee(100.0, 0.01) == pytest.approx(0.0099, abs=1e-6)
    assert calc_weather_taker_fee(100.0, 0.99) == pytest.approx(0.0099, abs=1e-6)
    assert calc_weather_taker_fee(10.0, 0.0) == 0.0
    assert calc_weather_taker_fee(10.0, 1.0) == 0.0
    assert calc_weather_taker_fee(0.0, 0.50) == 0.0


def test_compute_valid_order_size() -> None:
    cfg = RiskConfig(min_trade_usd=2.0, max_trade_usd=5.0, min_order_shares=5.0)

    for bad_px in (0.0, -0.1, 1.0, 1.05):
        sh, _, rej = compute_valid_order_size(bad_px, cfg)
        assert sh == 0.0
        assert rej != ""

    sh, cost, rej = compute_valid_order_size(0.95, cfg, target_usd=2.0)
    assert sh == 5.0
    assert cost == pytest.approx(4.75, abs=1e-6)
    assert rej == ""

    sh, cost, rej = compute_valid_order_size(0.80, cfg, target_usd=2.0)
    assert sh == 5.0
    assert cost == pytest.approx(4.00, abs=1e-6)
    assert rej == ""

    tight_cfg = RiskConfig(min_trade_usd=2.0, max_trade_usd=3.50, min_order_shares=5.0)
    sh, cost, rej = compute_valid_order_size(0.80, tight_cfg, target_usd=2.0)
    assert sh == 0.0
    assert cost == pytest.approx(4.00, abs=1e-6)
    assert "上限" in rej


# ----------------------------------------------------------------------
# Strict FIFO queue-aware Maker fills & cross-token prints
# ----------------------------------------------------------------------
def test_maker_fifo_queue_requires_queue_plus_shares_and_side_filtering(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    book = _make_book("tok-yes-1", bids=[(0.40, 50.0)], asks=[(0.48, 40.0)])
    sig = _make_maker_signal(price=0.40, shares=10.0, complement_token_id="tok-no-1")
    ok, _ = broker.place_signal(sig, {"tok-yes-1": book})
    assert ok
    _assert_cash_conserved(db)

    # Zero / negative trade sizes MUST be ignored
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.40, size=0.0, side="SELL"))
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.35, size=-5.0, side="SELL"))
    assert db.get_orders(statuses=("OPEN_ORDER",))[0]["queue_ahead_shares"] == pytest.approx(50.0, abs=1e-6)

    # Aggressive BUY on our resting YES bid hits the ASK, NOT our resting BID -> MUST be ignored!
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.40, size=200.0, side="BUY"))
    assert db.get_orders(statuses=("OPEN_ORDER",))[0]["queue_ahead_shares"] == pytest.approx(50.0, abs=1e-6)

    # Print ABOVE limit (0.45) does NOT touch our resting bid
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.45, size=100.0, side="SELL"))
    assert db.get_orders(statuses=("OPEN_ORDER",))[0]["queue_ahead_shares"] == pytest.approx(50.0, abs=1e-6)

    # SELL at limit 0.40 size 30 drains queue from 50 -> 20
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.40, size=30.0, side="SELL"))
    assert db.get_orders(statuses=("OPEN_ORDER",))[0]["queue_ahead_shares"] == pytest.approx(20.0, abs=1e-6)

    # Cross-token print: aggressive BUY NO @ 0.60 (= 1 - 0.40) drains YES bid queue!
    # 20 shares drained -> queue reaches 0, STILL needs our own 10 shares drained before fill!
    broker.on_trade_print(TradePrint(token_id="tok-no-1", price=0.60, size=20.0, side="BUY"))
    still_open = db.get_orders(statuses=("OPEN_ORDER",))
    assert len(still_open) == 1
    assert still_open[0]["queue_ahead_shares"] == pytest.approx(0.0, abs=1e-6)

    # 1 share at queue=0 MUST NOT fake-fill a 10-share resting order!
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.40, size=1.0, side="SELL"))
    assert len(db.get_orders(statuses=("OPEN_ORDER",))) == 1

    # Remaining 9 shares complete the fill with 0% Maker fee
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.40, size=9.0, side="SELL"))
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    filled = db.get_orders(statuses=("FILLED",))[0]
    assert filled["fill_fee_usd"] == 0.0
    assert filled["fill_price"] == pytest.approx(0.40, abs=1e-6)
    _assert_cash_conserved(db)
    db.close()


def test_maker_queue_zero_no_fake_fill_on_one_share(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    book = _make_book("tok-yes-1", bids=[(0.39, 10.0)], asks=[(0.48, 40.0)])
    sig = _make_maker_signal(price=0.40, shares=10.0)  # improving bid -> queue_ahead=0
    ok, _ = broker.place_signal(sig, {"tok-yes-1": book})
    assert ok
    assert db.get_orders(statuses=("OPEN_ORDER",))[0]["queue_ahead_shares"] == 0.0

    # 1 share traded at 0.40 MUST NOT fill all 10 shares
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.40, size=1.0, side="SELL"))
    assert len(db.get_orders(statuses=("OPEN_ORDER",))) == 1
    assert db.get_positions(statuses=("OPEN",)) == []

    # Trade-through strictly below 0.40 of full 10 shares fills
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.38, size=10.0, side="SELL"))
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    assert len(db.get_positions(statuses=("OPEN",))) == 1
    _assert_cash_conserved(db)
    db.close()


def test_maker_book_cross_fills_and_postonly_rejects(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    tight_book = _make_book("tok-yes-1", bids=[(0.39, 30.0)], asks=[(0.40, 20.0)])
    ok, msg = broker.place_signal(_make_maker_signal(price=0.40, shares=10.0), {"tok-yes-1": tight_book})
    assert not ok
    assert "postOnly" in msg
    _assert_cash_conserved(db)

    wide_book = _make_book("tok-yes-1", bids=[(0.40, 80.0)], asks=[(0.46, 20.0)])
    ok, _ = broker.place_signal(_make_maker_signal(price=0.40, shares=10.0), {"tok-yes-1": wide_book})
    assert ok

    crossed_book = _make_book("tok-yes-1", bids=[(0.38, 10.0)], asks=[(0.40, 15.0)])
    broker.on_book_update(crossed_book)
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    pos = db.get_positions(statuses=("OPEN",))[0]
    assert pos["entry_fee_usd"] == 0.0
    _assert_cash_conserved(db)
    db.close()


def test_expired_order_rejected_not_filled_on_trade_or_book(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    book = _make_book("tok-yes-1", bids=[(0.39, 0.0)], asks=[(0.48, 20.0)])
    assert broker.place_signal(_make_maker_signal(cond_id="c-exp1", token_id="tok-yes-1", price=0.40, shares=10.0), {"tok-yes-1": book})[0]
    ord1 = db.get_orders(statuses=("OPEN_ORDER",))[0]
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).isoformat(timespec="seconds")
    db.update_order(ord1["order_id"], expires_at=past)

    # Overnight trade print on expired order MUST expire it & refund cash, NOT fill!
    broker.on_trade_print(TradePrint(token_id="tok-yes-1", price=0.35, size=50.0, side="SELL"))
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    assert len(db.get_orders(statuses=("EXPIRED",))) == 1
    assert db.get_positions(statuses=("OPEN",)) == []
    assert db.get_cash_usd() == pytest.approx(100.0, abs=1e-4)
    _assert_cash_conserved(db)

    # Same check inside on_book_update
    book2 = _make_book("tok-yes-2", bids=[(0.39, 0.0)], asks=[(0.48, 20.0)])
    assert broker.place_signal(_make_maker_signal(cond_id="c-exp2", token_id="tok-yes-2", price=0.40, shares=10.0), {"tok-yes-2": book2})[0]
    ord2 = db.get_orders(statuses=("OPEN_ORDER",))[0]
    db.update_order(ord2["order_id"], expires_at=past)

    broker.on_book_update(_make_book("tok-yes-2", bids=[(0.35, 10.0)], asks=[(0.38, 20.0)]))
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    assert len(db.get_orders(statuses=("EXPIRED",))) == 2
    assert db.get_positions(statuses=("OPEN",)) == []
    assert db.get_cash_usd() == pytest.approx(100.0, abs=1e-4)
    _assert_cash_conserved(db)
    db.close()


# ----------------------------------------------------------------------
# Unequal manual_merge_condition & midnight daily_start_equity rollover
# ----------------------------------------------------------------------
def test_manual_merge_condition_unequal_split(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    by = _make_book("tok-y", bids=[(0.39, 0.0)], asks=[(0.45, 50.0)])
    bn = _make_book("tok-n", bids=[(0.49, 0.0)], asks=[(0.55, 50.0)])
    books = {"tok-y": by, "tok-n": bn}

    # Open 10 YES @ 0.40 ($4.00) via broker, and seed 5 NO @ 0.50 ($2.50) on same condition_id
    assert broker.place_signal(_make_maker_signal(cond_id="cond-unequal", token_id="tok-y", side="YES", price=0.40, shares=10.0), books)[0]
    broker.on_trade_print(TradePrint(token_id="tok-y", price=0.39, size=15.0, side="SELL"))
    db.insert_position(
        {
            "pos_id": "POS-NO-UNEQUAL",
            "opened_at": "2026-12-29T10:00:00+00:00",
            "closed_at": "",
            "engine": ENGINE_WEATHER_MAKER,
            "mode": "SHADOW",
            "event_slug": "test-cond-unequal",
            "event_title": "Highest temp in New York",
            "city": "New York",
            "condition_id": "cond-unequal",
            "market_id": "mkt-cond-unequal",
            "bucket_label": "65°F",
            "token_id": "tok-n",
            "side": "NO",
            "shares": 5.0,
            "entry_price": 0.50,
            "entry_fee_usd": 0.0,
            "cost_usd": 2.50,
            "current_price": 0.50,
            "status": "OPEN",
            "payout_usd": 0.0,
            "exit_fee_usd": 0.0,
            "pnl_usd": 0.0,
            "pair_group_id": "",
            "p_model": 0.60,
            "p_market": 0.50,
            "note_cn": "",
        }
    )
    db.set_cash_usd(93.50)
    assert len(db.get_positions(statuses=("OPEN",))) == 2
    assert db.get_cash_usd() == pytest.approx(93.50, abs=1e-4)
    _assert_cash_conserved(db)

    ok, _ = broker.manual_merge_condition("cond-unequal")
    assert ok

    # 5 pairs merged -> payout $5.00, cost = 5*0.40 + 5*0.50 = $4.50 -> +$0.50 profit!
    # Remainder 5 YES stays OPEN with $2.00 cost!
    open_after = db.get_positions(statuses=("OPEN",))
    assert len(open_after) == 1
    assert open_after[0]["side"] == "YES"
    assert open_after[0]["shares"] == pytest.approx(5.0, abs=1e-4)
    assert open_after[0]["cost_usd"] == pytest.approx(2.00, abs=1e-4)

    merged_after = db.get_positions(statuses=("MERGED",))
    assert sum(float(p["pnl_usd"]) for p in merged_after) == pytest.approx(0.50, abs=1e-4)
    assert db.get_cash_usd() == pytest.approx(98.50, abs=1e-4)
    _assert_cash_conserved(db)
    db.close()


def test_midnight_daily_start_equity_rollover_profit_and_drawdown(tmp_path: Path) -> None:
    yesterday = (dt.datetime.now() - dt.timedelta(days=1)).strftime("%Y-%m-%d")

    # Case A: Account grew to $130 yesterday -> rollover MUST pass $130.00 so daily_pnl == 0.0
    db1 = TerminalDB(tmp_path / "profit.db")
    cfg1 = RiskConfig(initial_bankroll_usd=100.0)
    db1.set_cash_usd(130.0)
    db1.set_setting("daily_start_equity", {"date": yesterday, "equity": 100.0})
    broker1 = ShadowBroker(db1, cfg1)
    s1 = broker1.get_account_summary()
    assert s1["equity_usd"] == pytest.approx(130.0, abs=1e-4)
    assert s1["daily_pnl_usd"] == pytest.approx(0.0, abs=1e-4)
    db1.close()

    # Case B: Account drew down to $93.50 yesterday -> rollover MUST pass $93.50 so daily_pnl == 0.0 (no false CB!)
    db2 = TerminalDB(tmp_path / "drawdown.db")
    cfg2 = RiskConfig(initial_bankroll_usd=100.0, daily_loss_limit_usd=6.0)
    db2.set_cash_usd(93.50)
    db2.set_setting("daily_start_equity", {"date": yesterday, "equity": 100.0})
    broker2 = ShadowBroker(db2, cfg2)
    s2 = broker2.get_account_summary()
    assert s2["equity_usd"] == pytest.approx(93.50, abs=1e-4)
    assert s2["daily_pnl_usd"] == pytest.approx(0.0, abs=1e-4)
    broker2.tick_housekeeping({})
    assert broker2.cfg.kill_switch_tripped is False
    db2.close()


# ----------------------------------------------------------------------
# Engine 3: Isolated $100 Sandbox Ledger, auto-merge, spread-relative stop
# ----------------------------------------------------------------------
def test_engine3_isolated_sandbox_ledger_and_auto_merge(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(initial_bankroll_usd=100.0, sandbox_bankroll_usd=100.0, max_city_exposure_usd=5.0)
    broker = ShadowBroker(db, cfg)

    y_book = _make_book("tok-y-pair", bids=[(0.45, 0.0)], asks=[(0.50, 40.0)])
    n_book = _make_book("tok-n-pair", bids=[(0.48, 0.0)], asks=[(0.53, 40.0)])
    books = {"tok-y-pair": y_book, "tok-n-pair": n_book}
    sig = _make_pair_signal(city="NYC", cond_id="cond-shared", y_px=0.45, n_px=0.48, shares=5.0)

    ok, _ = broker.place_signal(sig, books)
    assert ok

    # Does NOT steal Engine 1/2 cash ($100.00 untouched!), city cap, or duplicate slot!
    assert db.get_cash_usd() == pytest.approx(100.0, abs=1e-4)
    expected_pair_cost = 5.0 * (0.45 + 0.48)  # $4.65
    assert db.get_sandbox_cash_usd() == pytest.approx(100.0 - expected_pair_cost, abs=1e-4)

    # Engine 2 can still trade NYC & same condition_id up to its $5 city cap
    e2_book = _make_book("tok-e2", bids=[(0.39, 0.0)], asks=[(0.45, 40.0)])
    ok_e2, _ = broker.place_signal(
        _make_maker_signal(city="NYC", cond_id="cond-shared", token_id="tok-e2", price=0.40, shares=10.0),
        {"tok-e2": e2_book},
    )
    assert ok_e2
    assert db.get_cash_usd() == pytest.approx(96.0, abs=1e-4)

    # Fill Engine 3 legs -> auto MERGE on sandbox ledger
    broker.on_trade_print(TradePrint(token_id="tok-y-pair", price=0.44, size=10.0, side="SELL"))
    assert len(db.get_positions(statuses=("ONE_LEGGED_EXPOSED",))) == 1

    broker.on_trade_print(TradePrint(token_id="tok-n-pair", price=0.47, size=10.0, side="SELL"))
    merged = db.get_positions(statuses=("MERGED",))
    assert len(merged) == 2
    assert sum(float(p["payout_usd"]) for p in merged) == pytest.approx(5.00, abs=1e-4)
    assert sum(float(p["pnl_usd"]) for p in merged) == pytest.approx(0.35, abs=1e-4)
    assert db.get_sandbox_cash_usd() == pytest.approx(100.35, abs=1e-4)

    # Excluded from Graduation Gate main PnL, reported in sandbox_pnl_usd
    gate = broker.get_gate_status()
    assert gate.net_pnl_usd == pytest.approx(0.0, abs=1e-4)
    assert gate.sandbox_pnl_usd == pytest.approx(0.35, abs=1e-4)

    _assert_cash_conserved(db)
    _assert_sandbox_cash_conserved(db)
    db.close()


def test_engine3_spread_relative_adverse_drift_stop_loss(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(e3_max_adverse_drift=0.025, e3_one_leg_timeout_sec=180)
    broker = ShadowBroker(db, cfg)

    # Normal 3c spread on both sides: YES bid=0.45 ask=0.48, NO bid=0.48 ask=0.51
    y_book = _make_book("tok-y-pair", bids=[(0.45, 0.0)], asks=[(0.48, 40.0)])
    n_book = _make_book("tok-n-pair", bids=[(0.48, 0.0)], asks=[(0.51, 40.0)])
    sig = _make_pair_signal(y_px=0.45, n_px=0.48, shares=5.0)
    assert broker.place_signal(sig, {"tok-y-pair": y_book, "tok-n-pair": n_book})[0]

    # Fill YES leg at 0.45 -> ONE_LEGGED_EXPOSED
    broker.on_trade_print(TradePrint(token_id="tok-y-pair", price=0.44, size=10.0, side="SELL"))
    exposed = db.get_positions(statuses=("ONE_LEGGED_EXPOSED",))
    assert len(exposed) == 1

    # Normal 3c spread (YES bid=0.45, NO ask=0.51) MUST NOT insta-unwind!
    broker.on_book_update(_make_book("tok-n-pair", bids=[(0.48, 20.0)], asks=[(0.51, 20.0)]))
    assert len(db.get_positions(statuses=("ONE_LEGGED_EXPOSED",))) == 1
    assert db.get_positions(statuses=("UNWOUND",)) == []

    # Simulate elapsed time past grace window (e.g. 60s < 180s timeout), with real adverse drift > 0.025
    past_grace = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)).isoformat(timespec="seconds")
    db.update_position(exposed[0]["pos_id"], opened_at=past_grace)

    # Adverse move past grace window: entry_spread=0.03, YES=0.45, NO ask spikes to 0.62 ->
    # adverse_drift = (0.45 + 0.62) - (1.0 + 0.03) = 0.04 > 0.025 -> MUST unwind!
    broker.on_book_update(_make_book("tok-y-pair", bids=[(0.40, 20.0)], asks=[(0.43, 20.0)]))
    broker.on_book_update(_make_book("tok-n-pair", bids=[(0.58, 20.0)], asks=[(0.62, 20.0)]))

    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    unwound = db.get_positions(statuses=("UNWOUND",))
    assert len(unwound) == 1
    p = unwound[0]
    expected_fee = calc_weather_taker_fee(5.0, 0.40)
    assert p["exit_fee_usd"] == pytest.approx(expected_fee, abs=1e-6)
    assert p["pnl_usd"] == pytest.approx(5.0 * 0.40 - expected_fee - 5.0 * 0.45, abs=1e-4)

    _assert_cash_conserved(db)
    _assert_sandbox_cash_conserved(db)
    db.close()


# ----------------------------------------------------------------------
# Risk limits, CB, >2000 snapshot drawdown, BSS n>=30 gate, WAL cooldown
# ----------------------------------------------------------------------
def test_city_exposure_limit_rejected(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(max_city_exposure_usd=12.0, max_trade_usd=5.0)
    broker = ShadowBroker(db, cfg)

    books = {
        "t1": _make_book("t1", bids=[(0.50, 10.0)], asks=[(0.60, 10.0)]),
        "t2": _make_book("t2", bids=[(0.50, 10.0)], asks=[(0.60, 10.0)]),
        "t3": _make_book("t3", bids=[(0.50, 10.0)], asks=[(0.60, 10.0)]),
    }
    ok1, _ = broker.place_signal(_make_maker_signal(city="NYC", cond_id="c1", token_id="t1", price=0.50, shares=10.0), books)
    ok2, _ = broker.place_signal(_make_maker_signal(city="NYC", cond_id="c2", token_id="t2", price=0.50, shares=10.0), books)
    ok3, msg3 = broker.place_signal(_make_maker_signal(city="NYC", cond_id="c3", token_id="t3", price=0.50, shares=10.0), books)

    assert ok1 and ok2
    assert not ok3
    assert "敞口超限" in msg3
    _assert_cash_conserved(db)
    db.close()


def test_daily_loss_circuit_breaker_trips_and_cancels_open_orders(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(initial_bankroll_usd=100.0, daily_loss_limit_usd=6.0, max_trade_usd=5.0, max_city_exposure_usd=12.0)
    broker = ShadowBroker(db, cfg)

    b1 = _make_book("t1", bids=[(0.40, 0.0)], asks=[(0.50, 10.0)])
    b2 = _make_book("t2", bids=[(0.40, 0.0)], asks=[(0.50, 10.0)])
    b_open = _make_book("t-open", bids=[(0.30, 0.0)], asks=[(0.45, 10.0)])
    books = {"t1": b1, "t2": b2, "t-open": b_open}

    assert broker.place_signal(_make_maker_signal(city="NYC", cond_id="c1", token_id="t1", price=0.40, shares=10.0), books)[0]
    assert broker.place_signal(_make_maker_signal(city="London", cond_id="c2", token_id="t2", price=0.40, shares=10.0), books)[0]
    assert broker.place_signal(_make_maker_signal(city="Paris", cond_id="c3", token_id="t-open", price=0.30, shares=10.0), books)[0]

    broker.on_trade_print(TradePrint(token_id="t1", price=0.39, size=10.0, side="SELL"))
    broker.on_trade_print(TradePrint(token_id="t2", price=0.39, size=10.0, side="SELL"))
    assert len(db.get_orders(statuses=("OPEN_ORDER",))) == 1

    for p in db.get_positions(statuses=("OPEN",)):
        broker.settle_position(p["pos_id"], won=False, reason="test loss")

    broker.tick_housekeeping(books)
    assert broker.cfg.kill_switch_tripped is True
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []
    assert len(db.get_orders(statuses=("CANCELLED",))) == 1

    b4 = _make_book("t4", bids=[(0.30, 0.0)], asks=[(0.40, 10.0)])
    ok, msg = broker.place_signal(_make_maker_signal(city="Tokyo", cond_id="c4", token_id="t4", price=0.30, shares=10.0), {"t4": b4})
    assert not ok
    assert "急停" in msg
    _assert_cash_conserved(db)
    db.close()


def test_all_time_max_drawdown_survives_over_2000_snapshots(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig(initial_bankroll_usd=100.0))

    # Record a 15% drawdown early on
    db.set_cash_usd(85.0)
    db.set_peak_equity(100.0)
    broker.record_equity_snapshot()

    # Recover cash and insert 2100 healthy 0%-drawdown snapshots after it
    db.set_cash_usd(105.0)
    with db.transaction():
        for i in range(2100):
            db.record_equity_snapshot(
                {
                    "ts": f"2026-12-29T00:{i // 60:02d}:{i % 60:02d}+00:00",
                    "cash_usd": 105.0,
                    "reserved_usd": 0.0,
                    "pos_value_usd": 0.0,
                    "equity_usd": 105.0,
                    "realized_pnl_usd": 5.0,
                    "unrealized_pnl_usd": 0.0,
                    "daily_pnl_usd": 0.0,
                    "peak_equity_usd": 105.0,
                    "drawdown_pct": 0.0,
                }
            )

    gate = broker.get_gate_status()
    assert gate.max_drawdown_pct >= 15.0
    assert gate.drawdown_ok is False
    db.close()


def test_graduation_gate_requires_30_bss_samples_and_min_realized_total_pnl(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(
        initial_bankroll_usd=100.0,
        max_city_exposure_usd=100.0,
        max_total_deployed_usd=100.0,
        max_trade_usd=10.0,
    )
    broker = ShadowBroker(db, cfg)

    # Seed 30 settled Engine 1 wins (+$30 realized)
    for i in range(30):
        pid = f"POS-E1-{i}"
        db.insert_position(
            {
                "pos_id": pid,
                "opened_at": "2026-12-29T00:00:00+00:00",
                "closed_at": "2026-12-29T01:00:00+00:00",
                "engine": ENGINE_METAR_ARB,
                "mode": "SHADOW",
                "event_slug": f"e-{i}",
                "event_title": "Test",
                "city": f"City{i}",
                "condition_id": f"cid-{i}",
                "market_id": f"mid-{i}",
                "bucket_label": "16C",
                "token_id": f"t-{i}",
                "side": "YES",
                "shares": 10.0,
                "entry_price": 0.90,
                "entry_fee_usd": 0.0,
                "cost_usd": 9.0,
                "current_price": 1.0,
                "status": "WON",
                "payout_usd": 10.0,
                "exit_fee_usd": 0.0,
                "pnl_usd": 1.0,
                "pair_group_id": "",
                "p_model": 1.0,
                "p_market": 0.90,
                "note_cn": "",
            }
        )
    db.set_cash_usd(130.0)

    # Only n=1 Engine 2 BSS sample (+100% BSS) MUST FAIL the n>=30 gate!
    db.upsert_bss_sample("POS-E2-0", ENGINE_WEATHER_MAKER, "London", "16C", "YES", 0.90, 0.50, condition_id="c-e2-0")
    db.settle_bss_sample("POS-E2-0", 1)
    gate_n1 = broker.get_gate_status()
    assert gate_n1.settled_ok is True
    assert gate_n1.engine2_bss_samples == 1
    assert gate_n1.bss_ok is False
    assert gate_n1.all_passed is False

    # Add 29 more settled Engine 2 BSS samples -> n=30 passes BSS & all_passed
    for i in range(1, 30):
        pid = f"POS-E2-{i}"
        db.upsert_bss_sample(pid, ENGINE_WEATHER_MAKER, "London", "16C", "YES", 0.90, 0.50, condition_id=f"c-e2-{i}")
        db.settle_bss_sample(pid, 1)
    gate_n30 = broker.get_gate_status()
    assert gate_n30.engine2_bss_samples == 30
    assert gate_n30.bss_ok is True
    assert gate_n30.net_pnl_ok is True
    assert gate_n30.all_passed is True

    # Open position with huge unrealized loss (-$35) -> realized=+$30, total=-$5 -> min(realized, total) <= 0 -> FAILS!
    db.insert_position(
        {
            "pos_id": "POS-BAG",
            "opened_at": "2026-12-29T02:00:00+00:00",
            "closed_at": "",
            "engine": ENGINE_WEATHER_MAKER,
            "mode": "SHADOW",
            "event_slug": "e-bag",
            "event_title": "Test",
            "city": "Paris",
            "condition_id": "cid-bag",
            "market_id": "mid-bag",
            "bucket_label": "12C",
            "token_id": "t-bag",
            "side": "YES",
            "shares": 40.0,
            "entry_price": 0.90,
            "entry_fee_usd": 0.0,
            "cost_usd": 36.0,
            "current_price": 0.025,  # value = $1.00, unrealized = -$35.00
            "status": "OPEN",
            "payout_usd": 0.0,
            "exit_fee_usd": 0.0,
            "pnl_usd": 0.0,
            "pair_group_id": "",
            "p_model": 0.90,
            "p_market": 0.80,
            "note_cn": "",
        }
    )
    db.set_cash_usd(94.0)  # 100 + 30 realized - 36 open_cost
    gate_bag = broker.get_gate_status()
    assert gate_bag.net_pnl_ok is False
    assert gate_bag.all_passed is False
    _assert_cash_conserved(db)
    db.close()


def test_settle_bss_samples_by_condition_for_unwound_engine2(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    book = _make_book("tok-y-bss", bids=[(0.39, 0.0)], asks=[(0.50, 20.0)])
    sig = _make_maker_signal(cond_id="cond-bss-unwind", token_id="tok-y-bss", side="YES", price=0.40, shares=10.0)
    assert broker.place_signal(sig, {"tok-y-bss": book})[0]
    broker.on_trade_print(TradePrint(token_id="tok-y-bss", price=0.39, size=10.0, side="SELL"))

    # Manually unwind Engine 2 position before market resolves
    pos = db.get_positions(statuses=("OPEN",))[0]
    ok, _ = broker.manual_close_position(pos["pos_id"], _make_book("tok-y-bss", bids=[(0.42, 20.0)], asks=[(0.48, 20.0)]))
    assert ok
    assert db.get_bss_samples(engine=ENGINE_WEATHER_MAKER, settled_only=True) == []

    # Market later resolves YES -> previously unwound Engine 2 sample MUST settle as outcome=1
    updated = db.settle_bss_samples_by_condition("cond-bss-unwind", "YES")
    assert updated == 1
    settled_samples = db.get_bss_samples(engine=ENGINE_WEATHER_MAKER, settled_only=True)
    assert len(settled_samples) == 1
    assert settled_samples[0]["outcome"] == 1
    _assert_cash_conserved(db)
    db.close()


def test_reject_log_cooldown_prevents_wal_spam(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    tight_book = _make_book("tok-yes-1", bids=[(0.39, 30.0)], asks=[(0.40, 20.0)])
    sig = _make_maker_signal(cond_id="cond-spam", token_id="tok-yes-1", price=0.40, shares=10.0)

    for _ in range(6):
        ok, _ = broker.place_signal(sig, {"tok-yes-1": tight_book}, auto_exec=True)
        assert not ok

    reject_logs = db.get_action_log(action_filter="REJECT", limit=100)
    assert len(reject_logs) == 1
    _assert_cash_conserved(db)
    db.close()


def test_reconcile_on_startup_restores_tokens_and_expires_stale_orders(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    b_stale = _make_book("tok-stale", bids=[(0.39, 0.0)], asks=[(0.50, 20.0)])
    b_active = _make_book("tok-active", bids=[(0.39, 0.0)], asks=[(0.50, 20.0)])
    b_pos = _make_book("tok-pos", bids=[(0.39, 0.0)], asks=[(0.50, 20.0)])
    books = {"tok-stale": b_stale, "tok-active": b_active, "tok-pos": b_pos}

    assert broker.place_signal(_make_maker_signal(cond_id="c-stale", token_id="tok-stale", price=0.40, shares=10.0), books)[0]
    assert broker.place_signal(_make_maker_signal(cond_id="c-active", token_id="tok-active", price=0.40, shares=10.0), books)[0]
    assert broker.place_signal(_make_maker_signal(cond_id="c-pos", token_id="tok-pos", price=0.40, shares=10.0), books)[0]
    broker.on_trade_print(TradePrint(token_id="tok-pos", price=0.39, size=10.0, side="SELL"))

    # Mark first order stale
    stale_ord = next(o for o in db.get_orders(statuses=("OPEN_ORDER",)) if o["token_id"] == "tok-stale")
    db.update_order(stale_ord["order_id"], expires_at="2020-01-01T00:00:00+00:00")

    anomalies = broker.reconcile_on_startup()
    assert anomalies == []
    assert broker.has_active_interest("tok-active") is True
    assert broker.has_active_interest("tok-stale") is False
    assert len(db.get_orders(statuses=("EXPIRED",))) == 1
    assert len(db.get_orders(statuses=("OPEN_ORDER",))) == 1
    assert db.get_cash_usd() == pytest.approx(92.0, abs=1e-4)  # 100 - 4(active) - 4(pos)
    _assert_cash_conserved(db)
    db.close()


def test_manual_kill_switch_and_initial_gate_status(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    broker = ShadowBroker(db, RiskConfig())

    gate = broker.get_gate_status()
    assert gate.all_passed is False
    assert gate.settled_count == 0
    assert gate.settled_ok is False
    assert gate.net_pnl_ok is False
    assert gate.bss_ok is False

    b1 = _make_book("t1", bids=[(0.35, 0.0)], asks=[(0.45, 10.0)])
    assert broker.place_signal(_make_maker_signal(city="Seoul", cond_id="c1", token_id="t1", price=0.35, shares=10.0), {"t1": b1})[0]
    assert len(db.get_orders(statuses=("OPEN_ORDER",))) == 1

    broker.trip_kill_switch("manual test stop")
    assert broker.cfg.kill_switch_tripped is True
    assert db.get_orders(statuses=("OPEN_ORDER",)) == []

    b2 = _make_book("t2", bids=[(0.35, 0.0)], asks=[(0.45, 10.0)])
    ok, _ = broker.place_signal(_make_maker_signal(city="Seoul", cond_id="c2", token_id="t2", price=0.35, shares=10.0), {"t2": b2})
    assert not ok
    _assert_cash_conserved(db)
    db.close()


def test_reset_kill_switch_reanchors_daily_equity_no_9s_retrip(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(initial_bankroll_usd=100.0, daily_loss_limit_usd=6.0)
    broker = ShadowBroker(db, cfg)

    # Simulate open position with -$7.50 unrealized drawdown ($100 -> $92.50)
    bk_open = _make_book("tok-dd", bids=[(0.34, 0.0)], asks=[(0.40, 20.0)])
    sig = _make_maker_signal(city="Shanghai", cond_id="c-dd", token_id="tok-dd", price=0.35, shares=23.0)
    # 23 * 0.35 = $8.05 (allow larger max_trade_usd for this test)
    cfg.max_trade_usd = 10.0
    broker.update_config(cfg)
    assert broker.place_signal(sig, {"tok-dd": bk_open})[0]
    broker.on_trade_print(TradePrint(token_id="tok-dd", price=0.34, size=30.0, side="SELL"))

    # Mark down sharply to 0.02 -> unrealized loss = 23 * (0.02 - 0.35) = -$7.59 <= -$6.00
    bk_crash = _make_book("tok-dd", bids=[(0.02, 50.0)], asks=[(0.05, 50.0)])
    broker.tick_housekeeping({"tok-dd": bk_crash})
    assert broker.cfg.kill_switch_tripped is True

    # User manually unlocks -> daily_start_equity re-anchors to current equity ($92.41)
    broker.reset_kill_switch()
    assert broker.cfg.kill_switch_tripped is False
    # Next housekeeping tick MUST NOT immediately re-trip!
    broker.tick_housekeeping({"tok-dd": bk_crash})
    assert broker.cfg.kill_switch_tripped is False
    summary = broker.get_account_summary()
    assert summary["daily_pnl_usd"] == pytest.approx(0.0, abs=1e-3)
    db.checkpoint_wal("PASSIVE")
    _assert_cash_conserved(db)
    db.close()


def test_engine2_blocks_same_event_same_side_stacking(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "test.db")
    cfg = RiskConfig(initial_bankroll_usd=100.0, max_city_exposure_usd=20.0)
    broker = ShadowBroker(db, cfg)

    b1 = _make_book("tok-sh-13", bids=[(0.15, 0.0)], asks=[(0.20, 40.0)])
    b2 = _make_book("tok-sh-12", bids=[(0.35, 0.0)], asks=[(0.40, 40.0)])
    s1 = _make_maker_signal(city="Shanghai", cond_id="c-sh-13", token_id="tok-sh-13", price=0.15, shares=20.0, side="YES")
    s1.event_slug = "highest-temperature-in-shanghai-on-december-30-2026"
    s2 = _make_maker_signal(city="Shanghai", cond_id="c-sh-12", token_id="tok-sh-12", price=0.35, shares=10.0, side="YES")
    s2.event_slug = "highest-temperature-in-shanghai-on-december-30-2026"
    s3_no = _make_maker_signal(city="Shanghai", cond_id="c-sh-15", token_id="tok-sh-15", price=0.80, shares=5.0, side="NO")
    s3_no.event_slug = "highest-temperature-in-shanghai-on-december-30-2026"
    b3 = _make_book("tok-sh-15", bids=[(0.80, 0.0)], asks=[(0.84, 40.0)])

    ok1, _ = broker.place_signal(s1, {"tok-sh-13": b1})
    assert ok1
    # Same event + same YES side on adjacent bucket MUST be rejected!
    ok2, _msg2 = broker.place_signal(s2, {"tok-sh-12": b2})
    assert not ok2
    # Opposite side (NO) on the SAME city-day event_slug is ALSO rejected (correlated double-betting)!
    ok3, _ = broker.place_signal(s3_no, {"tok-sh-15": b3})
    assert not ok3
    # Different event_slug (next day) IS allowed
    s4_next = _make_maker_signal(city="Shanghai", cond_id="c-sh-next", token_id="tok-sh-next", price=0.78, shares=5.0, side="NO")
    s4_next.event_slug = "highest-temperature-in-shanghai-on-december-31-2026"
    b4 = _make_book("tok-sh-next", bids=[(0.78, 0.0)], asks=[(0.82, 40.0)])
    ok4, _ = broker.place_signal(s4_next, {"tok-sh-next": b4})
    assert ok4
    _assert_cash_conserved(db)
    db.close()
