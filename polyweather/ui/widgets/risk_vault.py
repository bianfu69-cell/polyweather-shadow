"""Risk configuration, Windows DPAPI encrypted local vault, and 2-step Live unlock UI."""

from __future__ import annotations

import re
import threading
from dataclasses import replace

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from polyweather.config import RiskConfig
from polyweather.core.models import GateStatus
from polyweather.storage.local_prefs import LocalPrefs
from polyweather.storage.vault import LocalVault
from polyweather.ui.theme import (
    AMBER,
    BG_CARD,
    BG_ELEVATED,
    BG_ROOT,
    BORDER,
    CYAN,
    GREEN,
    PURPLE,
    RED,
    TEXT_DIM,
    TEXT_MUTED,
    TEXT_PRIMARY,
)

_ETH_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class RiskVaultWidget(QWidget):
    """Left: Risk parameters & engine toggles. Right: DPAPI Vault & Live mode unlock."""

    config_saved = Signal(object)         # RiskConfig
    reset_shadow_requested = Signal(float)  # initial_bankroll_usd
    vault_changed = Signal()
    kill_reset_requested = Signal()
    cloud_sync_saved = Signal(bool, str)
    cloud_sync_now_requested = Signal()

    _auth_test_finished = Signal(bool, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cfg: RiskConfig = RiskConfig()
        self._vault: LocalVault | None = None
        self._gate: GateStatus | None = None
        self._live_adapter = None
        self._testing_auth = False
        self._cloud_readonly = False

        self._auth_test_finished.connect(self._on_auth_test_done)
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(f"background: {BG_ROOT}; border: none;")

        body = QWidget()
        body.setStyleSheet(f"background: {BG_ROOT};")
        cols = QHBoxLayout(body)
        cols.setContentsMargins(10, 10, 10, 10)
        cols.setSpacing(10)

        input_style = (
            f"background: {BG_ELEVATED}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; "
            "border-radius: 6px; padding: 4px 8px; font-size: 12px;"
        )

        # ── Left Column: Risk Config & Strategy Switches ──────────────────
        left_card = QFrame()
        left_card.setObjectName("RiskCard")
        left_card.setStyleSheet(
            f"#RiskCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        ll = QVBoxLayout(left_card)
        ll.setContentsMargins(16, 14, 16, 14)
        ll.setSpacing(10)

        l_title = QLabel("风控参数与策略开关")
        l_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 14.5px; font-weight: 700; border: none;")
        l_sub = QLabel("默认：极简学费档 ($100 本金 / $2-$5 单笔 / $12 单城 / $6 日熔断)")
        l_sub.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")
        ll.addWidget(l_title)
        ll.addWidget(l_sub)

        self._cloud_ro_banner = QLabel(
            "☁ 云端统一账本模式：风控参数、策略开关与实盘解锁已锁定（仅本机代理/托盘/通知生效）"
        )
        self._cloud_ro_banner.setWordWrap(True)
        self._cloud_ro_banner.setStyleSheet(
            f"color: {CYAN}; background: rgba(6,182,212,0.10); "
            "border: 1px solid rgba(6,182,212,0.45); border-radius: 6px; "
            "padding: 6px 10px; font-size: 11.5px; font-weight: 600;"
        )
        self._cloud_ro_banner.setVisible(False)
        ll.addWidget(self._cloud_ro_banner)

        # Compact 2-column QGridLayout for the 10 numeric parameters
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        def make_usd_spin(lo: float, hi: float, val: float, step: float = 1.0) -> QDoubleSpinBox:
            sp = QDoubleSpinBox()
            sp.setRange(lo, hi)
            sp.setDecimals(2)
            sp.setSingleStep(step)
            sp.setPrefix("$ ")
            sp.setValue(val)
            sp.setStyleSheet(input_style)
            sp.setMinimumWidth(105)
            return sp

        def make_pct_spin(lo: float, hi: float, val: float, step: float = 0.5) -> QDoubleSpinBox:
            sp = QDoubleSpinBox()
            sp.setRange(lo, hi)
            sp.setDecimals(2)
            sp.setSingleStep(step)
            sp.setSuffix(" %")
            sp.setValue(val)
            sp.setStyleSheet(input_style)
            sp.setMinimumWidth(105)
            return sp

        def grid_label(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 11.5px; border: none;")
            return lbl

        self._sp_bankroll = make_usd_spin(10.0, 100000.0, 100.0, 10.0)
        self._sp_min_usd = make_usd_spin(0.5, 5000.0, 2.0, 0.5)
        self._sp_max_usd = make_usd_spin(1.0, 10000.0, 5.0, 0.5)
        self._sp_city_cap = make_usd_spin(1.0, 50000.0, 12.0, 1.0)
        self._sp_daily_cb = make_usd_spin(1.0, 20000.0, 6.0, 1.0)
        self._sp_deployed_cap = make_usd_spin(5.0, 100000.0, 65.0, 5.0)
        self._sp_open_orders = QSpinBox()
        self._sp_open_orders.setRange(1, 200)
        self._sp_open_orders.setValue(24)
        self._sp_open_orders.setStyleSheet(input_style)
        self._sp_open_orders.setMinimumWidth(105)

        self._sp_e1_edge = make_pct_spin(0.1, 20.0, 1.5, 0.25)
        self._sp_e2_yes_edge = make_pct_spin(0.5, 30.0, 6.0, 0.5)
        self._sp_e2_no_edge = make_pct_spin(0.5, 30.0, 4.5, 0.5)

        pairs = [
            ("初始本金 ($)", self._sp_bankroll, "单笔最小金额", self._sp_min_usd),
            ("单笔最大金额", self._sp_max_usd, "单城最大敞口", self._sp_city_cap),
            ("日亏损熔断 CB", self._sp_daily_cb, "总部署上限", self._sp_deployed_cap),
            ("最大同时挂单", self._sp_open_orders, "引擎一最小边际", self._sp_e1_edge),
            ("引擎二 YES门槛", self._sp_e2_yes_edge, "引擎二 NO门槛", self._sp_e2_no_edge),
        ]
        for row_idx, (l1, w1, l2, w2) in enumerate(pairs):
            grid.addWidget(grid_label(l1), row_idx, 0)
            grid.addWidget(w1, row_idx, 1)
            grid.addWidget(grid_label(l2), row_idx, 2)
            grid.addWidget(w2, row_idx, 3)

        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        # Proxy URL row spanning across grid
        self._ed_proxy = QLineEdit()
        self._ed_proxy.setPlaceholderText("代理地址，如 http://127.0.0.1:7890（留空则使用系统环境）")
        self._ed_proxy.setStyleSheet(input_style)
        grid.addWidget(grid_label("网络代理 URL"), 5, 0)
        grid.addWidget(self._ed_proxy, 5, 1, 1, 3)

        ll.addLayout(grid)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"background: {BORDER}; max-height: 1px; border: none; margin: 2px 0;")
        ll.addWidget(sep)

        chk_hdr = QLabel("策略引擎与桌面运行开关")
        chk_hdr.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; font-weight: 700; border: none;")
        ll.addWidget(chk_hdr)

        chk_style = f"QCheckBox {{ color: {TEXT_PRIMARY}; font-size: 12px; spacing: 8px; border: none; }}"
        self._chk_e1 = QCheckBox("启用引擎一：METAR 实况确定性套利")
        self._chk_e2 = QCheckBox("启用引擎二：气象校准 + 0费率 Maker")
        self._chk_e3 = QCheckBox("启用引擎三：双边 MERGE 做市沙盒（独立 $100 虚拟账本）")
        self._chk_auto_shadow = QCheckBox("自动执行影子模拟盘下单 (Auto Shadow)")
        self._chk_tray = QCheckBox("关闭主窗口时最小化到系统托盘（后台持续运行）")
        self._chk_notify = QCheckBox("开启 Windows 桌面通知弹窗")
        for c in (
            self._chk_e1,
            self._chk_e2,
            self._chk_e3,
            self._chk_auto_shadow,
            self._chk_tray,
            self._chk_notify,
        ):
            c.setStyleSheet(chk_style)
            ll.addWidget(c)

        e3_note = QLabel("⚠ 引擎三永久仅限独立虚拟沙盒，不计入通关门禁、不开放实盘")
        e3_note.setStyleSheet(
            f"color: {PURPLE}; background: rgba(167,139,250,0.10); "
            "border: 1px solid rgba(167,139,250,0.35); border-radius: 6px; "
            "padding: 4px 10px; font-size: 11px; font-weight: 600;"
        )
        ll.addWidget(e3_note)

        # Kill Switch Status Row right in View 5
        kill_box = QFrame()
        kill_box.setStyleSheet(
            f"background: {BG_ELEVATED}; border: 1px solid {BORDER}; border-radius: 6px;"
        )
        kl = QHBoxLayout(kill_box)
        kl.setContentsMargins(10, 6, 10, 6)
        kl.setSpacing(8)
        self._kill_status_lbl = QLabel("急停开关状态：正常（未触发）")
        self._kill_status_lbl.setWordWrap(True)
        self._kill_status_lbl.setStyleSheet(f"color: {GREEN}; font-size: 11.5px; font-weight: 600; border: none;")
        self._btn_reset_kill = QPushButton("🔓 解除急停")
        self._btn_reset_kill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_reset_kill.setEnabled(False)
        self._btn_reset_kill.setStyleSheet(
            f"QPushButton {{ background: rgba(245, 158, 11, 0.2); color: {AMBER}; border: 1px solid {AMBER}; "
            "border-radius: 5px; padding: 4px 12px; font-size: 11.5px; font-weight: 700; }}"
            f"QPushButton:disabled {{ background: transparent; color: {TEXT_DIM}; border-color: {BORDER}; }}"
        )
        self._btn_reset_kill.clicked.connect(self._on_reset_kill_clicked)
        kl.addWidget(self._kill_status_lbl, 1)
        kl.addWidget(self._btn_reset_kill)
        ll.addWidget(kill_box)

        ll.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self._btn_save_cfg = QPushButton("保存并生效")
        self._btn_save_cfg.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_save_cfg.setStyleSheet(
            f"QPushButton {{ background: {GREEN}; color: #062118; border: none; border-radius: 7px; "
            "padding: 8px 18px; font-size: 12.5px; font-weight: 700; }}"
            "QPushButton:hover { background: #34D399; }"
        )
        self._btn_save_cfg.clicked.connect(self._on_save_config)

        self._btn_reset_shadow = QPushButton("重置影子账本")
        self._btn_reset_shadow.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_reset_shadow.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {RED}; border: 1px solid {RED}; "
            "border-radius: 7px; padding: 8px 16px; font-size: 12px; font-weight: 600; }}"
            "QPushButton:hover { background: rgba(239,68,68,0.14); }"
        )
        self._btn_reset_shadow.clicked.connect(self._on_reset_shadow)

        btn_row.addWidget(self._btn_save_cfg)
        btn_row.addWidget(self._btn_reset_shadow)
        btn_row.addStretch(1)
        ll.addLayout(btn_row)

        cols.addWidget(left_card, 11)

        # Keep body width constrained to viewport width to avoid horizontal scroll on 1280x720
        body.setMinimumWidth(0)

        # ── Right Column: DPAPI Vault + Live Unlock ───────────────────────
        right_col = QVBoxLayout()
        right_col.setSpacing(12)

        # Card A: Local Encrypted Vault
        vault_card = QFrame()
        vault_card.setObjectName("VaultCard")
        vault_card.setStyleSheet(
            f"#VaultCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        vl = QVBoxLayout(vault_card)
        vl.setContentsMargins(16, 14, 16, 14)
        vl.setSpacing(10)

        vhdr = QHBoxLayout()
        v_title = QLabel("本地加密私钥保险箱 (Windows DPAPI)")
        v_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 14.5px; font-weight: 700; border: none;")
        self._vault_badge = QLabel("未配置")
        self._vault_badge.setStyleSheet(
            f"color: {AMBER}; background: rgba(245,158,11,0.14); border: 1px solid rgba(245,158,11,0.4); "
            "border-radius: 8px; padding: 2px 9px; font-size: 11px; font-weight: 700;"
        )
        vhdr.addWidget(v_title)
        vhdr.addStretch(1)
        vhdr.addWidget(self._vault_badge)
        vl.addLayout(vhdr)

        sec_note = QLabel(
            "安全承诺：私钥仅使用当前 Windows 登录会话的 DPAPI 加密保存在本机 data/vault.enc，"
            "绝不上传云端、绝不明文落盘、绝不回显私钥片段。"
        )
        sec_note.setWordWrap(True)
        sec_note.setStyleSheet(
            f"color: {TEXT_MUTED}; background: {BG_ELEVATED}; border: 1px solid {BORDER}; "
            "border-radius: 6px; padding: 7px 10px; font-size: 11px;"
        )
        vl.addWidget(sec_note)

        self._vault_detail = QLabel("状态：尚未配置实盘私钥")
        self._vault_detail.setWordWrap(True)
        self._vault_detail.setStyleSheet(
            f"color: {TEXT_PRIMARY}; font-size: 11.5px; font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        vl.addWidget(self._vault_detail)

        vform = QFormLayout()
        vform.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        vform.setHorizontalSpacing(10)
        vform.setVerticalSpacing(8)

        def form_label(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 12px; border: none;")
            return lbl

        pk_row = QHBoxLayout()
        pk_row.setSpacing(6)
        self._ed_pk = QLineEdit()
        self._ed_pk.setEchoMode(QLineEdit.EchoMode.Password)
        self._ed_pk.setPlaceholderText("0x... （留空则保留现有私钥）")
        self._ed_pk.setStyleSheet(input_style)
        self._btn_toggle_pk = QPushButton("显示")
        self._btn_toggle_pk.setCheckable(True)
        self._btn_toggle_pk.setFixedWidth(52)
        self._btn_toggle_pk.setStyleSheet(
            f"QPushButton {{ background: {BG_ELEVATED}; color: {TEXT_MUTED}; border: 1px solid {BORDER}; "
            "border-radius: 6px; padding: 4px 6px; font-size: 11px; }}"
        )
        self._btn_toggle_pk.toggled.connect(self._on_toggle_pk_echo)
        pk_row.addWidget(self._ed_pk, 1)
        pk_row.addWidget(self._btn_toggle_pk)

        self._ed_funder = QLineEdit()
        self._ed_funder.setPlaceholderText("0x 开头的 40 位代理钱包地址 (EOA 模式禁用)")
        self._ed_funder.setStyleSheet(input_style)

        self._cb_sig_type = QComboBox()
        self._cb_sig_type.addItem("0 = EOA (普通私钥直连钱包)", 0)
        self._cb_sig_type.addItem("1 = Magic / Email 登录钱包", 1)
        self._cb_sig_type.addItem("2 = Browser Proxy (MetaMask 代理)", 2)
        self._cb_sig_type.setStyleSheet(input_style)
        self._cb_sig_type.currentIndexChanged.connect(self._on_sig_type_changed)

        vform.addRow(form_label("Polygon 私钥"), pk_row)
        vform.addRow(form_label("签名类型"), self._cb_sig_type)
        vform.addRow(form_label("Funder 地址"), self._ed_funder)
        vl.addLayout(vform)

        self._on_sig_type_changed()

        vbtns = QHBoxLayout()
        vbtns.setSpacing(6)
        self._btn_save_vault = QPushButton("加密保存到本地")
        self._btn_save_vault.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_save_vault.setStyleSheet(
            f"QPushButton {{ background: {CYAN}; color: #052029; border: none; border-radius: 7px; "
            "padding: 6px 10px; font-size: 11.5px; font-weight: 700; }}"
            "QPushButton:hover { background: #22D3EE; }"
        )
        self._btn_save_vault.clicked.connect(self._on_save_vault)

        self._btn_test_vault = QPushButton("测试只读鉴权连接")
        self._btn_test_vault.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_test_vault.setStyleSheet(
            f"QPushButton {{ background: {BG_ELEVATED}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; "
            "border-radius: 7px; padding: 6px 9px; font-size: 11.5px; font-weight: 600; }}"
            f"QPushButton:hover {{ border-color: {CYAN}; color: {CYAN}; }}"
            f"QPushButton:disabled {{ color: {TEXT_DIM}; }}"
        )
        self._btn_test_vault.clicked.connect(self._on_test_auth)

        self._btn_clear_vault = QPushButton("清除本地密钥")
        self._btn_clear_vault.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_vault.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {RED}; border: 1px solid rgba(239,68,68,0.55); "
            "border-radius: 7px; padding: 6px 9px; font-size: 11.5px; font-weight: 600; }}"
            "QPushButton:hover { background: rgba(239,68,68,0.14); }"
        )
        self._btn_clear_vault.clicked.connect(self._on_clear_vault)

        vbtns.addWidget(self._btn_save_vault)
        vbtns.addWidget(self._btn_test_vault)
        vbtns.addWidget(self._btn_clear_vault)
        vl.addLayout(vbtns)

        self._vault_msg = QLabel("")
        self._vault_msg.setWordWrap(True)
        self._vault_msg.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11.5px; border: none;")
        vl.addWidget(self._vault_msg)

        right_col.addWidget(vault_card)

        # Card B: Live Trading Unlock Zone
        live_card = QFrame()
        live_card.setObjectName("LiveUnlockCard")
        live_card.setStyleSheet(
            f"#LiveUnlockCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        lkl = QVBoxLayout(live_card)
        lkl.setContentsMargins(16, 14, 16, 14)
        lkl.setSpacing(10)

        lhdr = QHBoxLayout()
        lk_title = QLabel("实盘模式解锁区")
        lk_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 14.5px; font-weight: 700; border: none;")
        self._mode_badge = QLabel("当前模式：SHADOW 影子模拟")
        self._mode_badge.setStyleSheet(
            f"color: {CYAN}; background: rgba(6,182,212,0.15); border: 1px solid {CYAN}; "
            "border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: 700;"
        )
        lhdr.addWidget(lk_title)
        lhdr.addStretch(1)
        lhdr.addWidget(self._mode_badge)
        lkl.addLayout(lhdr)

        self._gate_summary_lbl = QLabel("通关门禁状态：待读取")
        self._gate_summary_lbl.setWordWrap(True)
        self._gate_summary_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px; border: none;")
        lkl.addWidget(self._gate_summary_lbl)

        lk_btns = QHBoxLayout()
        lk_btns.setSpacing(10)
        self._btn_go_live = QPushButton("切换到实盘交易")
        self._btn_go_live.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_go_live.setStyleSheet(
            f"QPushButton {{ background: rgba(239,68,68,0.18); color: {RED}; border: 1.5px solid {RED}; "
            "border-radius: 7px; padding: 8px 16px; font-size: 12.5px; font-weight: 700; }}"
            "QPushButton:hover { background: rgba(239,68,68,0.32); }"
        )
        self._btn_go_live.clicked.connect(self._on_switch_live)

        self._btn_go_shadow = QPushButton("切回影子模拟")
        self._btn_go_shadow.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_go_shadow.setStyleSheet(
            f"QPushButton {{ background: {BG_ELEVATED}; color: {CYAN}; border: 1px solid {CYAN}; "
            "border-radius: 7px; padding: 8px 16px; font-size: 12.5px; font-weight: 700; }}"
            "QPushButton:hover { background: rgba(6,182,212,0.18); }"
        )
        self._btn_go_shadow.clicked.connect(self._on_switch_shadow)

        lk_btns.addWidget(self._btn_go_live)
        lk_btns.addWidget(self._btn_go_shadow)
        lk_btns.addStretch(1)
        lkl.addLayout(lk_btns)

        live_tip = QLabel("安全保护：切换为 LIVE 实盘必须经过 2 步确认弹窗并手动输入 LIVE；引擎三永久保持沙盒运行。")
        live_tip.setWordWrap(True)
        live_tip.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")
        lkl.addWidget(live_tip)

        right_col.addWidget(live_card)

        # Card C: GitHub Unified Cloud Sync (single-writer anti-split)
        cloud_card = QFrame()
        cloud_card.setObjectName("CloudSyncCard")
        cloud_card.setStyleSheet(
            f"#CloudSyncCard {{ background: {BG_CARD}; border: 1px solid rgba(6,182,212,0.45); border-radius: 10px; }}"
        )
        cl = QVBoxLayout(cloud_card)
        cl.setContentsMargins(16, 12, 16, 12)
        cl.setSpacing(8)

        c_hdr = QLabel("☁️ GitHub 云端统一账本同步")
        c_hdr.setStyleSheet(f"color: {CYAN}; font-size: 13.5px; font-weight: 700; border: none;")
        cl.addWidget(c_hdr)

        self._chk_cloud_sync = QCheckBox("启用云端统一账本（防双写）")
        self._chk_cloud_sync.setStyleSheet(chk_style)
        cl.addWidget(self._chk_cloud_sync)

        c_row = QHBoxLayout()
        c_row.setSpacing(6)
        self._ed_cloud_repo = QLineEdit()
        self._ed_cloud_repo.setMinimumWidth(100)
        self._ed_cloud_repo.setPlaceholderText("owner/repo 或完整 GitHub 链接")
        self._ed_cloud_repo.setStyleSheet(input_style)
        self._btn_cloud_apply = QPushButton("保存设置")
        self._btn_cloud_apply.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cloud_apply.setStyleSheet(
            f"QPushButton {{ background: rgba(6,182,212,0.20); color: {CYAN}; border: 1px solid {CYAN}; "
            "border-radius: 6px; padding: 5px 8px; font-size: 11px; font-weight: 700; }}"
            f"QPushButton:hover {{ background: rgba(6,182,212,0.32); }}"
        )
        self._btn_cloud_apply.clicked.connect(self._on_save_cloud_sync)

        self._btn_cloud_pull = QPushButton("立即同步")
        self._btn_cloud_pull.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cloud_pull.setStyleSheet(
            f"QPushButton {{ background: {BG_ELEVATED}; color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; "
            "border-radius: 6px; padding: 5px 8px; font-size: 11px; font-weight: 600; }}"
            f"QPushButton:hover {{ border-color: {GREEN}; color: {GREEN}; }}"
        )
        self._btn_cloud_pull.clicked.connect(self.cloud_sync_now_requested.emit)

        c_row.addWidget(self._ed_cloud_repo, 1)
        c_row.addWidget(self._btn_cloud_apply)
        c_row.addWidget(self._btn_cloud_pull)
        cl.addLayout(c_row)

        self._lbl_cloud_status = QLabel("状态：本地独立运行模式")
        self._lbl_cloud_status.setWordWrap(True)
        self._lbl_cloud_status.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")
        cl.addWidget(self._lbl_cloud_status)
        right_col.addWidget(cloud_card)

        right_col.addStretch(1)

        cols.addLayout(right_col, 10)
        scroll.setWidget(body)
        outer.addWidget(scroll)

    def _on_toggle_pk_echo(self, checked: bool) -> None:
        self._ed_pk.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        self._btn_toggle_pk.setText("隐藏" if checked else "显示")

    def _on_sig_type_changed(self) -> None:
        sig_type = int(self._cb_sig_type.currentData() or 0)
        if sig_type == 0:
            self._ed_funder.clear()
            self._ed_funder.setEnabled(False)
            self._ed_funder.setPlaceholderText("EOA 模式无需 Funder 地址")
        else:
            self._ed_funder.setEnabled(True)
            self._ed_funder.setPlaceholderText("必填：0x 开头的 40 位代理钱包地址")

    def hideEvent(self, event: QHideEvent) -> None:
        self._btn_toggle_pk.setChecked(False)
        self._ed_pk.clear()
        super().hideEvent(event)

    def load_state(self, cfg: RiskConfig, vault: LocalVault, gate: GateStatus | None, live_adapter) -> None:  # noqa: ANN001
        self._cfg = replace(cfg)
        self._vault = vault
        self._gate = gate
        self._live_adapter = live_adapter

        self._sp_bankroll.setValue(float(cfg.initial_bankroll_usd))
        self._sp_min_usd.setValue(float(cfg.min_trade_usd))
        self._sp_max_usd.setValue(float(cfg.max_trade_usd))
        self._sp_city_cap.setValue(float(cfg.max_city_exposure_usd))
        self._sp_daily_cb.setValue(float(cfg.daily_loss_limit_usd))
        self._sp_deployed_cap.setValue(float(cfg.max_total_deployed_usd))
        self._sp_open_orders.setValue(int(cfg.max_open_orders))
        self._sp_e1_edge.setValue(float(cfg.e1_min_edge) * 100.0)
        self._sp_e2_yes_edge.setValue(float(cfg.e2_yes_min_edge) * 100.0)
        self._sp_e2_no_edge.setValue(float(cfg.e2_no_min_edge) * 100.0)
        self._ed_proxy.setText(str(getattr(cfg, "proxy_url", "") or ""))

        self._chk_e1.setChecked(bool(cfg.engine1_enabled))
        self._chk_e2.setChecked(bool(cfg.engine2_enabled))
        self._chk_e3.setChecked(bool(cfg.engine3_sandbox_enabled))
        self._chk_auto_shadow.setChecked(bool(cfg.auto_shadow_execute))
        self._chk_tray.setChecked(bool(cfg.minimize_to_tray))
        self._chk_notify.setChecked(bool(cfg.desktop_notifications))

        self._refresh_vault_badge()
        self.update_gate_status(
            gate,
            cfg.trading_mode,
            kill_tripped=bool(cfg.kill_switch_tripped),
            kill_reason=str(cfg.kill_switch_reason or ""),
        )

    def load_cloud_state(self, prefs: LocalPrefs, status_detail: str = "") -> None:
        self._chk_cloud_sync.setChecked(bool(prefs.cloud_sync_enabled))
        self._ed_cloud_repo.setText(str(prefs.cloud_sync_repo or ""))
        if prefs.cloud_sync_enabled and prefs.cloud_sync_repo:
            detail = status_detail or (
                f"仓库 {prefs.cloud_sync_repo} | 上次云端 {prefs.last_cloud_run_at or '--'} | "
                f"上次同步 {prefs.last_synced_at or '--'}"
            )
            self._lbl_cloud_status.setText(f"状态：☁ {detail}")
            self._lbl_cloud_status.setStyleSheet(f"color: {CYAN}; font-size: 11px; border: none;")
        else:
            self._lbl_cloud_status.setText("状态：💻 本地独立运行模式")
            self._lbl_cloud_status.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")

    def update_cloud_status(self, state: str, detail: str) -> None:
        norm = str(state or "OFF").upper()
        if norm == "OK":
            color = GREEN
            icon = "✅"
        elif norm == "SYNCING":
            color = CYAN
            icon = "⏳"
        elif norm == "ERR":
            color = RED
            icon = "⛔"
        else:
            color = TEXT_MUTED
            icon = "💻"
        self._lbl_cloud_status.setText(f"状态：{icon} {detail}")
        self._lbl_cloud_status.setStyleSheet(f"color: {color}; font-size: 11px; border: none;")

    def set_cloud_readonly_mode(self, cloud_active: bool) -> None:
        ro = bool(cloud_active)
        self._cloud_readonly = ro
        self._cloud_ro_banner.setVisible(ro)

        cloud_tip = "云端统一账本只读模式：风控参数与策略开关由 GitHub 云端统一托管"
        for w in (
            self._sp_bankroll,
            self._sp_min_usd,
            self._sp_max_usd,
            self._sp_city_cap,
            self._sp_daily_cb,
            self._sp_deployed_cap,
            self._sp_open_orders,
            self._sp_e1_edge,
            self._sp_e2_yes_edge,
            self._sp_e2_no_edge,
            self._chk_e1,
            self._chk_e2,
            self._chk_e3,
            self._chk_auto_shadow,
            self._btn_reset_shadow,
        ):
            w.setEnabled(not ro)
            w.setToolTip(cloud_tip if ro else "")

        is_live = self._cfg.trading_mode == "LIVE"
        self._btn_go_live.setEnabled((not ro) and (not is_live))
        self._btn_go_live.setToolTip(
            "云端统一账本只读模式：禁止在本地切换实盘交易" if ro else ""
        )
        self._btn_reset_kill.setEnabled((not ro) and bool(self._cfg.kill_switch_tripped))
        self._btn_reset_kill.setToolTip(
            "云端统一账本只读模式：请前往 GitHub Actions 勾选 unlock_kill_switch 解除云端急停"
            if ro
            else ""
        )

        self._ed_proxy.setEnabled(True)
        self._chk_tray.setEnabled(True)
        self._chk_notify.setEnabled(True)
        self._btn_save_cfg.setEnabled(True)
        self._btn_save_cfg.setText("保存本机设置" if ro else "保存并生效")

    def _on_save_cloud_sync(self) -> None:
        self.cloud_sync_saved.emit(
            bool(self._chk_cloud_sync.isChecked()),
            self._ed_cloud_repo.text().strip(),
        )

    def update_gate_status(
        self,
        gate: GateStatus | None,
        trading_mode: str = "SHADOW",
        *,
        kill_tripped: bool | None = None,
        kill_reason: str | None = None,
    ) -> None:
        """Update ONLY gate/mode/kill indicators without touching user-edited form inputs."""
        self._gate = gate
        mode = (trading_mode or "SHADOW").upper()
        self._cfg.trading_mode = "LIVE" if mode == "LIVE" else "SHADOW"
        if kill_tripped is not None:
            self._cfg.kill_switch_tripped = bool(kill_tripped)
        if kill_reason is not None:
            self._cfg.kill_switch_reason = str(kill_reason)

        is_live = self._cfg.trading_mode == "LIVE"
        if is_live:
            self._mode_badge.setText("当前模式：LIVE 实盘交易")
            self._mode_badge.setStyleSheet(
                f"color: #FFFFFF; background: {RED}; border: 1px solid #FCA5A5; "
                "border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: 800;"
            )
        else:
            self._mode_badge.setText("当前模式：SHADOW 影子模拟")
            self._mode_badge.setStyleSheet(
                f"color: {CYAN}; background: rgba(6,182,212,0.15); border: 1px solid {CYAN}; "
                "border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: 700;"
            )
        self._btn_go_live.setEnabled((not self._cloud_readonly) and (not is_live))
        self._btn_go_live.setToolTip(
            "云端统一账本只读模式：禁止在本地切换实盘交易" if self._cloud_readonly else ""
        )
        self._btn_go_shadow.setEnabled(is_live)

        if self._cfg.kill_switch_tripped:
            rsn = self._cfg.kill_switch_reason or "手动急停"
            self._kill_status_lbl.setText(f"⛔ 急停已锁定：{rsn}")
            self._kill_status_lbl.setStyleSheet(f"color: {RED}; font-size: 11.5px; font-weight: 700; border: none;")
            self._btn_reset_kill.setEnabled(not self._cloud_readonly)
            self._btn_reset_kill.setToolTip(
                "云端统一账本只读模式：请前往 GitHub Actions 勾选 unlock_kill_switch 解除云端急停"
                if self._cloud_readonly
                else ""
            )
        else:
            self._kill_status_lbl.setText("急停开关状态：正常（未触发）")
            self._kill_status_lbl.setStyleSheet(f"color: {GREEN}; font-size: 11.5px; font-weight: 600; border: none;")
            self._btn_reset_kill.setEnabled(False)
            self._btn_reset_kill.setToolTip(
                "云端统一账本只读模式：请前往 GitHub Actions 勾选 unlock_kill_switch 解除云端急停"
                if self._cloud_readonly
                else ""
            )

        if gate is None:
            self._gate_summary_lbl.setText("通关门禁状态：正在统计...")
            self._gate_summary_lbl.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px; border: none;")
        elif gate.all_passed:
            self._gate_summary_lbl.setText("✅ 通关门禁：4/4 全部达标，具备小额实盘试水条件。")
            self._gate_summary_lbl.setStyleSheet(f"color: {GREEN}; font-size: 12px; font-weight: 600; border: none;")
        else:
            self._gate_summary_lbl.setText(
                f"⛔ 通关门禁：已通过 {gate.passed_count}/4 项（尚未全部达标，建议继续影子盘验真）。"
            )
            self._gate_summary_lbl.setStyleSheet(f"color: {AMBER}; font-size: 12px; font-weight: 600; border: none;")

    def _refresh_vault_badge(self) -> None:
        if self._vault is None:
            return
        st = self._vault.status_summary()
        method = st.get("method", "DPAPI")
        if st.get("configured"):
            wallet_disp = (
                st.get("wallet_masked")
                or st.get("wallet_address")
                or "已加密保存（仅显示派生公钥，不回显私钥）"
            )
            funder = st.get("funder", "") or "未填写 (EOA)"
            sig_t = int(st.get("sig_type", 0) or 0)
            self._vault_badge.setText(f"已加密 · {method}")
            self._vault_badge.setStyleSheet(
                f"color: {GREEN}; background: rgba(16,185,129,0.15); border: 1px solid rgba(16,185,129,0.45); "
                "border-radius: 8px; padding: 2px 9px; font-size: 11px; font-weight: 700;"
            )
            self._vault_detail.setText(f"钱包地址：{wallet_disp}  |  SigType={sig_t}\nFunder：{funder}")

            idx = self._cb_sig_type.findData(sig_t)
            if idx >= 0:
                self._cb_sig_type.setCurrentIndex(idx)
            self._on_sig_type_changed()
            if sig_t in (1, 2) and not self._ed_funder.text().strip():
                self._ed_funder.setText(st.get("funder", ""))
        elif method == "ERROR":
            self._vault_badge.setText("读取失败")
            self._vault_badge.setStyleSheet(
                f"color: {RED}; background: rgba(239,68,68,0.15); border: 1px solid {RED}; "
                "border-radius: 8px; padding: 2px 9px; font-size: 11px; font-weight: 700;"
            )
            self._vault_detail.setText(f"解密错误：{st.get('error', 'unknown')}")
        else:
            self._vault_badge.setText(f"未配置 · {method}")
            self._vault_badge.setStyleSheet(
                f"color: {AMBER}; background: rgba(245,158,11,0.14); border: 1px solid rgba(245,158,11,0.4); "
                "border-radius: 8px; padding: 2px 9px; font-size: 11px; font-weight: 700;"
            )
            self._vault_detail.setText("状态：尚未配置实盘私钥（影子模拟盘无需配置私钥即可完整运行）")

    def _on_save_config(self) -> None:
        min_u = float(self._sp_min_usd.value())
        max_u = float(self._sp_max_usd.value())
        if max_u < min_u:
            QMessageBox.warning(self, "参数校验失败", "单笔最大金额不能小于单笔最小金额。")
            return
        new_cfg = replace(
            self._cfg,
            initial_bankroll_usd=float(self._sp_bankroll.value()),
            min_trade_usd=min_u,
            max_trade_usd=max_u,
            max_city_exposure_usd=float(self._sp_city_cap.value()),
            daily_loss_limit_usd=float(self._sp_daily_cb.value()),
            max_total_deployed_usd=float(self._sp_deployed_cap.value()),
            max_open_orders=int(self._sp_open_orders.value()),
            proxy_url=self._ed_proxy.text().strip(),
            e1_min_edge=float(self._sp_e1_edge.value()) / 100.0,
            e2_yes_min_edge=float(self._sp_e2_yes_edge.value()) / 100.0,
            e2_no_min_edge=float(self._sp_e2_no_edge.value()) / 100.0,
            engine1_enabled=bool(self._chk_e1.isChecked()),
            engine2_enabled=bool(self._chk_e2.isChecked()),
            engine3_sandbox_enabled=bool(self._chk_e3.isChecked()),
            auto_shadow_execute=bool(self._chk_auto_shadow.isChecked()),
            minimize_to_tray=bool(self._chk_tray.isChecked()),
            desktop_notifications=bool(self._chk_notify.isChecked()),
        ).clamp_bounds()
        self._cfg = new_cfg
        self.config_saved.emit(new_cfg)
        if self._cloud_readonly:
            self._vault_msg.setText("✅ 本机网络代理与桌面提醒设置已保存（风控参数由云端统一托管）。")
        else:
            self._vault_msg.setText("✅ 风控参数、网络代理与策略开关已保存并实时生效。")
        self._vault_msg.setStyleSheet(f"color: {GREEN}; font-size: 11.5px; border: none;")

    def _on_reset_shadow(self) -> None:
        bankroll = float(self._sp_bankroll.value())
        ans = QMessageBox.warning(
            self,
            "确认重置影子账本",
            f"确定要清空所有影子模拟挂单、持仓、成交日志、净值曲线和 BSS 样本，\n"
            f"并将现金重置为 ${bankroll:.2f} 吗？\n\n"
            "（本地加密私钥与风控配置不会被删除）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.reset_shadow_requested.emit(bankroll)

    def _on_reset_kill_clicked(self) -> None:
        ans = QMessageBox.question(
            self,
            "解除急停锁",
            f"当前急停状态已激活（原因：{self._cfg.kill_switch_reason or '手动急停'}）。\n"
            "确认问题已排查并解除急停锁？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.kill_reset_requested.emit()
            self._vault_msg.setText("✅ 全局急停锁已解除。")
            self._vault_msg.setStyleSheet(f"color: {GREEN}; font-size: 11.5px; border: none;")

    def _on_save_vault(self) -> None:
        if self._vault is None:
            return
        try:
            pk = self._ed_pk.text().strip()
            sig_type = int(self._cb_sig_type.currentData() or 0)
            funder = "" if sig_type == 0 else self._ed_funder.text().strip()

            if sig_type in (1, 2) and not _ETH_ADDR_RE.fullmatch(funder):
                QMessageBox.warning(
                    self,
                    "Funder 地址格式无效",
                    "签名类型为 1 或 2 时，必须填写合法的 0x 开头 40 位十六进制 Polygon Funder 地址。",
                )
                return

            if not pk:
                existing = self._vault.load_credentials() if self._vault.exists() else None
                if existing and existing.get("private_key"):
                    pk = str(existing["private_key"])
                else:
                    QMessageBox.warning(self, "缺少私钥", "请先输入 Polygon 私钥后再加密保存。")
                    return

            method = self._vault.save_credentials(
                private_key=pk,
                funder_address=funder,
                signature_type=sig_type,
            )
            self._refresh_vault_badge()
            self._vault_msg.setText(f"✅ 已使用 {method} 加密保存到本地 data/vault.enc（私钥输入框已自动清空）。")
            self._vault_msg.setStyleSheet(f"color: {GREEN}; font-size: 11.5px; border: none;")
            self.vault_changed.emit()
        except Exception as exc:
            self._vault_msg.setText(f"⛔ 加密保存失败：{exc}")
            self._vault_msg.setStyleSheet(f"color: {RED}; font-size: 11.5px; border: none;")
        finally:
            self._btn_toggle_pk.setChecked(False)
            self._ed_pk.clear()

    def _on_test_auth(self) -> None:
        if self._testing_auth:
            return
        if self._vault is None or not self._vault.status_summary().get("configured"):
            self._vault_msg.setText("⚠ 请先加密保存私钥后再测试鉴权连接。")
            self._vault_msg.setStyleSheet(f"color: {AMBER}; font-size: 11.5px; border: none;")
            return
        adapter = self._live_adapter
        if adapter is None:
            self._vault_msg.setText("⚠ 实盘适配器尚未初始化。")
            self._vault_msg.setStyleSheet(f"color: {AMBER}; font-size: 11.5px; border: none;")
            return

        self._testing_auth = True
        self._btn_test_vault.setEnabled(False)
        self._btn_test_vault.setText("测试中...")
        self._vault_msg.setText("正在后台连接 CLOB 校验只读鉴权凭证...")
        self._vault_msg.setStyleSheet(f"color: {CYAN}; font-size: 11.5px; border: none;")

        def _worker() -> None:
            try:
                if hasattr(adapter, "test_readonly_auth"):
                    res = adapter.test_readonly_auth()
                elif hasattr(adapter, "test_connection"):
                    res = adapter.test_connection()
                elif hasattr(adapter, "test_auth"):
                    res = adapter.test_auth()
                else:
                    res = (True, "本地 vault 解密成功（适配器未暴露在线测试方法）。")

                if isinstance(res, tuple) and len(res) >= 2:
                    ok, msg = bool(res[0]), str(res[1])
                elif isinstance(res, dict):
                    ok = bool(res.get("ok", False))
                    msg = str(res.get("message") or res.get("detail") or res)
                else:
                    ok, msg = bool(res), str(res)
            except Exception as exc:
                ok, msg = False, f"鉴权测试异常：{exc}"
            self._auth_test_finished.emit(ok, msg)

        threading.Thread(target=_worker, name="pw-auth-test", daemon=True).start()

    def _on_auth_test_done(self, ok: bool, msg: str) -> None:
        self._testing_auth = False
        self._btn_test_vault.setEnabled(True)
        self._btn_test_vault.setText("测试只读鉴权连接")
        color = GREEN if ok else RED
        prefix = "✅" if ok else "⛔"
        self._vault_msg.setText(f"{prefix} {msg}")
        self._vault_msg.setStyleSheet(f"color: {color}; font-size: 11.5px; border: none;")

    def _on_clear_vault(self) -> None:
        if self._vault is None or not self._vault.exists():
            return
        ans = QMessageBox.warning(
            self,
            "确认清除本地密钥",
            "确定要永久删除本机加密私钥文件 data/vault.enc 吗？\n删除后将自动切回 SHADOW 影子模拟模式。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._vault.clear()
            self._btn_toggle_pk.setChecked(False)
            self._ed_pk.clear()
            self._ed_funder.clear()
            self._cb_sig_type.setCurrentIndex(0)
            self._on_sig_type_changed()
            self._refresh_vault_badge()
            if self._cfg.trading_mode == "LIVE":
                new_cfg = replace(self._cfg, trading_mode="SHADOW")
                self._cfg = new_cfg
                self.config_saved.emit(new_cfg)
            self._vault_msg.setText("已清除本地加密私钥文件。")
            self._vault_msg.setStyleSheet(f"color: {AMBER}; font-size: 11.5px; border: none;")
            self.vault_changed.emit()

    def _on_switch_live(self) -> None:
        if self._vault is None or not self._vault.status_summary().get("configured"):
            QMessageBox.warning(
                self,
                "无法切换实盘",
                "本地保险箱尚未配置 Polygon 私钥。\n请先在上方加密保存私钥并测试只读鉴权连接。",
            )
            return

        if self._gate is not None and not self._gate.all_passed:
            reasons = []
            if not self._gate.settled_ok:
                reasons.append(f"• 已结算样本仅 {self._gate.settled_count}/{self._gate.settled_target} 笔")
            if not self._gate.net_pnl_ok:
                pnl_txt = f"+${self._gate.net_pnl_usd:.2f}" if self._gate.net_pnl_usd >= 0 else f"-${abs(self._gate.net_pnl_usd):.2f}"
                reasons.append(f"• 扣费净收益为 {pnl_txt} (未大于 $0)")
            if not self._gate.bss_ok:
                bss_s = "暂无样本" if self._gate.engine2_bss_pct is None else f"{self._gate.engine2_bss_pct:+.1f}%"
                reasons.append(
                    f"• 引擎二 BSS 为 {bss_s} (样本 {self._gate.engine2_bss_samples}/{self._gate.engine2_bss_target})"
                )
            if not self._gate.drawdown_ok:
                reasons.append(f"• 最大回撤 {self._gate.max_drawdown_pct:.2f}% (超过 {self._gate.max_drawdown_limit_pct:.1f}%)")
            ans = QMessageBox.critical(
                self,
                "⚠️ 高危警告：实盘门禁未通过！",
                f"当前尚未达到实盘通关标准（仅通过 {self._gate.passed_count}/4 项）！\n\n"
                + "\n".join(reasons)
                + "\n\n强行开启真钱交易极可能导致真实资金亏损！\n你确定要忽略门禁警告继续进入第二步确认吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
        else:
            ans = QMessageBox.question(
                self,
                "切换到实盘交易（第 1/2 步）",
                "四项通关门禁已全部达标。\n"
                "切换到 LIVE 实盘后，手动确认的实盘委托将消耗真实 Polygon USDC。\n"
                "（引擎三仍永久保持独立沙盒模式）\n\n是否继续第 2 步确认？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
        if ans != QMessageBox.StandardButton.Yes:
            return

        text, ok = QInputDialog.getText(
            self,
            "切换到实盘交易（第 2/2 步）",
            "为防止误操作，请手动输入大写 LIVE 以确认开启实盘交易模式：",
        )
        if not ok or text.strip() != "LIVE":
            QMessageBox.information(self, "已取消", "未输入正确的 LIVE，继续保持 SHADOW 影子模拟模式。")
            return

        new_cfg = replace(self._cfg, trading_mode="LIVE")
        self._cfg = new_cfg
        self.config_saved.emit(new_cfg)
        self.update_gate_status(self._gate, "LIVE")
        self._vault_msg.setText("⚠ 已切换为 LIVE 实盘模式。请注意单笔金额与每日熔断保护！")
        self._vault_msg.setStyleSheet(f"color: {RED}; font-size: 11.5px; font-weight: 700; border: none;")

    def _on_switch_shadow(self) -> None:
        new_cfg = replace(self._cfg, trading_mode="SHADOW")
        self._cfg = new_cfg
        self.config_saved.emit(new_cfg)
        self.update_gate_status(self._gate, "SHADOW")
        self._vault_msg.setText("✅ 已安全切回 SHADOW 影子模拟模式。")
        self._vault_msg.setStyleSheet(f"color: {CYAN}; font-size: 11.5px; border: none;")
