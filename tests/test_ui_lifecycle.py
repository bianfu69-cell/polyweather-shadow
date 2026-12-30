"""Headless Qt6 lifecycle and UI wiring regression tests."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QPushButton

from polyweather.config import ENGINE_MERGE_SANDBOX, ENGINE_WEATHER_MAKER, RiskConfig
from polyweather.core.models import GateStatus, L2Level, OrderBookSnapshot, SignalCard
from polyweather.core.orchestrator import TerminalOrchestrator
from polyweather.storage.db import TerminalDB
from polyweather.storage.vault import LocalVault
from polyweather.ui.main_window import MainWindow
from polyweather.ui.widgets.orders_ledger import OrdersLedgerWidget


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_orchestrator(tmp_path: Path) -> tuple[TerminalDB, LocalVault, TerminalOrchestrator]:
    db = TerminalDB(tmp_path / "ui_test.db")
    cfg = RiskConfig(minimize_to_tray=True, trading_mode="SHADOW")
    db.save_risk_config(cfg)
    vault = LocalVault(tmp_path / "ui_vault.enc")
    orch = TerminalOrchestrator(db, vault)
    return db, vault, orch


def test_main_window_quit_application_cleanly_exits_event_loop(tmp_path: Path) -> None:
    app = _get_qapp()
    db, _vault, orch = _make_orchestrator(tmp_path)
    win = MainWindow(orch)
    win.show()

    QTimer.singleShot(40, win.quit_application)
    rc = app.exec()

    assert rc == 0
    assert win._quitting is True
    win.close()
    db.close()


def test_orders_ledger_merge_button_emits_condition_id_not_pos_id(tmp_path: Path) -> None:
    _get_qapp()
    db = TerminalDB(tmp_path / "ledger.db")
    for side, tok, pid in (("YES", "tok-y", "POS-UNIQUE-YES"), ("NO", "tok-n", "POS-UNIQUE-NO")):
        db.insert_position(
            {
                "pos_id": pid,
                "opened_at": "2026-12-29T10:00:00+00:00",
                "closed_at": "",
                "engine": ENGINE_MERGE_SANDBOX,
                "mode": "SHADOW",
                "event_slug": "evt-merge",
                "event_title": "London High",
                "city": "London",
                "condition_id": "cond-merge-123",
                "market_id": "mkt-1",
                "bucket_label": "16°C",
                "token_id": tok,
                "side": side,
                "shares": 5.0,
                "entry_price": 0.45,
                "entry_fee_usd": 0.0,
                "cost_usd": 2.25,
                "current_price": 0.46,
                "status": "OPEN",
                "payout_usd": 0.0,
                "exit_fee_usd": 0.0,
                "pnl_usd": 0.0,
                "pair_group_id": "PAIR-1",
                "p_model": 1.0,
                "p_market": 0.45,
                "note_cn": "",
            }
        )

    widget = OrdersLedgerWidget()
    emitted: list[str] = []
    widget.manual_merge_requested.connect(emitted.append)
    widget._tabs.setCurrentIndex(1)
    widget.refresh_from_db(db)

    action_col = widget._pos_table.columnCount() - 1
    cell_w = widget._pos_table.cellWidget(0, action_col)
    assert cell_w is not None
    merge_btns = [b for b in cell_w.findChildren(QPushButton) if b.text() == "合并"]
    assert len(merge_btns) == 1
    assert merge_btns[0].isEnabled() is True
    merge_btns[0].click()

    assert emitted == ["cond-merge-123"]
    db.close()


def test_live_desk_shadow_button_in_live_mode_routes_only_to_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _get_qapp()
    db, _vault, orch = _make_orchestrator(tmp_path)
    orch.cfg.trading_mode = "LIVE"
    db.save_risk_config(orch.cfg)

    sig = SignalCard(
        signal_id="e2:cond-ui:YES",
        engine=ENGINE_WEATHER_MAKER,
        event_slug="london-high",
        event_title="London High",
        event_url="https://polymarket.com/event/london-high",
        city="London",
        condition_id="cond-ui",
        market_id="mkt-ui",
        bucket_label="16°C",
        token_id="tok-ui-y",
        pair_token_id="",
        side="YES",
        order_type="MAKER",
        limit_price=0.40,
        target_shares=6.0,
        est_cost_usd=2.40,
        est_fee_usd=0.0,
        depth_usd=50.0,
        p_ens=0.55,
        p_market=0.40,
        p_cal=0.50,
        edge_pct=10.0,
        grade="A+",
        reason_cn="test ui shadow isolation",
    )
    import time as _t
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    orch.book_store.set_snapshot(
        OrderBookSnapshot("tok-ui-y", bids=[L2Level(0.39, 50.0)], asks=[L2Level(0.45, 50.0)], timestamp_ms=int(_t.time() * 1000))
    )
    with orch._state_lock:
        orch._signals = [sig]

    live_spy = MagicMock(return_value=(True, "should not be called"))
    monkeypatch.setattr(orch.live_adapter, "place_live_order", live_spy)
    shadow_spy = MagicMock(wraps=orch.broker.place_signal)
    monkeypatch.setattr(orch.broker, "place_signal", shadow_spy)

    win = MainWindow(orch)
    win.live_desk.update_signals([sig])
    win.live_desk._btn_shadow.click()

    assert shadow_spy.call_count == 1
    assert live_spy.call_count == 0
    win._quitting = True
    win.close()
    db.close()


def test_topbar_and_tray_pause_stay_synced_and_gate_update_preserves_spinbox_edits(
    tmp_path: Path,
) -> None:
    _get_qapp()
    db, _vault, orch = _make_orchestrator(tmp_path)
    win = MainWindow(orch)

    # 1) TopBar pause button <-> tray pause action stay synced
    assert win._is_paused is False
    assert win.top_bar._btn_pause.isChecked() is False
    assert win._act_pause.text() == "暂停扫描"

    win.top_bar._btn_pause.click()
    assert win._is_paused is True
    assert win.top_bar._btn_pause.isChecked() is True
    assert win.top_bar._btn_pause.text() == "继续"
    assert win._act_pause.text() == "继续扫描"

    win._act_pause.trigger()
    assert win._is_paused is False
    assert win.top_bar._btn_pause.isChecked() is False
    assert win.top_bar._btn_pause.text() == "暂停"
    assert win._act_pause.text() == "暂停扫描"

    # 2) RiskVault.update_gate_status MUST NOT clobber unsaved spinbox edits
    win.switch_view(4)  # Risk & Vault view
    win.risk_vault._sp_max_usd.setValue(9.75)
    win.risk_vault._sp_city_cap.setValue(22.50)

    new_gate = GateStatus(
        settled_count=12,
        settled_target=30,
        settled_ok=False,
        net_pnl_usd=4.20,
        net_pnl_ok=True,
        engine2_bss_pct=5.5,
        engine2_bss_samples=12,
        bss_ok=False,
        max_drawdown_pct=1.2,
        max_drawdown_limit_pct=12.0,
        drawdown_ok=True,
    )
    win._on_gate_updated(new_gate)

    assert win.risk_vault._sp_max_usd.value() == pytest.approx(9.75, abs=1e-4)
    assert win.risk_vault._sp_city_cap.value() == pytest.approx(22.50, abs=1e-4)

    win._quitting = True
    win.close()
    db.close()
