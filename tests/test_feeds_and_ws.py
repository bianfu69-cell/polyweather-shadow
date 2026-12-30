"""Red-team tests for LocalOrderBookStore, Gamma parser, station_meta, proxy, and CLOB resolution."""

from __future__ import annotations

import math
import urllib.request

import pytest

from polyweather.core.models import L2Level, OrderBookSnapshot
from polyweather.data_feeds import clob_rest, gamma_client, station_meta
from polyweather.data_feeds.clob_ws import ClobWebSocketWorker, LocalOrderBookStore


# ----------------------------------------------------------------------
# LocalOrderBookStore tests
# ----------------------------------------------------------------------
def test_local_orderbook_store_monotonicity_ws_not_overwritten_by_older_rest() -> None:
    store = LocalOrderBookStore()
    store.apply_book_event(
        {
            "asset_id": "tok-1",
            "bids": [{"price": "0.45", "size": "100"}],
            "asks": [{"price": "0.48", "size": "80"}],
            "timestamp": 1700000002000,
        }
    )

    # Older REST snapshot (timestamp_ms=1700000001000 <= 1700000002000) MUST NOT overwrite WS state
    older_rest = OrderBookSnapshot(
        token_id="tok-1",
        bids=[L2Level(0.10, 10.0)],
        asks=[L2Level(0.90, 10.0)],
        timestamp_ms=1700000001000,
        source="REST",
    )
    store.set_snapshot(older_rest)
    snap = store.get_book("tok-1")
    assert snap is not None
    assert snap.source == "WS"
    assert snap.best_bid == pytest.approx(0.45)
    assert snap.best_ask == pytest.approx(0.48)

    # Newer REST snapshot (timestamp_ms=1700000003000 > 1700000002000) DOES update
    newer_rest = OrderBookSnapshot(
        token_id="tok-1",
        bids=[L2Level(0.46, 50.0)],
        asks=[L2Level(0.49, 50.0)],
        timestamp_ms=1700000003000,
        source="REST",
    )
    store.set_snapshot(newer_rest)
    snap2 = store.get_book("tok-1")
    assert snap2 is not None
    assert snap2.best_bid == pytest.approx(0.46)


def test_local_orderbook_store_price_change_prunes_against_best_bid_ask() -> None:
    store = LocalOrderBookStore()
    store.apply_book_event(
        {
            "asset_id": "tok-1",
            "bids": [{"price": "0.48", "size": "20"}, {"price": "0.45", "size": "50"}],
            "asks": [{"price": "0.50", "size": "20"}, {"price": "0.53", "size": "50"}],
            "timestamp": 1000,
        }
    )

    # Modern price_change reporting best_bid=0.45 and best_ask=0.53 prunes ghost 0.48 bid & 0.50 ask
    store.apply_price_change(
        {
            "timestamp": 2000,
            "price_changes": [
                {
                    "asset_id": "tok-1",
                    "price": "0.45",
                    "size": "60",
                    "side": "BUY",
                    "best_bid": "0.45",
                    "best_ask": "0.53",
                }
            ],
        }
    )
    snap = store.get_book("tok-1")
    assert snap is not None
    assert snap.best_bid == pytest.approx(0.45)
    assert snap.best_bid_size == pytest.approx(60.0)
    assert snap.best_ask == pytest.approx(0.53)
    assert all(lv.price <= 0.45 + 1e-9 for lv in snap.bids)
    assert all(lv.price >= 0.53 - 1e-9 for lv in snap.asks)


def test_local_orderbook_store_best_bid_ask_clears_side_on_zero() -> None:
    store = LocalOrderBookStore()
    store.apply_book_event(
        {
            "asset_id": "tok-1",
            "bids": [{"price": "0.45", "size": "30"}],
            "asks": [{"price": "0.55", "size": "30"}],
            "timestamp": 1000,
        }
    )

    store.apply_best_bid_ask({"asset_id": "tok-1", "best_bid": "0", "best_ask": "0.55", "timestamp": 2000})
    snap1 = store.get_book("tok-1")
    assert snap1 is not None
    assert snap1.bids == []
    assert snap1.best_ask == pytest.approx(0.55)

    store.apply_best_bid_ask({"asset_id": "tok-1", "best_ask": "0", "timestamp": 3000})
    snap2 = store.get_book("tok-1")
    assert snap2 is not None
    assert snap2.bids == []
    assert snap2.asks == []


def test_local_orderbook_store_tick_size_change_and_retain_tokens() -> None:
    store = LocalOrderBookStore()
    store.set_snapshot(
        OrderBookSnapshot("tok-keep", bids=[L2Level(0.40, 10.0)], asks=[L2Level(0.42, 10.0)], timestamp_ms=1000, tick_size=0.01)
    )
    store.set_snapshot(
        OrderBookSnapshot("tok-drop", bids=[L2Level(0.20, 10.0)], asks=[L2Level(0.22, 10.0)], timestamp_ms=1000)
    )

    worker = ClobWebSocketWorker(store)
    worker._dispatch_message('{"event_type": "tick_size_change", "asset_id": "tok-keep", "new_tick_size": "0.001", "timestamp": 2000}')
    kept = store.get_book("tok-keep")
    assert kept is not None
    assert kept.tick_size == pytest.approx(0.001)

    evicted = store.retain_tokens({"tok-keep"})
    assert evicted == 1
    assert store.get_book("tok-keep") is not None
    assert store.get_book("tok-drop") is None


