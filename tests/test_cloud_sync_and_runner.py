"""Tests for GitHub Cloud Shadow runner, Data API v2 replay, snapshot hot-reload, and UI wiring."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from polyweather.cloud import runner as cloud_runner
from polyweather.cloud import sync_client
from polyweather.config import ENGINE_MERGE_SANDBOX, ENGINE_WEATHER_MAKER, RiskConfig
from polyweather.core.models import (
    BucketData,
    L2Level,
    MetarSummary,
    OrderBookSnapshot,
    SignalCard,
    TradePrint,
    WeatherEventData,
)
from polyweather.core.orchestrator import TerminalOrchestrator
from polyweather.core.shadow_broker import ShadowBroker
from polyweather.data_feeds import clob_rest
from polyweather.storage.db import TerminalDB
from polyweather.storage.local_prefs import (
    LocalPrefs,
    load_local_prefs,
    parse_github_repo,
    save_local_prefs,
)
from polyweather.storage.vault import LocalVault


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


def test_parse_github_repo_and_local_prefs(tmp_path: Path) -> None:
    assert parse_github_repo("bianfu69-cell/polyweather-cloud") == "bianfu69-cell/polyweather-cloud"
    assert parse_github_repo("https://github.com/bianfu69-cell/polyweather-cloud") == "bianfu69-cell/polyweather-cloud"
    assert parse_github_repo("https://github.com/bianfu69-cell/polyweather-cloud.git/") == "bianfu69-cell/polyweather-cloud"
    assert parse_github_repo("git@github.com:bianfu69-cell/polyweather-cloud.git") == "bianfu69-cell/polyweather-cloud"
    assert parse_github_repo("not-a-repo") == ""
    assert parse_github_repo("../bad") == ""
    assert parse_github_repo("https://gitlab.com/a/b") == ""

    prefs_path = tmp_path / "local_prefs.json"
    p = LocalPrefs(
        cloud_sync_enabled=True,
        cloud_sync_repo="https://github.com/bianfu69-cell/polyweather-cloud.git",
        proxy_url="http://127.0.0.1:7890",
        cloud_sync_interval_sec=10,  # clamped to >= 30
    )
    save_local_prefs(p, prefs_path)
    loaded = load_local_prefs(prefs_path)
    assert loaded.cloud_sync_enabled is True
    assert loaded.cloud_sync_repo == "bianfu69-cell/polyweather-cloud"
    assert loaded.proxy_url == "http://127.0.0.1:7890"
    assert loaded.cloud_sync_interval_sec == 30

    # Corrupt file falls back cleanly
    prefs_path.write_text("{bad json", encoding="utf-8")
    fallback = load_local_prefs(prefs_path)
    assert fallback.cloud_sync_enabled is False


def test_db_export_and_live_hot_reload_and_rejects_corrupt(tmp_path: Path) -> None:
    src_db = TerminalDB(tmp_path / "src.db")
    dst_db = TerminalDB(tmp_path / "dst.db")
    try:
        src_db.set_cash_usd(77.5)
        src_db.mark_replayed_trades(["tx1", "tx2"])
        assert src_db.get_replayed_trade_keys(["tx1", "tx3"]) == {"tx1"}

        snap = src_db.export_snapshot(tmp_path / "exported.db")
        assert snap.exists()
        assert not Path(str(snap) + "-wal").exists()

        # Exported snapshot is standalone DELETE-mode SQLite
        chk_conn = sqlite3.connect(str(snap))
        assert chk_conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert chk_conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        chk_conn.close()

        # Hot reload into live open WAL connection on Windows
        dst_db.set_cash_usd(100.0)
        dst_db.replace_from_snapshot(snap)
        assert dst_db.get_cash_usd() == pytest.approx(77.5)
        assert dst_db.get_replayed_trade_keys(["tx1", "tx2"]) == {"tx1", "tx2"}

        # Corrupt file must raise and leave live DB untouched
        bad = tmp_path / "bad.db"
        bad.write_bytes(b"not a sqlite file")
        with pytest.raises((ValueError, sqlite3.DatabaseError)):
            dst_db.replace_from_snapshot(bad)
        assert dst_db.get_cash_usd() == pytest.approx(77.5)
    finally:
        src_db.close()
        dst_db.close()


def test_broker_replay_mode_window_complement_and_fifo(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "replay.db")
    try:
        cfg = RiskConfig()
        broker = ShadowBroker(db, cfg)
        created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        expires = created + dt.timedelta(minutes=30)

        def _insert_order(oid: str, tok: str, comp: str, px: float, q_ahead: float, shares: float = 10.0) -> None:
            db.insert_order(
                {
                    "order_id": oid,
                    "created_at": created.isoformat(timespec="seconds"),
                    "updated_at": created.isoformat(timespec="seconds"),
                    "engine": ENGINE_WEATHER_MAKER,
                    "mode": "SHADOW",
                    "order_type": "MAKER",
                    "event_slug": f"ev-{oid}",
                    "event_title": f"Ev {oid}",
                    "city": "TestCity",
                    "condition_id": f"cid-{oid}",
                    "market_id": f"mid-{oid}",
                    "bucket_label": "10C",
                    "token_id": tok,
                    "side": "YES",
                    "limit_price": px,
                    "shares": shares,
                    "queue_ahead_shares": q_ahead,
                    "queue_initial_shares": q_ahead,
                    "est_fee_usd": 0.0,
                    "reserved_usd": round(px * shares, 4),
                    "status": "OPEN_ORDER",
                    "fill_price": None,
                    "fill_fee_usd": 0.0,
                    "pair_group_id": "",
                    "p_model": 0.55,
                    "p_market": 0.45,
                    "reason_cn": "test",
                    "ttl_sec": 1800,
                    "expires_at": expires.isoformat(timespec="seconds"),
                    "complement_token_id": comp,
                    "tick_size": 0.01,
                    "entry_spread": 0.02,
                }
            )

        _insert_order("O1", "YES1", "NO1", 0.40, 20.0, 10.0)
        _insert_order("O2", "YES2", "NO2", 0.40, 50.0, 10.0)
        broker.reload_from_db()

        # Pre-created trade ignored (even though price pierces)
        pre_ts = int((created - dt.timedelta(minutes=5)).timestamp() * 1000)
        assert broker.on_trade_print(
            TradePrint(token_id="YES1", price=0.30, size=50.0, side="SELL", timestamp_ms=pre_ts),
            replay_mode=True,
        ) == []

        # Post-expires trade ignored (and MUST NOT expire the order inside replay!)
        post_ts = int((expires + dt.timedelta(minutes=5)).timestamp() * 1000)
        assert broker.on_trade_print(
            TradePrint(token_id="YES1", price=0.30, size=50.0, side="SELL", timestamp_ms=post_ts),
            replay_mode=True,
        ) == []
        assert {"O1", "O2"} == {o["order_id"] for o in db.get_orders(statuses=("OPEN_ORDER",), limit=10)}

        # In-window FIFO depletion fills O1 even though wall-clock now_dt > expires!
        mid_ts = int((created + dt.timedelta(minutes=10)).timestamp() * 1000)
        # First sell 15 shares -> queue goes 20 -> 5
        assert broker.on_trade_print(
            TradePrint(token_id="YES1", price=0.40, size=15.0, side="SELL", timestamp_ms=mid_ts),
            replay_mode=True,
        ) == []
        o1_mid = [o for o in db.get_orders(statuses=("OPEN_ORDER",), limit=10) if o["order_id"] == "O1"][0]
        assert o1_mid["queue_ahead_shares"] == pytest.approx(5.0)
        # Next sell 15 shares -> 5 - 15 = -10 <= -shares -> FILLED!
        fills_o1 = broker.on_trade_print(
            TradePrint(token_id="YES1", price=0.40, size=15.0, side="SELL", timestamp_ms=mid_ts + 1000),
            replay_mode=True,
        )
        assert len(fills_o1) == 1

        # Complement price-through fills O2 (NO traded at 0.65 > 1 - 0.40 = 0.60)
        fills_o2 = broker.on_trade_print(
            TradePrint(token_id="NO2", price=0.65, size=1.0, side="BUY", timestamp_ms=mid_ts + 2000),
            replay_mode=True,
        )
        assert len(fills_o2) == 1
        assert len(db.get_positions(statuses=("OPEN",), limit=10)) == 2
    finally:
        db.close()


def test_fetch_market_trades_v2_normalization_and_sorting(monkeypatch: pytest.MonkeyPatch) -> None:
    sample = {
        "data": [
            {
                "token_id": "T1",
                "condition_id": "0xabc",
                "side": "sell",
                "price": "0.42",
                "size": "12.5",
                "timestamp": 1798621266,
                "transaction_hash": "0xhash2",
            },
            {
                "token_id": "T1",
                "condition_id": "0xabc",
                "side": "BUY",
                "price": 0.45,
                "size": 8.0,
                "timestamp": 1798621200,
                "transaction_hash": "0xhash1",
            },
            {
                "token_id": "T1",
                "side": "BUY",
                "price": 0.0,  # invalid
                "size": 5.0,
                "timestamp": 1798621210,
            },
        ]
    }
    monkeypatch.setattr(clob_rest, "http_get_json", lambda url, timeout=12.0: sample)
    rows = clob_rest.fetch_market_trades_v2("0xabc", limit=50)
    assert len(rows) == 2
    assert rows[0]["timestamp_ms"] < rows[1]["timestamp_ms"]
    assert rows[0]["side"] == "BUY"
    assert rows[1]["side"] == "SELL"
    assert rows[0]["tx_key"].startswith("0xhash1:")


def test_sync_cloud_to_local_db_skip_update_and_sha_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud_src = TerminalDB(tmp_path / "cloud_src.db")
    local_db = TerminalDB(tmp_path / "local.db")
    prefs_path = tmp_path / "local_prefs.json"
    try:
        cloud_src.set_cash_usd(88.25)
        snap = cloud_src.export_snapshot(tmp_path / "snap.db")
        snap_sha = _sha256(snap)

        prefs = LocalPrefs(cloud_sync_enabled=True, cloud_sync_repo="bianfu69-cell/polyweather-cloud")
        status_payload = {
            "updated_at": "2026-12-30T12:00:00+00:00",
            "db_sha256": snap_sha,
            "summary": {"equity_usd": 88.25},
        }
        monkeypatch.setattr(sync_client, "fetch_cloud_status", lambda repo, tag="cloud-state", proxy_url="": (status_payload, ""))

        dl_calls = {"n": 0}

        def _fake_download(repo: str, dest: Path, *, expected_sha256: str = "", tag: str = "cloud-state", proxy_url: str = ""):
            dl_calls["n"] += 1
            if expected_sha256 == "deadbeef":
                return False, "SHA-256 校验失败", ""
            dest.write_bytes(snap.read_bytes())
            return True, "", snap_sha

        monkeypatch.setattr(sync_client, "download_cloud_db", _fake_download)

        ok, changed, _msg, _st = sync_client.sync_cloud_to_local_db(local_db, prefs, prefs_path=prefs_path)
        assert ok is True and changed is True and dl_calls["n"] == 1
        assert local_db.get_cash_usd() == pytest.approx(88.25)

        # Second call with same SHA skips download
        ok2, changed2, _msg2, _st2 = sync_client.sync_cloud_to_local_db(local_db, prefs, prefs_path=prefs_path)
        assert ok2 is True and changed2 is False and dl_calls["n"] == 1

        # Mismatch rejected
        bad_status = dict(status_payload, db_sha256="deadbeef")
        monkeypatch.setattr(sync_client, "fetch_cloud_status", lambda repo, tag="cloud-state", proxy_url="": (bad_status, ""))
        ok3, changed3, msg3, _st3 = sync_client.sync_cloud_to_local_db(local_db, prefs, prefs_path=prefs_path)
        assert ok3 is False and changed3 is False and "SHA-256" in msg3
    finally:
        cloud_src.close()
        local_db.close()


def test_run_cloud_cycle_end_to_end_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "work.db"
    out_dir = tmp_path / "out"

    # Seed DB with LIVE + Engine 3 enabled to verify cloud runner overrides safely
    seed = TerminalDB(db_file)
    bad_cfg = RiskConfig(trading_mode="LIVE", engine3_sandbox_enabled=True, e2_order_ttl_sec=600)
    seed.save_risk_config(bad_cfg)
    seed.close()

    ev = WeatherEventData(
        event_id="ev1",
        slug="highest-temperature-in-paris-on-december-31-2026",
        title="Highest temperature in Paris on December 31?",
        city="Paris",
        temp_mode="HIGH",
        target_date="2026-12-31",
        unit="C",
        icao="LFPB",
        is_metar_official=True,
        lat=48.97,
        lon=2.44,
        utc_offset_sec=3600,
        volume_24h=5000.0,
        end_date="2026-12-31",
        url="https://polymarket.com",
        tz_name="Europe/Paris",
        tz_resolved=True,
        buckets=[
            BucketData(
                market_id="m1",
                condition_id="0xcond1",
                question="Will the highest temperature in Paris be 10°C on December 31?",
                label="10°C",
                low=9.5,
                high=10.5,
                unit="C",
                yes_token_id="Y1",
                no_token_id="N1",
                order_min_size=5.0,
                fees_enabled=True,
                neg_risk=True,
                tick_size=0.01,
            )
        ],
    )
    book_y = OrderBookSnapshot(
        token_id="Y1",
        bids=[L2Level(0.30, 100.0)],
        asks=[L2Level(0.33, 100.0)],
        timestamp_ms=int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
        tick_size=0.01,
    )
    book_n = OrderBookSnapshot(
        token_id="N1",
        bids=[L2Level(0.67, 100.0)],
        asks=[L2Level(0.70, 100.0)],
        timestamp_ms=int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
        tick_size=0.01,
    )
    seen_cfgs: list[RiskConfig] = []

    def _fake_generate(events, books, cfg):
        seen_cfgs.append(cfg)
        return [
            SignalCard(
                signal_id="SIG-1",
                engine=ENGINE_WEATHER_MAKER,
                event_slug=ev.slug,
                event_title=ev.title,
                event_url=ev.url,
                city=ev.city,
                condition_id="0xcond1",
                market_id="m1",
                bucket_label="10°C",
                token_id="Y1",
                pair_token_id="",
                side="YES",
                order_type="MAKER",
                limit_price=0.31,
                target_shares=10.0,
                est_cost_usd=3.1,
                est_fee_usd=0.0,
                depth_usd=30.0,
                p_ens=0.45,
                p_market=0.315,
                p_cal=0.43,
                edge_pct=12.0,
                grade="A+",
                reason_cn="test",
                tick_size=0.01,
                complement_token_id="N1",
                entry_spread=0.03,
            )
        ]

    monkeypatch.setattr(cloud_runner, "fetch_active_weather_events", lambda limit=50, pages=2: [ev])
    monkeypatch.setattr(cloud_runner, "fetch_orderbooks_parallel", lambda toks, max_workers=20: {"Y1": book_y, "N1": book_n})
    monkeypatch.setattr(cloud_runner, "fetch_metar_batch", lambda icaos, hours=48: {"LFPB": []})
    monkeypatch.setattr(cloud_runner, "fetch_open_meteo_ensemble_batch", lambda coords, days=4: {})
    monkeypatch.setattr(cloud_runner, "fetch_open_meteo_hourly_batch", lambda coords: {})
    monkeypatch.setattr(cloud_runner, "generate_signals", _fake_generate)

    status = cloud_runner.run_cloud_cycle(db_file, out_dir, run_id="test-run-1")
    assert seen_cfgs
    assert seen_cfgs[0].trading_mode == "SHADOW"
    assert seen_cfgs[0].engine3_sandbox_enabled is False
    assert seen_cfgs[0].e2_order_ttl_sec >= 1800
    assert status["cycle_stats"]["orders_placed"] == 1
    assert (out_dir / "polyweather.db").exists()
    assert (out_dir / "cloud_status.json").exists()
    assert (out_dir / "CLOUD_SUMMARY.md").exists()
    assert status["db_sha256"] == _sha256(out_dir / "polyweather.db")


def test_cloud_package_has_zero_pyside6_import() -> None:
    root = Path(__file__).resolve().parent.parent
    code = (
        "import sys; sys.modules['PySide6']=None; sys.modules['PySide6.QtCore']=None; "
        "import polyweather.cloud.runner, polyweather.cloud.sync_client; print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    assert "OK" in proc.stdout


def test_orchestrator_cloud_sync_mode_suppresses_local_writes(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "orch.db")
    vault = LocalVault(tmp_path / "vault.enc")
    prefs_path = tmp_path / "local_prefs.json"
    save_local_prefs(
        LocalPrefs(
            cloud_sync_enabled=True,
            cloud_sync_repo="bianfu69-cell/polyweather-cloud",
            proxy_url="http://127.0.0.1:7890",
        ),
        prefs_path,
    )
    orch = TerminalOrchestrator(db, vault, local_prefs_path=prefs_path)
    try:
        assert orch.is_cloud_sync_active() is True
        assert orch.cfg.proxy_url == "http://127.0.0.1:7890"
        # WS trade prints are ignored in cloud sync mode
        orch._on_ws_trade_printed(TradePrint(token_id="T1", price=0.3, size=10.0, side="SELL"))
        assert db.get_action_log(limit=10) == []
        # Cancel invalidated orders is suppressed in cloud sync mode
        assert orch._cancel_invalidated_e2_orders([]) is None
    finally:
        db.close()


def test_p0_cloud_reset_and_unlock_kill_switch_and_gamma_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ks.db"
    out_dir = tmp_path / "out"
    seed = TerminalDB(db_file)
    seed.save_risk_config(RiskConfig(kill_switch_tripped=True, kill_switch_reason="daily CB"))
    seed.mark_replayed_trades(["old-tx"])
    seed.close()

    # Gamma outage must NOT crash cycle & kill switch must show in cloud_status.json
    def _boom_gamma(limit=50, pages=2):
        raise RuntimeError("Gamma 502 Bad Gateway")

    monkeypatch.setattr(cloud_runner, "fetch_active_weather_events", _boom_gamma)
    monkeypatch.setattr(cloud_runner, "fetch_orderbooks_parallel", lambda toks, max_workers=20: {})

    st1 = cloud_runner.run_cloud_cycle(db_file, out_dir, run_id="r1")
    assert st1["kill_switch_tripped"] is True
    assert "daily CB" in st1["kill_switch_reason"]
    assert any("Gamma err" in w for w in st1["cycle_stats"]["warnings"])
    assert "KILL SWITCH TRIPPED" in (out_dir / "CLOUD_SUMMARY.md").read_text(encoding="utf-8")

    # Unlock flag clears kill switch without wiping history
    st2 = cloud_runner.run_cloud_cycle(db_file, out_dir, run_id="r2", unlock_kill_switch=True)
    assert st2["kill_switch_tripped"] is False
    assert st2["kill_switch_reason"] == ""

    # Re-trip and verify reset_fresh_bankroll clears BOTH kill_switch_tripped AND replayed_trades
    d = TerminalDB(db_file)
    d.save_kill_switch_state(True, "second CB")
    d.close()
    st3 = cloud_runner.run_cloud_cycle(db_file, out_dir, run_id="r3", reset_fresh_bankroll=100.0)
    assert st3["kill_switch_tripped"] is False
    d2 = TerminalDB(db_file)
    try:
        assert d2.get_replayed_trade_keys(["old-tx"]) == set()
        assert d2.load_risk_config().kill_switch_tripped is False
    finally:
        d2.close()


def test_p0_cloud_replays_overdue_order_before_expiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "overdue.db"
    out_dir = tmp_path / "out"
    created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    expires = created + dt.timedelta(minutes=30)

    db = TerminalDB(db_file)
    db.insert_order(
        {
            "order_id": "O-EXP",
            "created_at": created.isoformat(timespec="seconds"),
            "updated_at": created.isoformat(timespec="seconds"),
            "engine": ENGINE_WEATHER_MAKER,
            "mode": "SHADOW",
            "order_type": "MAKER",
            "event_slug": "ev",
            "event_title": "Ev",
            "city": "Paris",
            "condition_id": "0xoverdue",
            "market_id": "m1",
            "bucket_label": "10C",
            "token_id": "Y-OV",
            "side": "YES",
            "limit_price": 0.40,
            "shares": 10.0,
            "queue_ahead_shares": 0.0,
            "queue_initial_shares": 0.0,
            "est_fee_usd": 0.0,
            "reserved_usd": 4.0,
            "status": "OPEN_ORDER",
            "fill_price": None,
            "fill_fee_usd": 0.0,
            "pair_group_id": "",
            "p_model": 0.55,
            "p_market": 0.45,
            "reason_cn": "test",
            "ttl_sec": 1800,
            "expires_at": expires.isoformat(timespec="seconds"),
            "complement_token_id": "N-OV",
            "tick_size": 0.01,
            "entry_spread": 0.02,
        }
    )
    db.set_cash_usd(96.0)
    db.close()

    in_window_ms = int((created + dt.timedelta(minutes=15)).timestamp() * 1000)
    monkeypatch.setattr(
        cloud_runner,
        "fetch_market_trades_v2",
        lambda cid, limit=500, max_pages=3, since_ms=0, raise_on_error=False: [
            {
                "tx_key": "tx-fill-1",
                "token_id": "Y-OV",
                "condition_id": cid,
                "side": "SELL",
                "price": 0.35,
                "size": 20.0,
                "timestamp_ms": in_window_ms,
                "tx_hash": "0x1",
            }
        ],
    )
    monkeypatch.setattr(cloud_runner, "fetch_active_weather_events", lambda limit=50, pages=2: [])
    monkeypatch.setattr(cloud_runner, "fetch_orderbooks_parallel", lambda toks, max_workers=20: {})

    st = cloud_runner.run_cloud_cycle(db_file, out_dir, run_id="replay-first")
    assert st["cycle_stats"]["replay_fills"] == 1
    chk = TerminalDB(db_file)
    try:
        pos = chk.get_positions(statuses=("OPEN",), limit=10)
        assert len(pos) == 1
        assert pos[0]["token_id"] == "Y-OV"
    finally:
        chk.close()


def test_p0_readonly_broker_utc_and_tx_depth_guard(tmp_path: Path) -> None:
    db = TerminalDB(tmp_path / "ro.db")
    try:
        valid_snap = db.export_snapshot(tmp_path / "valid_snap.db")
        # Active transaction must reject snapshot & replace
        with db.transaction():
            with pytest.raises(RuntimeError):
                db.export_snapshot(tmp_path / "bad_exp.db")
            with pytest.raises(RuntimeError):
                db.replace_from_snapshot(valid_snap)

        # Read-only broker must not mutate settings on get_account_summary()
        broker = ShadowBroker(db, RiskConfig())
        broker.set_read_only(True)
        _ = broker.get_account_summary()
        assert db.get_setting("shadow_cash_usd") is None
        assert db.get_setting("daily_start_equity") is None
        assert db.get_setting("shadow_peak_equity") is None
    finally:
        db.close()


def test_p1_sync_client_sha_required_and_should_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_db = TerminalDB(tmp_path / "local.db")
    cloud_src = TerminalDB(tmp_path / "src.db")
    try:
        local_db.set_cash_usd(100.0)
        cloud_src.set_cash_usd(55.0)
        snap = cloud_src.export_snapshot(tmp_path / "snap.db")
        snap_sha = _sha256(snap)

        prefs = LocalPrefs(cloud_sync_enabled=True, cloud_sync_repo="bianfu69-cell/polyweather-shadow")

        # Missing/invalid SHA must fail safely
        monkeypatch.setattr(
            sync_client,
            "fetch_cloud_status",
            lambda repo, tag="cloud-state", proxy_url="": ({"updated_at": "now", "db_sha256": "short"}, ""),
        )
        ok, changed, msg, _ = sync_client.sync_cloud_to_local_db(local_db, prefs, persist_prefs=False)
        assert ok is False and changed is False and "SHA-256" in msg

        # should_apply=False must NOT overwrite local DB
        monkeypatch.setattr(
            sync_client,
            "fetch_cloud_status",
            lambda repo, tag="cloud-state", proxy_url="": ({"updated_at": "now", "db_sha256": snap_sha}, ""),
        )
        monkeypatch.setattr(
            sync_client,
            "download_cloud_db",
            lambda repo, dest, **kw: (dest.write_bytes(snap.read_bytes()) or True, "", snap_sha),
        )
        ok2, changed2, _, _ = sync_client.sync_cloud_to_local_db(
            local_db, prefs, persist_prefs=False, should_apply=lambda: False
        )
        assert ok2 is True and changed2 is False
        assert local_db.get_cash_usd() == pytest.approx(100.0)
    finally:
        local_db.close()
        cloud_src.close()


def test_p0_orchestrator_live_exclusion_proxy_clear_and_readonly_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QApplication, QMessageBox
    from polyweather.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    db = TerminalDB(tmp_path / "ui_cloud.db")
    # Seed legacy DB with non-empty proxy_url
    db.save_risk_config(RiskConfig(proxy_url="http://127.0.0.1:9999"))
    vault = LocalVault(tmp_path / "vault.enc")
    prefs_path = tmp_path / "local_prefs.json"
    save_local_prefs(
        LocalPrefs(
            cloud_sync_enabled=True,
            cloud_sync_repo="bianfu69-cell/polyweather-shadow",
            proxy_url="",  # explicitly cleared locally!
        ),
        prefs_path,
    )
    orch = TerminalOrchestrator(db, vault, local_prefs_path=prefs_path)
    win = MainWindow(orchestrator=orch)
    try:
        # Cleared local proxy MUST NOT resurrect legacy DB proxy_url
        assert orch.cfg.proxy_url == ""

        # set_paused writes ZERO action_log rows in cloud sync mode
        orch.set_paused(True)
        assert db.get_action_log(limit=10) == []

        # RiskVault locks risk spinboxes while keeping proxy editable
        win.switch_view(4)
        assert win.risk_vault._sp_bankroll.isEnabled() is False
        assert win.risk_vault._btn_go_live.isEnabled() is False
        assert win.risk_vault._ed_proxy.isEnabled() is True

        # View 5 unlock MUST be blocked in cloud sync mode
        info_calls: list[str] = []
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: info_calls.append(str(a[2])) or QMessageBox.StandardButton.Ok)
        win._on_reset_kill_switch()
        assert info_calls and "unlock_kill_switch" in info_calls[0]

        # Mutual exclusion: cannot enable cloud sync while LIVE
        orch.set_cloud_sync_settings(False, "bianfu69-cell/polyweather-shadow")
        orch.cfg.trading_mode = "LIVE"
        ok, msg = orch.set_cloud_sync_settings(True, "bianfu69-cell/polyweather-shadow")
        assert ok is False and "LIVE" in msg
    finally:
        win.quit_application()
        app.processEvents()
        db.close()


def test_p0_future_not_blocked_at_48_58_and_expires_cap_and_metar_400_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polyweather.core.strategies import compute_e2_toxic_cutoff_utc, generate_signals
    from polyweather.data_feeds import gamma_client, metar_client

    # 1) :48-:58 MUST NOT block FUTURE events
    ev = WeatherEventData(
        event_id="ev-fut",
        slug="highest-temperature-in-paris-on-january-1-2027",
        title="Highest temperature in Paris on January 1?",
        city="Paris",
        temp_mode="HIGH",
        target_date="2027-01-01",
        unit="C",
        icao="LFPB",
        is_metar_official=True,
        lat=48.97,
        lon=2.44,
        utc_offset_sec=3600,
        volume_24h=8000.0,
        end_date="2027-01-01T00:00:00Z",
        url="https://polymarket.com",
        tz_name="Europe/Paris",
        tz_resolved=True,
        calibrated=True,
        healthy_models=3,
        ensemble_count=122,
        metar=MetarSummary(
            icao="LFPB",
            is_official=True,
            target_date="2027-01-01",
            local_now_str="2026-12-31 19:52",
            utc_offset_sec=3600,
            obs_count_today=0,
            day_status="FUTURE",
        ),
        buckets=[
            BucketData(
                market_id="m1",
                condition_id="0xc1",
                question="10C?",
                label="10°C",
                low=9.5,
                high=10.5,
                unit="C",
                yes_token_id="Y1",
                no_token_id="N1",
                order_min_size=5.0,
                fees_enabled=True,
                neg_risk=True,
                tick_size=0.01,
                p_ens=0.42,
                p_market=0.28,
                p_cal=0.38,
            )
        ],
    )
    now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    books = {
        "Y1": OrderBookSnapshot("Y1", bids=[L2Level(0.26, 100.0)], asks=[L2Level(0.30, 100.0)], timestamp_ms=now_ms, tick_size=0.01),
        "N1": OrderBookSnapshot("N1", bids=[L2Level(0.70, 100.0)], asks=[L2Level(0.74, 100.0)], timestamp_ms=now_ms, tick_size=0.01),
    }
    cfg = RiskConfig(engine1_enabled=False, engine2_enabled=True, engine3_sandbox_enabled=False)
    sigs = generate_signals([ev], books, cfg)
    assert len(sigs) == 1
    assert sigs[0].side == "YES"
    assert sigs[0].expires_cap_iso == compute_e2_toxic_cutoff_utc(ev)
    assert "2027-01-01T08:00:00+00:00" == sigs[0].expires_cap_iso  # 09:00 CET = 08:00 UTC

    # 2) New Year Dec 31 -> Jan 1 rollover parsing without explicit year
    d = gamma_client.parse_target_date_from_event(
        {"title": "Highest temperature in Paris on January 1?", "slug": "highest-temperature-in-paris-on-january-1", "endDate": "2027-01-01T23:59:59Z"}
    )
    assert d == dt.date(2027, 1, 1)

    # 3) AWC 400-row batch cap triggers recursive split
    calls: list[list[str]] = []

    def _fake_awc(url: str, timeout: float = 10.0):
        import urllib.parse

        ids_part = urllib.parse.unquote(url.split("ids=")[1].split("&")[0]).split(",")
        calls.append(ids_part)
        if len(ids_part) > 1:
            return [{"icaoId": ids_part[0], "rawOb": "METAR"} for _ in range(400)]
        return [{"icaoId": ids_part[0], "rawOb": f"METAR {ids_part[0]}"}]

    monkeypatch.setattr(metar_client, "http_get_json", _fake_awc)
    res = metar_client.fetch_metar_batch(["KLGA", "KORD", "KMIA"], hours=48)
    assert len(calls) >= 3  # split down to single stations
    assert all(res[ic] is not None and len(res[ic]) == 1 for ic in ("KLGA", "KORD", "KMIA"))


def test_p0_runner_failed_cids_skip_expire_and_closed_open_order_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "fail_cid.db"
    out_dir = tmp_path / "out"
    old_created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    old_exp = old_created + dt.timedelta(minutes=30)

    db = TerminalDB(db_file)
    for oid, cid, tok in (("O-FAIL", "0xfailed", "Y-F"), ("O-CLOSED", "0xclosed", "Y-C")):
        db.insert_order(
            {
                "order_id": oid,
                "created_at": old_created.isoformat(timespec="seconds"),
                "updated_at": old_created.isoformat(timespec="seconds"),
                "engine": ENGINE_WEATHER_MAKER,
                "mode": "SHADOW",
                "order_type": "MAKER",
                "event_slug": f"ev-{oid}",
                "event_title": f"Ev {oid}",
                "city": "Paris",
                "condition_id": cid,
                "market_id": f"m-{oid}",
                "bucket_label": "10C",
                "token_id": tok,
                "side": "YES",
                "limit_price": 0.40,
                "shares": 10.0,
                "queue_ahead_shares": 0.0,
                "queue_initial_shares": 0.0,
                "est_fee_usd": 0.0,
                "reserved_usd": 4.0,
                "status": "OPEN_ORDER",
                "fill_price": None,
                "fill_fee_usd": 0.0,
                "pair_group_id": "",
                "p_model": 0.55,
                "p_market": 0.45,
                "reason_cn": "test",
                "ttl_sec": 1800,
                "expires_at": old_exp.isoformat(timespec="seconds"),
                "complement_token_id": "",
                "tick_size": 0.01,
                "entry_spread": 0.02,
            }
        )
    db.set_cash_usd(92.0)
    db.close()

    def _fake_trades(cid, limit=500, max_pages=3, since_ms=0, raise_on_error=False):
        if cid == "0xfailed":
            raise RuntimeError("Data API 503")
        return []

    monkeypatch.setattr(cloud_runner, "fetch_market_trades_v2", _fake_trades)
    monkeypatch.setattr(
        cloud_runner,
        "fetch_market_resolution",
        lambda cid: {"closed": True, "winning_outcome": "NO"} if cid == "0xclosed" else None,
    )
    monkeypatch.setattr(cloud_runner, "fetch_active_weather_events", lambda limit=50, pages=6: [])
    monkeypatch.setattr(cloud_runner, "fetch_orderbooks_parallel", lambda toks, max_workers=20: {})

    st = cloud_runner.run_cloud_cycle(db_file, out_dir, run_id="fail-cid-test")
    assert any("trades fetch err" in w for w in st["cycle_stats"]["warnings"])

    chk = TerminalDB(db_file)
    try:
        o_fail = [o for o in chk.get_orders(limit=10) if o["order_id"] == "O-FAIL"][0]
        o_closed = [o for o in chk.get_orders(limit=10) if o["order_id"] == "O-CLOSED"][0]
        # O-FAIL MUST stay OPEN_ORDER so next run can replay its trades!
        assert o_fail["status"] == "OPEN_ORDER"
        # O-CLOSED MUST be cancelled cleanly in Step 2!
        assert o_closed["status"] == "CANCELLED"
    finally:
        chk.close()


def test_p1_download_cloud_db_rejects_bad_header_and_preserves_existing_dst(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing_dst = tmp_path / "existing.db"
    existing_dst.write_bytes(b"KEEP-ME-INTACT")

    class _FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def iter_bytes(self, chunk_size=65536):
            yield b"NOT-SQLITE-HEADER" * 20
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class _FakeClient:
        def stream(self, method, url): return _FakeResp()
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(sync_client, "_make_client", lambda proxy_url="", timeout=60.0: _FakeClient())
    ok, err, _sha = sync_client.download_cloud_db("octocat/polyweather-cloud", existing_dst)
    assert ok is False and "SQLite" in err
    # Pre-existing dst MUST NOT be deleted on failed download!
    assert existing_dst.exists() and existing_dst.read_bytes() == b"KEEP-ME-INTACT"
