"""Main desktop window assembling TopBar, Navigation Rail, 5 Views, Tray Icon & timers."""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QGuiApplication, QHideEvent, QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from polyweather.config import ENGINE_MERGE_SANDBOX, STALE_BOOK_MAX_AGE_SEC
from polyweather.core.models import GateStatus, SignalCard
from polyweather.core.orchestrator import TerminalOrchestrator
from polyweather.storage.db import TerminalDB
from polyweather.storage.vault import LocalVault
from polyweather.ui.theme import (
    BG_CARD,
    BG_ELEVATED,
    BG_ROOT,
    BORDER,
    CYAN,
    RED,
    TEXT_MUTED,
    TEXT_PRIMARY,
    build_app_icon,
)
from polyweather.ui.widgets.live_desk import LiveDeskWidget
from polyweather.ui.widgets.orders_ledger import OrdersLedgerWidget
from polyweather.ui.widgets.risk_vault import RiskVaultWidget
from polyweather.ui.widgets.strategy_mindmap import StrategyMindmapWidget
from polyweather.ui.widgets.top_bar import TopBarWidget
from polyweather.ui.widgets.verification_gate import VerificationGateWidget


class MainWindow(QMainWindow):
    """PolyWeather Terminal primary institutional Qt main window."""

    _fallback_live_done = Signal(bool, str)

    NAV_ITEMS = [
        ("◈", "实时看盘"),
        ("▤", "委托与账本"),
        ("⬡", "策略思维导图"),
        ("◎", "验真与门禁"),
        ("⛨", "风控与保险箱"),
    ]

    def __init__(
        self,
        orchestrator: TerminalOrchestrator | None = None,
        ipc_server=None,  # noqa: ANN001
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._owns_db = False
        if orchestrator is None:
            db = TerminalDB()
            vault = LocalVault()
            self.orchestrator = TerminalOrchestrator(db, vault)
            self._owns_db = True
        else:
            self.orchestrator = orchestrator
        self._ipc_server = ipc_server
        self._quitting = False
        self._tray_hint_shown = False
        self._is_paused = False
        self._last_summary: dict = {}
        self._last_gate: GateStatus | None = None
        self._hb_state: dict[str, tuple[str, str]] = {
            "ws": ("INIT", "连接中"),
            "metar": ("INIT", "待刷新"),
            "nwp": ("INIT", "待刷新"),
        }

        self.setWindowTitle("PolyWeather 量化终端 — Polymarket 天气实盘级桌面客户端")
        self.setWindowIcon(build_app_icon())
        self.setMinimumSize(960, 600)
        self._fit_to_screen()

        self._build_ui()
        self._setup_tray()
        self._connect_signals()
        self._init_data_state()

        # Lightweight 2-second UI refresh timer for visible ledger / gate tabs
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(2000)
        self._refresh_timer.timeout.connect(self._on_periodic_refresh)
        self._refresh_timer.start()

    def _fit_to_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.resize(1360, 840)
            return
        avail = screen.availableGeometry()
        w = min(1440, max(960, avail.width() - 24))
        h = min(900, max(600, avail.height() - 24))
        self.resize(w, h)
        x = avail.x() + max(0, (avail.width() - w) // 2)
        y = avail.y() + max(0, (avail.height() - h) // 2)
        self.move(x, y)

    def _build_ui(self) -> None:
        central = QWidget()
        central.setStyleSheet(f"background: {BG_ROOT};")
        self.setCentralWidget(central)

        root_v = QVBoxLayout(central)
        root_v.setContentsMargins(0, 0, 0, 0)
        root_v.setSpacing(0)

        # Top command bar
        self.top_bar = TopBarWidget()
        root_v.addWidget(self.top_bar)

        # Body: left nav rail + stacked views
        body_h = QHBoxLayout()
        body_h.setContentsMargins(0, 0, 0, 0)
        body_h.setSpacing(0)

        nav_rail = QFrame()
        nav_rail.setFixedWidth(152)
        nav_rail.setStyleSheet(
            f"background: #0D131F; border-right: 1px solid {BORDER};"
        )
        nl = QVBoxLayout(nav_rail)
        nl.setContentsMargins(8, 12, 8, 12)
        nl.setSpacing(5)

        nav_caption = QLabel("工作台导航")
        nav_caption.setStyleSheet(
            f"color: {TEXT_MUTED}; font-size: 10.5px; font-weight: 700; "
            "letter-spacing: 0.8px; padding: 0 6px 6px 6px; border: none;"
        )
        nl.addWidget(nav_caption)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self._nav_buttons: list[QPushButton] = []

        nav_btn_style = f"""
            QPushButton {{
                background: transparent;
                color: {TEXT_MUTED};
                border: none;
                border-left: 3px solid transparent;
                border-radius: 7px;
                text-align: left;
                padding: 9px 10px;
                font-size: 12.5px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background: {BG_ELEVATED};
                color: {TEXT_PRIMARY};
            }}
            QPushButton:checked {{
                background: rgba(6, 182, 212, 0.14);
                color: {CYAN};
                border-left: 3px solid {CYAN};
            }}
        """

        for idx, (glyph, label) in enumerate(self.NAV_ITEMS):
            btn = QPushButton(f" {glyph}  {label}")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(nav_btn_style)
            self._nav_group.addButton(btn, idx)
            self._nav_buttons.append(btn)
            nl.addWidget(btn)
        self._nav_group.idClicked.connect(self.switch_view)

        nl.addStretch(1)

        footer = QFrame()
        footer.setStyleSheet(
            f"background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 8px;"
        )
        fl = QVBoxLayout(footer)
        fl.setContentsMargins(9, 8, 9, 8)
        fl.setSpacing(3)
        self._nav_mode_lbl = QLabel("● SHADOW 影子盘")
        self._nav_mode_lbl.setStyleSheet(f"color: {CYAN}; font-size: 10.5px; font-weight: 700; border: none;")
        ver_lbl = QLabel("PolyWeather v2.0\nCloud Sync + DPAPI")
        ver_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 9.5px; border: none;")
        fl.addWidget(self._nav_mode_lbl)
        fl.addWidget(ver_lbl)
        nl.addWidget(footer)

        body_h.addWidget(nav_rail)

        # Views stack
        self.stack = QStackedWidget()
        self.live_desk = LiveDeskWidget()
        self.orders_ledger = OrdersLedgerWidget()
        self.strategy_mindmap = StrategyMindmapWidget()
        self.verification_gate = VerificationGateWidget()
        self.risk_vault = RiskVaultWidget()

        self.stack.addWidget(self.live_desk)            # 0
        self.stack.addWidget(self.orders_ledger)        # 1
        self.stack.addWidget(self.strategy_mindmap)     # 2
        self.stack.addWidget(self.verification_gate)    # 3
        self.stack.addWidget(self.risk_vault)           # 4

        body_h.addWidget(self.stack, 1)
        root_v.addLayout(body_h, 1)

        # Bottom thin status bar
        sb = QStatusBar()
        sb.setStyleSheet(
            f"QStatusBar {{ background: #090D16; color: {TEXT_MUTED}; border-top: 1px solid {BORDER}; "
            "font-size: 11.5px; padding: 2px 10px; }}"
            f"QStatusBar::item {{ border: none; }}"
        )
        self._sb_mode_pill = QLabel("SHADOW 模式 · 零真钱风险")
        self._sb_mode_pill.setStyleSheet(f"color: {CYAN}; font-size: 11px; font-weight: 700; padding-right: 10px;")
        sb.addPermanentWidget(self._sb_mode_pill)
        sb.showMessage("就绪 · 正在初始化公共气象与盘口行情流…")
        self.setStatusBar(sb)

        self._nav_buttons[0].setChecked(True)

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(build_app_icon(), self)
        self._tray.setToolTip("PolyWeather 量化终端")

        menu = QMenu()
        menu.setStyleSheet(
            f"QMenu {{ background: {BG_CARD}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 20px; border-radius: 4px; }}"
            f"QMenu::item:selected {{ background: {BG_ELEVATED}; color: {CYAN}; }}"
        )
        act_open = QAction("打开主界面", self)
        act_open.triggered.connect(self._restore_from_tray)

        self._act_pause = QAction("暂停扫描", self)
        self._act_pause.triggered.connect(self._toggle_pause_from_tray)

        act_kill = QAction("⛔ 一键急停", self)
        act_kill.triggered.connect(self._on_kill_switch_clicked)

        act_quit = QAction("彻底退出", self)
        act_quit.triggered.connect(self.quit_application)

        menu.addAction(act_open)
        menu.addAction(self._act_pause)
        menu.addSeparator()
        menu.addAction(act_kill)
        menu.addSeparator()
        menu.addAction(act_quit)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray.show()

    def _connect_signals(self) -> None:
        orch = self.orchestrator

        # TopBar -> Orchestrator
        self.top_bar.pause_toggled.connect(self._on_pause_toggled)
        self.top_bar.refresh_clicked.connect(orch.refresh_now)
        self.top_bar.kill_switch_clicked.connect(self._on_kill_switch_clicked)
        if hasattr(self.top_bar, "cloud_sync_clicked"):
            self.top_bar.cloud_sync_clicked.connect(self._on_cloud_sync_clicked)

        # LiveDesk -> Orchestrator
        self.live_desk.place_shadow_requested.connect(self._on_place_shadow_manual)
        self.live_desk.place_live_requested.connect(self._on_place_live_manual)

        # OrdersLedger -> Orchestrator
        self.orders_ledger.cancel_order_requested.connect(self._on_cancel_order)
        self.orders_ledger.manual_merge_requested.connect(self._on_manual_merge)
        self.orders_ledger.manual_close_requested.connect(self._on_manual_close)

        # RiskVault -> Orchestrator
        self.risk_vault.config_saved.connect(self._on_config_saved)
        self.risk_vault.reset_shadow_requested.connect(self._on_reset_shadow)
        self.risk_vault.vault_changed.connect(self._on_vault_changed)
        self.risk_vault.kill_reset_requested.connect(self._on_reset_kill_switch)
        if hasattr(self.risk_vault, "cloud_sync_saved"):
            self.risk_vault.cloud_sync_saved.connect(self._on_cloud_sync_saved)
        if hasattr(self.risk_vault, "cloud_sync_now_requested"):
            self.risk_vault.cloud_sync_now_requested.connect(self._on_cloud_sync_now)

        # Orchestrator -> UI (bound methods only)
        orch.events_updated.connect(self._on_events_updated)
        orch.signals_updated.connect(self.live_desk.update_signals)
        orch.book_tick.connect(self._on_book_tick)
        if hasattr(orch, "ws_worker") and hasattr(orch.ws_worker, "trade_printed"):
            orch.ws_worker.trade_printed.connect(self.live_desk.on_trade_print)

        if hasattr(orch, "heartbeat_updated"):
            orch.heartbeat_updated.connect(self.top_bar.update_heartbeats)
        else:
            orch.ws_status.connect(self._on_ws_status)

        if hasattr(orch, "live_order_result"):
            orch.live_order_result.connect(self._on_live_order_result)
        self._fallback_live_done.connect(self._on_live_order_result)
        if hasattr(orch, "cloud_sync_status"):
            orch.cloud_sync_status.connect(self._on_cloud_sync_status)

        orch.account_updated.connect(self._on_account_updated)
        orch.gate_updated.connect(self._on_gate_updated)
        orch.log_updated.connect(self._on_log_updated)
        orch.equity_updated.connect(self._on_equity_updated)
        orch.notification.connect(self._on_toast_requested)
        orch.feed_status.connect(self._on_feed_status)

    def _init_data_state(self) -> None:
        orch = self.orchestrator
        self._last_summary = orch.get_account_summary() or {}
        self._last_gate = orch.get_gate_status()
        self.top_bar.update_account(self._last_summary, orch.cfg)
        self.top_bar.update_heartbeats(self._hb_state)
        self._update_mode_indicators()
        self.risk_vault.load_state(
            orch.cfg,
            orch.vault,
            self._last_gate,
            orch.live_adapter,
        )
        self._apply_cloud_readonly_state()
        if hasattr(orch, "get_local_prefs") and hasattr(self.risk_vault, "load_cloud_state"):
            prefs = orch.get_local_prefs()
            self.risk_vault.load_cloud_state(prefs)
            active = orch.is_cloud_sync_active()
            self.top_bar.update_cloud_sync(
                "OK" if (active and prefs.last_synced_at) else ("SYNCING" if active else "OFF"),
                f"仓库 {prefs.cloud_sync_repo}" if active else "本地独立模式",
                enabled=active,
            )
        self.orders_ledger.refresh_from_db(orch.db, orch.book_store)
        if self._last_gate is not None:
            self.verification_gate.refresh(orch.db, self._last_summary, self._last_gate)

    def _is_cloud_ro(self) -> bool:
        orch = self.orchestrator
        return bool(hasattr(orch, "is_cloud_sync_active") and orch.is_cloud_sync_active())

    def _apply_cloud_readonly_state(self, active: bool | None = None) -> None:
        ro = self._is_cloud_ro() if active is None else bool(active)
        self.live_desk.set_cloud_readonly_mode(ro)
        self.orders_ledger.set_cloud_readonly_mode(ro)
        self.top_bar.set_cloud_readonly_mode(ro)
        self.risk_vault.set_cloud_readonly_mode(ro)
        self._act_pause.setEnabled(not ro)
        if ro:
            self._act_pause.setText("云端托管扫描中")
        else:
            self._act_pause.setText("继续扫描" if self._is_paused else "暂停扫描")

    def _guard_cloud_readonly(self, action_name: str) -> bool:
        if not self._is_cloud_ro():
            return False
        extra = (
            "\n\n如需解除云端急停，请前往 GitHub 仓库 Actions -> PolyWeather Cloud Shadow -> Run workflow 勾选 unlock_kill_switch。"
            if "急停" in action_name
            else "\n\n如需改由本地直接操作，请前往【风控与保险箱】关闭云端同步开关。"
        )
        QMessageBox.information(
            self,
            "云端统一账本只读保护",
            f"当前已启用 GitHub 云端统一账本模式，由云端唯一负责写账本以防止双写冲突。\n"
            f"本地暂不执行「{action_name}」。{extra}",
        )
        return True

    def _on_cloud_sync_clicked(self) -> None:
        if self._is_cloud_ro():
            self.orchestrator.sync_from_cloud_now(force=True)
            self.statusBar().showMessage("正在手动同步 GitHub 云端统一账本…", 5000)
        else:
            self.switch_view(4)
            self.statusBar().showMessage("请在【风控与保险箱】右下角绑定 GitHub 云端统一账本。", 6000)

    def _on_cloud_sync_saved(self, enabled: bool, repo: str) -> None:
        if enabled and self.orchestrator.cfg.trading_mode == "LIVE":
            msg = "当前处于 LIVE 实盘模式，请先切回 SHADOW 影子模式再开启云端同步"
            QMessageBox.warning(self, "云端同步配置无效", msg)
            self.risk_vault.update_cloud_status("ERR", msg)
            if hasattr(self.orchestrator, "get_local_prefs"):
                self.risk_vault.load_cloud_state(self.orchestrator.get_local_prefs())
            return

        if enabled and not self._is_cloud_ro():
            ans = QMessageBox.question(
                self,
                "确认启用云端统一账本",
                "启用 GitHub 云端统一账本模式后，当前本地账本将自动备份至 data/backups/，"
                "并从 GitHub Release 拉取最新云端账本。\n\n"
                "同时本地将进入只读看盘模式，风控参数与策略开关由云端统一托管（仅保留本机代理/托盘/通知）。\n"
                "确定要启用吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                if hasattr(self.orchestrator, "get_local_prefs"):
                    self.risk_vault.load_cloud_state(self.orchestrator.get_local_prefs())
                return

        ok, msg = self.orchestrator.set_cloud_sync_settings(enabled, repo)
        if not ok:
            QMessageBox.warning(self, "云端同步配置无效", msg)
            self.risk_vault.update_cloud_status("ERR", msg)
            return
        self.statusBar().showMessage(msg, 6000)
        self._update_mode_indicators()
        self._apply_cloud_readonly_state()
        if hasattr(self.orchestrator, "get_local_prefs"):
            self.risk_vault.load_cloud_state(self.orchestrator.get_local_prefs(), msg)

    def _on_cloud_sync_now(self) -> None:
        if not self._is_cloud_ro():
            QMessageBox.information(
                self,
                "未启用云端同步",
                "请先勾选【启用云端统一账本】并填入 GitHub 仓库后点击【保存设置】。",
            )
            return
        self.orchestrator.sync_from_cloud_now(force=True)

    def _on_cloud_sync_status(self, state: str, detail: str) -> None:
        active = self._is_cloud_ro()
        self.top_bar.update_cloud_sync(state, detail, enabled=active)
        self.risk_vault.update_cloud_status(state, detail)
        self._apply_cloud_readonly_state(active)
        self._update_mode_indicators()
        if (
            str(state or "").upper() == "OK"
            and "已更新" in str(detail or "")
            and self.stack.currentIndex() == 4
        ):
            self.risk_vault.load_state(
                self.orchestrator.cfg,
                self.orchestrator.vault,
                self._last_gate,
                self.orchestrator.live_adapter,
            )
            if hasattr(self.orchestrator, "get_local_prefs"):
                self.risk_vault.load_cloud_state(self.orchestrator.get_local_prefs(), detail)

    def _update_mode_indicators(self) -> None:
        cfg = self.orchestrator.cfg
        if cfg.kill_switch_tripped:
            self._nav_mode_lbl.setText("⛔ 急停已触发")
            self._nav_mode_lbl.setStyleSheet(f"color: {RED}; font-size: 10.5px; font-weight: 700; border: none;")
            self._sb_mode_pill.setText("KILL SWITCH 已锁 · 禁止开仓")
            self._sb_mode_pill.setStyleSheet(f"color: {RED}; font-size: 11px; font-weight: 700; padding-right: 10px;")
        elif cfg.trading_mode == "LIVE":
            self._nav_mode_lbl.setText("● LIVE 实盘交易")
            self._nav_mode_lbl.setStyleSheet(f"color: {RED}; font-size: 10.5px; font-weight: 700; border: none;")
            self._sb_mode_pill.setText("LIVE 实盘模式 · 真实资金运行中")
            self._sb_mode_pill.setStyleSheet(f"color: {RED}; font-size: 11px; font-weight: 700; padding-right: 10px;")
        elif self._is_cloud_ro():
            self._nav_mode_lbl.setText("☁ 云端统一账本")
            self._nav_mode_lbl.setStyleSheet(f"color: {CYAN}; font-size: 10.5px; font-weight: 700; border: none;")
            self._sb_mode_pill.setText("CLOUD SYNC · 云端记账 · 本地实时看盘")
            self._sb_mode_pill.setStyleSheet(f"color: {CYAN}; font-size: 11px; font-weight: 700; padding-right: 10px;")
        else:
            self._nav_mode_lbl.setText("● SHADOW 影子盘")
            self._nav_mode_lbl.setStyleSheet(f"color: {CYAN}; font-size: 10.5px; font-weight: 700; border: none;")
            self._sb_mode_pill.setText("SHADOW 模式 · 零真钱风险")
            self._sb_mode_pill.setStyleSheet(f"color: {CYAN}; font-size: 11px; font-weight: 700; padding-right: 10px;")

    def switch_view(self, index: int) -> None:
        if not (0 <= index < self.stack.count()):
            return
        self.stack.setCurrentIndex(index)
        if 0 <= index < len(self._nav_buttons):
            self._nav_buttons[index].setChecked(True)
        # Immediate refresh on switching to data-driven views
        if index == 1:
            self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)
        elif index == 3 and self._last_gate is not None:
            self.verification_gate.refresh(self.orchestrator.db, self._last_summary, self._last_gate)
        elif index == 4:
            self.risk_vault.load_state(
                self.orchestrator.cfg,
                self.orchestrator.vault,
                self._last_gate,
                self.orchestrator.live_adapter,
            )
            if hasattr(self.orchestrator, "get_local_prefs") and hasattr(self.risk_vault, "load_cloud_state"):
                self.risk_vault.load_cloud_state(self.orchestrator.get_local_prefs())
        self._apply_cloud_readonly_state()

    def _on_periodic_refresh(self) -> None:
        if not self.isVisible():
            return
        idx = self.stack.currentIndex()
        if idx == 1:
            self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)

    def _on_book_tick(self, token_id: str) -> None:
        self.live_desk.on_book_tick(token_id, self.orchestrator.book_store)

    def _on_feed_status(self, msg: str) -> None:
        self.statusBar().showMessage(msg, 8000)

    def _on_events_updated(self, events: list) -> None:
        self.live_desk.update_events(events, self.orchestrator.book_store)
        if not hasattr(self.orchestrator, "heartbeat_updated"):
            metar_cnt = sum(1 for e in events if getattr(e, "metar", None) is not None)
            nwp_cnt = sum(1 for e in events if getattr(e, "ensemble_count", 0) > 0)
            if not events:
                self._hb_state["metar"] = ("INIT", "暂无事件")
                self._hb_state["nwp"] = ("INIT", "暂无事件")
            else:
                self._hb_state["metar"] = (
                    "OK" if metar_cnt > 0 else "WARN",
                    f"{metar_cnt}/{len(events)} 站点",
                )
                self._hb_state["nwp"] = (
                    "OK" if nwp_cnt > 0 else "WARN",
                    f"{nwp_cnt}/{len(events)} 市场",
                )
            self.top_bar.update_heartbeats(self._hb_state)

    def _on_ws_status(self, ok: bool, detail: str) -> None:
        self._hb_state["ws"] = ("OK" if ok else "ERR", detail)
        self.top_bar.update_heartbeats(self._hb_state)

    def _on_account_updated(self, summary: dict) -> None:
        self._last_summary = summary or {}
        self.top_bar.update_account(self._last_summary, self.orchestrator.cfg)
        self._update_mode_indicators()

        idx = self.stack.currentIndex()
        if idx == 1:
            self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)
        elif idx == 3 and self._last_gate is not None:
            self.verification_gate.refresh(self.orchestrator.db, self._last_summary, self._last_gate)
        elif idx == 4:
            self.risk_vault.update_gate_status(
                self._last_gate,
                self.orchestrator.cfg.trading_mode,
                kill_tripped=self.orchestrator.cfg.kill_switch_tripped,
                kill_reason=self.orchestrator.cfg.kill_switch_reason,
            )

    def _on_gate_updated(self, gate: GateStatus) -> None:
        self._last_gate = gate
        idx = self.stack.currentIndex()
        if idx == 3:
            self.verification_gate.refresh(self.orchestrator.db, self._last_summary, gate)
        elif idx == 4:
            self.risk_vault.update_gate_status(
                gate,
                self.orchestrator.cfg.trading_mode,
                kill_tripped=self.orchestrator.cfg.kill_switch_tripped,
                kill_reason=self.orchestrator.cfg.kill_switch_reason,
            )

    def _on_log_updated(self) -> None:
        if self.stack.currentIndex() == 1:
            self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)

    def _on_equity_updated(self) -> None:
        if self.stack.currentIndex() == 3 and self._last_gate is not None:
            self.verification_gate.refresh(self.orchestrator.db, self._last_summary, self._last_gate)

    def _on_pause_toggled(self, paused: bool) -> None:
        self._is_paused = bool(paused)
        self._act_pause.setText("继续扫描" if self._is_paused else "暂停扫描")
        self.top_bar.set_paused(self._is_paused)
        self.orchestrator.set_paused(self._is_paused)

    def _toggle_pause_from_tray(self) -> None:
        self._on_pause_toggled(not self._is_paused)

    def _on_reset_kill_switch(self) -> None:
        if self._guard_cloud_readonly("解除急停"):
            return
        self.orchestrator.reset_kill_switch()
        self._update_mode_indicators()
        self.top_bar.update_account(self._last_summary, self.orchestrator.cfg)
        self.risk_vault.update_gate_status(
            self._last_gate,
            self.orchestrator.cfg.trading_mode,
            kill_tripped=self.orchestrator.cfg.kill_switch_tripped,
            kill_reason=self.orchestrator.cfg.kill_switch_reason,
        )
        self.statusBar().showMessage("全局急停锁已解除。", 5000)

    def _on_kill_switch_clicked(self) -> None:
        if self.orchestrator.cfg.trading_mode != "LIVE":
            if self._guard_cloud_readonly("触发/解除急停"):
                return
        if self.orchestrator.cfg.kill_switch_tripped:
            ans = QMessageBox.question(
                self,
                "解除急停锁",
                f"当前急停状态已激活（原因：{self.orchestrator.cfg.kill_switch_reason or '手动急停'}）。\n"
                "是否确认问题已排查并解除急停锁？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                self._on_reset_kill_switch()
            return

        ans = QMessageBox.warning(
            self,
            "⛔ 确认触发一键急停",
            "触发急停将立即停止开立新仓并撤销全部未成交挂单！\n确定要立即急停吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.orchestrator.trip_kill_switch("用户手动触发顶部一键急停")
            self._update_mode_indicators()
            self.top_bar.update_account(self._last_summary, self.orchestrator.cfg)
            self.risk_vault.update_gate_status(
                self._last_gate,
                self.orchestrator.cfg.trading_mode,
                kill_tripped=self.orchestrator.cfg.kill_switch_tripped,
                kill_reason=self.orchestrator.cfg.kill_switch_reason,
            )

    def _find_signal(self, signal_id: str) -> SignalCard | None:
        for s in self.orchestrator.get_signals():
            if s.signal_id == signal_id:
                return s
        return None

    def _on_place_shadow_manual(self, signal_id: str) -> None:
        if self._guard_cloud_readonly("手动影子下单"):
            return
        sig = self._find_signal(signal_id)
        if sig is None:
            self.statusBar().showMessage(f"未找到信号 {signal_id}（可能已过期刷新）", 5000)
            return
        orch = self.orchestrator
        if hasattr(orch, "execute_shadow_signal"):
            ok, msg = orch.execute_shadow_signal(sig)
        else:
            ok, msg = orch.broker.place_signal(sig, orch.book_store.get_all_books())
            if ok:
                orch.log_updated.emit()
        self.statusBar().showMessage(msg, 6000)
        if not ok:
            QMessageBox.information(self, "影子下单提示", msg)
        self.orders_ledger.refresh_from_db(orch.db, orch.book_store)

    def _on_place_live_manual(self, signal_id: str) -> None:
        if self._guard_cloud_readonly("实盘下单"):
            return
        orch = self.orchestrator
        if orch.cfg.trading_mode != "LIVE":
            QMessageBox.information(
                self,
                "当前为影子模式",
                "请先前往【风控与保险箱】完成实盘解锁确认后，再发起实盘委托。",
            )
            return
        if orch.cfg.kill_switch_tripped:
            QMessageBox.warning(
                self,
                "全局急停已锁定",
                f"当前处于急停状态（{orch.cfg.kill_switch_reason or '手动急停'}），禁止发送实盘委托。",
            )
            return
        sig = self._find_signal(signal_id)
        if sig is None:
            self.statusBar().showMessage(f"未找到信号 {signal_id}（可能已过期刷新）", 5000)
            return
        if sig.engine == ENGINE_MERGE_SANDBOX or sig.grade == "SANDBOX":
            QMessageBox.warning(self, "沙盒保护", "引擎三（双边 MERGE 沙盒）永久禁止发送实盘订单。")
            return

        # Fresh book & staleness check before user confirmation
        bk = orch.book_store.get_book(sig.token_id)
        if bk is None or (not bk.bids and not bk.asks):
            QMessageBox.warning(self, "盘口缺失", "当前合约暂无最新 L2 盘口快照，已取消实盘下单。")
            return
        if bk.timestamp_ms:
            now_ms = int(time.time() * 1000)
            ts_ms = bk.timestamp_ms if bk.timestamp_ms > 1e11 else bk.timestamp_ms * 1000
            age_sec = (now_ms - ts_ms) / 1000.0
            if age_sec > STALE_BOOK_MAX_AGE_SEC:
                QMessageBox.warning(
                    self,
                    "盘口数据过期",
                    f"该合约盘口快照已滞后 {age_sec:.0f}s（超过 {STALE_BOOK_MAX_AGE_SEC}s），请刷新后再试。",
                )
                return

        expected_price = float(sig.limit_price)
        if sig.order_type == "MAKER" and bk.best_ask is not None and expected_price >= bk.best_ask - 1e-9:
            QMessageBox.warning(
                self,
                "postOnly 价格越界",
                f"当前最新卖一价为 {bk.best_ask * 100:.1f}¢，限价 {expected_price * 100:.1f}¢ 将触发吃单拒单，请重新刷新信号。",
            )
            return

        fee_desc = "$0.00 (Maker 0%)" if sig.est_fee_usd <= 1e-6 else f"${sig.est_fee_usd:.4f} (Taker)"
        ans = QMessageBox.warning(
            self,
            "确认发送实盘委托",
            f"即将向 Polymarket 提交真实资金订单：\n"
            f"市场：{sig.city} · {sig.bucket_label} ({sig.side})\n"
            f"类型：{sig.order_type}\n"
            f"限价：{expected_price * 100:.1f}¢   份额：{sig.target_shares:.2f}\n"
            f"预计成本：${sig.est_cost_usd:.2f}   预估手续费：{fee_desc}\n\n"
            "请确认已核对盘口价格与真实资金风险。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return

        self.statusBar().showMessage("正在异步提交实盘委托，请稍候…", 6000)
        if hasattr(orch, "execute_live_signal"):
            orch.execute_live_signal(sig, expected_price)
        else:
            def _bg_live() -> None:
                try:
                    ok, msg = orch.live_adapter.place_live_order(sig, orch.cfg)
                except Exception as exc:
                    ok, msg = False, f"实盘下单异常: {exc}"
                self._fallback_live_done.emit(ok, msg)

            threading.Thread(target=_bg_live, name="pw-live-order", daemon=True).start()

    def _on_live_order_result(self, ok: bool, msg: str) -> None:
        self.statusBar().showMessage(msg, 7000)
        if ok:
            QMessageBox.information(self, "实盘委托结果", msg)
        else:
            QMessageBox.warning(self, "实盘委托失败", msg)
        self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)

    def _on_cancel_order(self, order_id: str) -> None:
        if self._guard_cloud_readonly("手动撤单"):
            return
        _ok, msg = self.orchestrator.cancel_order(order_id)
        self.statusBar().showMessage(msg, 5000)
        self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)

    def _on_manual_merge(self, condition_id: str) -> None:
        if self._guard_cloud_readonly("手动 MERGE"):
            return
        ok, msg = self.orchestrator.manual_merge_condition(condition_id)
        self.statusBar().showMessage(msg, 6000)
        if not ok:
            QMessageBox.warning(self, "MERGE 合并失败", msg)
        self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)

    def _on_manual_close(self, pos_id: str) -> None:
        if self._guard_cloud_readonly("手动平仓"):
            return
        ok, msg = self.orchestrator.manual_close_position(pos_id)
        self.statusBar().showMessage(msg, 6000)
        if not ok:
            QMessageBox.warning(self, "手动平仓失败", msg)
        self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)

    def _on_config_saved(self, cfg) -> None:  # noqa: ANN001
        self.orchestrator.update_config(cfg)
        self._update_mode_indicators()
        self.top_bar.update_account(self._last_summary, self.orchestrator.cfg)
        self.statusBar().showMessage("风控配置已更新并生效。", 5000)

    def _on_reset_shadow(self, bankroll: float) -> None:
        if self._guard_cloud_readonly("重置影子账本"):
            return
        self.orchestrator.reset_shadow_account(bankroll)
        self._last_summary = self.orchestrator.get_account_summary() or {}
        self._last_gate = self.orchestrator.get_gate_status()
        self.top_bar.update_account(self._last_summary, self.orchestrator.cfg)
        self._update_mode_indicators()
        self.orders_ledger.refresh_from_db(self.orchestrator.db, self.orchestrator.book_store)
        if self._last_gate is not None:
            self.verification_gate.refresh(self.orchestrator.db, self._last_summary, self._last_gate)
        self.statusBar().showMessage(f"影子模拟账本已重置（初始本金 ${bankroll:.2f}）。", 6000)

    def _on_vault_changed(self) -> None:
        adapter = self.orchestrator.live_adapter
        if adapter is not None and hasattr(adapter, "reload_credentials"):
            try:
                adapter.reload_credentials()
            except Exception:
                pass
        self.risk_vault.load_state(
            self.orchestrator.cfg,
            self.orchestrator.vault,
            self._last_gate,
            self.orchestrator.live_adapter,
        )

    def _on_toast_requested(self, title: str, message: str) -> None:
        if not self.orchestrator.cfg.desktop_notifications:
            return
        if self._tray.isVisible() and QSystemTrayIcon.supportsMessages():
            self._tray.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 4500)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def hideEvent(self, event: QHideEvent) -> None:
        self._refresh_timer.stop()
        self.top_bar.pause_timers()
        super().hideEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()
        self.top_bar.resume_timers()
        self._on_periodic_refresh()

    def quit_application(self) -> None:
        self._quitting = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if (
            not self._quitting
            and self.orchestrator.cfg.minimize_to_tray
            and self._tray.isVisible()
        ):
            event.ignore()
            self.hide()
            if not self._tray_hint_shown and QSystemTrayIcon.supportsMessages():
                self._tray_hint_shown = True
                self._tray.showMessage(
                    "PolyWeather 量化终端",
                    "已最小化到系统托盘，后台持续监测行情与结算。右键托盘图标可彻底退出。",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return

        self._quitting = True
        self._refresh_timer.stop()
        self.top_bar.pause_timers()
        if self._ipc_server is not None:
            try:
                self._ipc_server.close()
            except Exception:
                pass
        try:
            self.orchestrator.stop()
        except Exception:
            pass
        if self._owns_db:
            try:
                self.orchestrator.db.close()
            except Exception:
                pass
        if self._tray.isVisible():
            self._tray.hide()
        event.accept()
        QApplication.quit()