# ----------------------------------------------------------------------
# Gamma client date & bucket bounds parsing
# ----------------------------------------------------------------------
def test_gamma_parse_target_date_rejects_month_year_without_day() -> None:
    # MUST return None (NOT 2027-01-20 from "January 2027"!)
    ev_monthly = {
        "slug": "highest-temperature-in-london-in-january-2027",
        "title": "Highest temperature in London in January 2027?",
        "endDate": "2027-01-31T23:59:59Z",
    }
    assert gamma_client.parse_target_date_from_event(ev_monthly) is None

    ev_valid = {
        "slug": "highest-temperature-in-london-on-january-3-2027",
        "title": "Highest temperature in London on January 3, 2027",
        "endDate": "2027-01-04T00:00:00Z",
    }
    parsed = gamma_client.parse_target_date_from_event(ev_valid)
    assert parsed is not None
    assert parsed.isoformat() == "2027-01-03"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("16°C or lower", (-math.inf, 16.0, "C")),
        ("<=14°C", (-math.inf, 14.0, "C")),
        ("≥18°C", (18.0, math.inf, "C")),
        ("Between 64°F and 65°F", (64.0, 65.0, "F")),
        ("16.5°C", (16.5, 16.5, "C")),
        ("16.5-17.5°C", (16.5, 17.5, "C")),
        ("Will the highest temp in London on Nov 29 be 16°C or below?", (-math.inf, 16.0, "C")),
        ("Highest temperature in London on Nov 29?", None),  # question fallback NEVER grabs day 29!
    ],
)
def test_gamma_parse_bucket_bounds(label: str, expected) -> None:
    res = gamma_client.parse_bucket_bounds(label)
    if expected is None:
        assert res is None
    else:
        assert res == expected


# ----------------------------------------------------------------------
# station_meta & resolve_ws_proxy tests
# ----------------------------------------------------------------------
def test_station_meta_corrected_and_added_airports() -> None:
    # 4 corrected airports
    assert station_meta.resolve_station("Houston")[3] is True
    assert station_meta.STATION_META_BY_CITY["houston"].icao == "KHOU"
    assert station_meta.STATION_META_BY_CITY["taipei"].icao == "RCSS"
    assert station_meta.STATION_META_BY_CITY["dallas"].icao == "KDAL"
    assert station_meta.STATION_META_BY_CITY["paris"].icao == "LFPB"

    # 7 added cities / airports
    for code in ("RKPK", "ZSQD", "ZHHH", "WMKK", "OEJN", "UUWW", "MPMG"):
        assert code in station_meta.STATION_META_BY_ICAO
        meta = station_meta.STATION_META_BY_ICAO[code]
        assert meta.iana_tz != ""
        assert meta.is_us is False


def test_resolve_ws_proxy_prefers_http_https_over_socks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"socks": "socks://127.0.0.1:7891", "https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"},
    )
    assert station_meta.resolve_ws_proxy() == "http://127.0.0.1:7890"

    # When only raw socks:// is present, normalizes to socks5h://
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"socks": "socks://127.0.0.1:7891"},
    )
    assert station_meta.resolve_ws_proxy() == "socks5h://127.0.0.1:7891"


# ----------------------------------------------------------------------
# clob_rest fetch_market_resolution safety
# ----------------------------------------------------------------------
def test_clob_rest_fetch_market_resolution_pending_when_closed_without_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Closed market with price=0.999 / 0.001 MUST NOT settle early without winner=True!
    monkeypatch.setattr(
        clob_rest,
        "http_get_json",
        lambda url, timeout=7.0: {
            "closed": True,
            "tokens": [
                {"outcome": "YES", "price": 0.999, "winner": False},
                {"outcome": "NO", "price": 0.001, "winner": False},
            ],
        },
    )
    res = clob_rest.fetch_market_resolution("cond-pending")
    assert res is not None
    assert res["closed"] is True
    assert res["winning_outcome"] is None
    assert res["pending_resolution"] is True

    # Explicit winner=True settles properly
    monkeypatch.setattr(
        clob_rest,
        "http_get_json",
        lambda url, timeout=7.0: {
            "closed": True,
            "tokens": [
                {"outcome": "YES", "price": 1.0, "winner": True},
                {"outcome": "NO", "price": 0.0, "winner": False},
            ],
        },
    )
    res_win = clob_rest.fetch_market_resolution("cond-won")
    assert res_win is not None
    assert res_win["winning_outcome"] == "YES"
    assert res_win["pending_resolution"] is False
