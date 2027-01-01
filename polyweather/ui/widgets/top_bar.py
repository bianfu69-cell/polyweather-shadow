"""Compact top telemetry and emergency control bar for PolyWeather Terminal."""

from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from polyweather.config import RiskConfig
from polyweather.ui.theme import (
    AMBER,
    BG_INPUT,
    BORDER,
    BORDER_BRIGHT,
    CYAN,
    GREEN,
    RED,
    TEXT_DIM,
    TEXT_MUTED,
    TEXT_PRIMARY,
    build_app_icon,
    make_mono_font,
    make_ui_font,
)


class _HeartbeatPill(QFrame):
    """Compact 4-state LED dot + label indicator with live tooltip."""

    _STATE_STYLES = {
        "INIT": (TEXT_DIM, TEXT_MUTED, BORDER, "初始化"),
        "OK": (GREEN, TEXT_PRIMARY, "rgba(0, 200, 150, 0.45)", "正常"),
        "WARN": (AMBER, "#FCD34D", "rgba(245, 158, 11, 0.55)", "警告"),
        "ERR": (RED, "#FF8DA1", "rgba(255, 77, 106, 0.60)", "异常"),
    }

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("hbPill")
        self.setMinimumHeight(24)
        self._name = name
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 2, 7, 2)
        lay.setSpacing(4)

        self._dot = QLabel("●")
        self._dot.setFont(make_ui_font(7, bold=True))
        self._dot.setStyleSheet(f"color: {TEXT_DIM}; background: transparent;")

        self._lbl = QLabel(name)
        self._lbl.setFont(make_mono_font(8, bold=True))
        self._lbl.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent;")

        lay.addWidget(self._dot)
        lay.addWidget(self._lbl)
        self.set_state("INIT", f"{name}: 等待首次心跳")

    @classmethod
    def _normalize_state(cls, state: str | bool | None) -> str:
        if isinstance(state, str):
            norm = state.strip().upper()
            if norm in cls._STATE_STYLES:
                return norm
            if norm in ("TRUE", "CONNECTED", "ONLINE"):
                return "OK"
            if norm in ("FALSE", "ERROR", "OFFLINE", "DISCONNECTED"):
                return "ERR"
            return "INIT"
        if state is True:
            return "OK"
        if state is False:
            return "ERR"
        return "INIT"

    def set_state(self, state: str | bool | None, detail: str = "") -> None:
        key = self._normalize_state(state)
        dot_color, text_color, border_color, state_txt = self._STATE_STYLES[key]

        self.setStyleSheet(
            f"QFrame#hbPill {{ background-color: {BG_INPUT}; border: 1px solid {border_color}; border-radius: 12px; }}"
        )
        self._dot.setStyleSheet(f"color: {dot_color}; background: transparent;")
        self._lbl.setStyleSheet(f"color: {text_color}; background: transparent;")
        tip = f"{self._name} · {state_txt}"
        if detail:
            tip += f"\n{detail}"
        self.setToolTip(tip)


class _KpiChip(QFrame):
    """Compact two-line metric chip with monospace tabular readout."""

    def __init__(self, title: str, initial: str = "--", min_width: int = 60, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("kpiChip")
        self.setMinimumWidth(min_width)
        self.setMinimumHeight(38)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 2, 6, 2)
        lay.setSpacing(0)

        self._title = QLabel(title)
        self._title.setFont(make_ui_font(7))
        self._title.setStyleSheet(f"color: {TEXT_MUTED}; background: transparent;")

        self._val = QLabel(initial)
        self._val.setFont(make_mono_font(9, bold=True))
        self._val.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")

        lay.addWidget(self._title)
        lay.addWidget(self._val)

    def set_value(self, text: str, color: str = TEXT_PRIMARY, tooltip: str = "") -> None:
        self._val.setText(text)
        self._val.setStyleSheet(f"color: {color}; background: transparent;")
        if tooltip:
            self.setToolTip(tooltip)


def _v_sep() -> QFrame:
    sep = QFrame()
    sep.setObjectName("vSep")
    sep.setFixedWidth(1)
    sep.setFixedHeight(26)
    sep.setStyleSheet(f"background-color: {BORDER_BRIGHT};")
    return sep


class TopBarWidget(QWidget):
    """Top telemetry, mode badge, heartbeat LEDs, KPI strip, and emergency controls."""

    pause_toggled = Signal(bool)
    refresh_clicked = Signal()
    kill_switch_clicked = Signal()
    cloud_sync_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(54)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self._kill_tripped = False
        self._kill_reason = ""
        self._trading_mode = "SHADOW"
        self._cloud_enabled = False
        self._cloud_readonly = False
        self._cloud_state = "OFF"
        self._flash_phase = False
        self._flash_timer = QTimer(self)
        self._flash_timer.setInterval(520)
        self._flash_timer.timeout.connect(self._on_flash_tick)

        self._build_ui()

    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("topBar")
        outer.addWidget(bar)

        lay = QHBoxLayout(bar)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(5)

        # ---- Left: Logo + Title + Mode Pill ----
        icon_lbl = QLabel()
        icon_lbl.setPixmap(build_app_icon(64).pixmap(24, 24))
        icon_lbl.setFixedSize(26, 26)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(icon_lbl)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 2, 0)
        title_col.setSpacing(0)
        self._title_lbl = QLabel("PolyWeather 终端")
        self._title_lbl.setFont(make_ui_font(10, bold=True))
        self._title_lbl.setStyleSheet(f"color: {TEXT_PRIMARY};")

        sub_lbl = QLabel("METAR · 集成 · Maker")
        sub_lbl.setFont(make_ui_font(7))
        sub_lbl.setStyleSheet(f"color: {TEXT_MUTED};")
        title_col.addWidget(self._title_lbl)
        title_col.addWidget(sub_lbl)
        lay.addLayout(title_col)

        self._mode_badge = QLabel("影子模拟")
        self._mode_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._mode_badge.setFont(make_ui_font(8, bold=True))
        self._mode_badge.setMinimumHeight(24)
        self._mode_badge.setMinimumWidth(62)
        lay.addWidget(self._mode_badge)

        lay.addWidget(_v_sep())

        # ---- Heartbeat LEDs ----
        self._hb_ws = _HeartbeatPill("WS")
        self._hb_metar = _HeartbeatPill("METAR")
        self._hb_nwp = _HeartbeatPill("NWP")
        lay.addWidget(self._hb_ws)
        lay.addWidget(self._hb_metar)
        lay.addWidget(self._hb_nwp)

        lay.addWidget(_v_sep())

        # ---- KPI Chips ----
        self._kpi_equity = _KpiChip("净值", "$100.00", min_width=68)
        self._kpi_total_pnl = _KpiChip("总盈亏", "$0.00", min_width=62)
        self._kpi_daily_pnl = _KpiChip("今日盈亏", "$0.00", min_width=62)
        self._kpi_bss = _KpiChip("BSS", "--", min_width=50)
        self._kpi_dd = _KpiChip("回撤", "0.0%", min_width=48)

        for chip in (
            self._kpi_equity,
            self._kpi_total_pnl,
            self._kpi_daily_pnl,
            self._kpi_bss,
            self._kpi_dd,
        ):
            lay.addWidget(chip)

        lay.addStretch(1)

        # ---- Right Controls ----
        self._btn_cloud = QPushButton("💻 本地")
        self._btn_cloud.setMinimumHeight(30)
        self._btn_cloud.setMinimumWidth(64)
        self._btn_cloud.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cloud.setStyleSheet(
            f"QPushButton {{ background: {BG_INPUT}; color: {TEXT_MUTED}; border: 1px solid {BORDER_BRIGHT}; "
            "border-radius: 5px; font-weight: 700; padding: 4px 7px; font-size: 11px; }}"
            f"QPushButton:hover {{ border-color: {CYAN}; color: {CYAN}; }}"
        )
        self._btn_cloud.setToolTip("当前为本地独立模式；点击前往【风控与保险箱】绑定 GitHub 云端统一账本")
        self._btn_cloud.clicked.connect(self.cloud_sync_clicked.emit)
        lay.addWidget(self._btn_cloud)

        self._btn_refresh = QPushButton("刷新")
        self._btn_refresh.setMinimumHeight(30)
        self._btn_refresh.setMinimumWidth(52)
        self._btn_refresh.setStyleSheet("QPushButton { padding: 4px 8px; }")
        self._btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_refresh.setToolTip("立即刷新气象市场、METAR 与订单簿")
        self._btn_refresh.clicked.connect(self.refresh_clicked.emit)
        lay.addWidget(self._btn_refresh)

        self._btn_pause = QPushButton("暂停")
        self._btn_pause.setCheckable(True)
        self._btn_pause.setMinimumHeight(30)
        self._btn_pause.setMinimumWidth(52)
        self._btn_pause.setStyleSheet("QPushButton { padding: 4px 8px; }")
        self._btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pause.setToolTip("暂停/恢复策略自动扫描与影子挂单")
        self._btn_pause.toggled.connect(self._on_pause_toggled)
        lay.addWidget(self._btn_pause)

        self._btn_kill = QPushButton("⛔ 一键急停")
        self._btn_kill.setObjectName("killBtn")
        self._btn_kill.setMinimumHeight(30)
        self._btn_kill.setMinimumWidth(90)
        self._btn_kill.setStyleSheet("QPushButton#killBtn { padding: 4px 10px; }")
        self._btn_kill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_kill.setToolTip("立即触发全局急停：撤销全部挂单并停止自动下单")
        self._btn_kill.clicked.connect(self.kill_switch_clicked.emit)
        lay.addWidget(self._btn_kill)

        self._apply_mode_style("SHADOW", False)

    def _apply_pause_visuals(self, checked: bool) -> None:
        if checked:
            self._btn_pause.setText("继续")
            self._btn_pause.setStyleSheet(
                f"QPushButton {{ background-color: rgba(245, 158, 11, 0.22); color: {AMBER}; "
                f"border: 1px solid {AMBER}; border-radius: 5px; font-weight: 700; padding: 4px 8px; }}"
                f"QPushButton:hover {{ background-color: rgba(245, 158, 11, 0.34); }}"
            )
        else:
            self._btn_pause.setText("暂停")
            self._btn_pause.setStyleSheet("QPushButton { padding: 4px 8px; }")

    def set_paused(self, paused: bool) -> None:
        """Synchronize pause button state/style without re-emitting pause_toggled."""
        target = bool(paused)
        with QSignalBlocker(self._btn_pause):
            self._btn_pause.setChecked(target)
        self._apply_pause_visuals(target)

    def _on_pause_toggled(self, checked: bool) -> None:
        self._apply_pause_visuals(checked)
        self.pause_toggled.emit(checked)

    def set_cloud_readonly_mode(self, cloud_active: bool) -> None:
        self._cloud_readonly = bool(cloud_active)
        if self._cloud_readonly:
            self._btn_pause.setEnabled(False)
            self._btn_pause.setToolTip("云端统一账本只读模式：本地已停止独立扫描，由云端定时运行")
        else:
            self._btn_pause.setEnabled(True)
            self._btn_pause.setToolTip("暂停/恢复策略自动扫描与影子挂单")
        self._apply_kill_button_style(self._kill_tripped)

    def _apply_kill_button_style(self, tripped: bool) -> None:
        is_cloud = self._cloud_readonly or self._cloud_enabled
        if tripped:
            self._btn_kill.setText("🔓 解除急停")
            if is_cloud:
                self._btn_kill.setToolTip(
                    "云端急停已激活：请前往 GitHub Actions -> PolyWeather Cloud Shadow -> Run workflow 勾选 unlock_kill_switch 解除"
                )
            else:
                self._btn_kill.setToolTip("急停已激活：点击确认并解除全局急停锁")
            self._btn_kill.setStyleSheet(
                f"QPushButton#killBtn {{ background-color: rgba(245, 158, 11, 0.24); color: #FCD34D; "
                f"border: 1.5px solid {AMBER}; border-radius: 5px; font-weight: 700; padding: 4px 10px; }}"
                f"QPushButton#killBtn:hover {{ background-color: rgba(245, 158, 11, 0.38); color: #FFFFFF; }}"
            )
        else:
            self._btn_kill.setText("⛔ 一键急停")
            if (self._cloud_readonly or self._cloud_enabled) and self._trading_mode != "LIVE":
                self._btn_kill.setToolTip(
                    "云端统一账本只读模式：云端由 GitHub Actions 托管；如需触发/解除急停请在云端工作流操作"
                )
            else:
                self._btn_kill.setToolTip("立即触发全局急停：撤销全部挂单并停止自动下单")
            self._btn_kill.setStyleSheet("QPushButton#killBtn { padding: 4px 10px; }")

    def _apply_mode_style(self, trading_mode: str, tripped: bool, reason: str = "") -> None:
        self._trading_mode = "LIVE" if (trading_mode or "SHADOW").upper() == "LIVE" else "SHADOW"
        self._apply_kill_button_style(tripped)
        if tripped:
            self._mode_badge.setText("⛔ 已急停")
            if self._cloud_enabled:
                self._mode_badge.setToolTip(
                    "云端急停已激活：请前往 GitHub Actions -> PolyWeather Cloud Shadow -> Run workflow 勾选 unlock_kill_switch 解除"
                )
            else:
                self._mode_badge.setToolTip(
                    f"急停已触发：{reason or '请点击右上角【🔓 解除急停】或前往【风控与保险箱】解除'}"
                )
            self._update_flash_style()
            if self.isVisible() and not self._flash_timer.isActive():
                self._flash_timer.start()
            return

        if self._flash_timer.isActive():
            self._flash_timer.stop()

        mode = (trading_mode or "SHADOW").upper()
        if mode == "LIVE":
            self._mode_badge.setText("实盘交易")
            self._mode_badge.setToolTip("当前为实盘模式：下单将使用真实资金")
            self._mode_badge.setStyleSheet(
                f"background-color: rgba(255, 77, 106, 0.22); color: #FF8DA1; "
                f"border: 1px solid {RED}; border-radius: 12px; padding: 0 8px;"
            )
        else:
            if self._cloud_enabled:
                self._mode_badge.setText("☁ 云端影子")
                self._mode_badge.setToolTip("当前为 GitHub 云端统一账本模式：关机云端跑，本地实时看盘防双写")
                self._mode_badge.setStyleSheet(
                    f"background-color: rgba(6, 182, 212, 0.16); color: {CYAN}; "
                    f"border: 1px solid rgba(6, 182, 212, 0.72); border-radius: 12px; padding: 0 8px;"
                )
            else:
                self._mode_badge.setText("影子模拟")
                self._mode_badge.setToolTip("当前为影子模拟盘：所有订单在本地账本撮合")
                self._mode_badge.setStyleSheet(
                    f"background-color: rgba(245, 158, 11, 0.16); color: {AMBER}; "
                    f"border: 1px solid rgba(245, 158, 11, 0.72); border-radius: 12px; padding: 0 8px;"
                )

    def update_cloud_sync(self, state: str, detail: str = "", enabled: bool = False) -> None:
        """Update top-bar cloud sync button & mode badge."""
        norm = str(state or "OFF").upper()
        self._cloud_enabled = bool(enabled)
        self._cloud_state = norm
        if not enabled or norm == "OFF":
            self._btn_cloud.setText("💻 本地")
            self._btn_cloud.setStyleSheet(
                f"QPushButton {{ background: {BG_INPUT}; color: {TEXT_MUTED}; border: 1px solid {BORDER_BRIGHT}; "
                "border-radius: 5px; font-weight: 700; padding: 4px 7px; font-size: 11px; }}"
                f"QPushButton:hover {{ border-color: {CYAN}; color: {CYAN}; }}"
            )
            self._btn_cloud.setToolTip(detail or "当前为本地独立模式；点击前往配置 GitHub 云端统一账本")
        elif norm == "SYNCING":
            self._btn_cloud.setText("☁ 同步中")
            self._btn_cloud.setStyleSheet(
                f"QPushButton {{ background: rgba(6, 182, 212, 0.18); color: {CYAN}; border: 1px solid {CYAN}; "
                "border-radius: 5px; font-weight: 700; padding: 4px 7px; font-size: 11px; }}"
            )
            self._btn_cloud.setToolTip(detail or "正在同步 GitHub 云端账本...")
        elif norm == "ERR":
            self._btn_cloud.setText("☁ 异常")
            self._btn_cloud.setStyleSheet(
                f"QPushButton {{ background: rgba(255, 77, 106, 0.18); color: #FF8DA1; border: 1px solid {RED}; "
                "border-radius: 5px; font-weight: 700; padding: 4px 7px; font-size: 11px; }}"
            )
            self._btn_cloud.setToolTip(f"云端同步异常：{detail}\n点击重试")
        else:
            self._btn_cloud.setText("☁ 同步")
            self._btn_cloud.setStyleSheet(
                f"QPushButton {{ background: rgba(0, 200, 150, 0.16); color: {GREEN}; border: 1px solid {GREEN}; "
                "border-radius: 5px; font-weight: 700; padding: 4px 7px; font-size: 11px; }}"
                f"QPushButton:hover {{ background: rgba(0, 200, 150, 0.28); }}"
            )
            self._btn_cloud.setToolTip(f"云端统一账本已同步：{detail}\n点击立即拉取最新")
        self._apply_mode_style(self._trading_mode, self._kill_tripped, self._kill_reason)

    def _update_flash_style(self) -> None:
        if self._flash_phase:
            self._mode_badge.setStyleSheet(
                f"background-color: {RED}; color: #FFFFFF; "
                f"border: 1px solid #FF9BAE; border-radius: 12px; padding: 0 8px;"
            )
        else:
            self._mode_badge.setStyleSheet(
                f"background-color: rgba(255, 77, 106, 0.18); color: #FF8DA1; "
                f"border: 1px solid {RED}; border-radius: 12px; padding: 0 8px;"
            )

    def _on_flash_tick(self) -> None:
        if not self._kill_tripped:
            self._flash_timer.stop()
            return
        self._flash_phase = not self._flash_phase
        self._update_flash_style()

    def pause_timers(self) -> None:
        if self._flash_timer.isActive():
            self._flash_timer.stop()

    def resume_timers(self) -> None:
        if self._kill_tripped and not self._flash_timer.isActive():
            self._flash_timer.start()

    @staticmethod
    def _fmt_signed_usd(val: float) -> tuple[str, str]:
        if val > 1e-6:
            return f"+${val:.2f}", GREEN
        if val < -1e-6:
            return f"-${abs(val):.2f}", RED
        return "$0.00", TEXT_PRIMARY

    def update_account(self, summary: dict, cfg: RiskConfig) -> None:
        """Update mode badge, kill-switch flash, and KPI chips from account summary."""
        summary = summary or {}
        tripped = bool(cfg.kill_switch_tripped) if cfg is not None else False
        self._kill_tripped = tripped
        mode = cfg.trading_mode if cfg is not None else "SHADOW"
        reason = cfg.kill_switch_reason if cfg is not None else ""
        self._kill_reason = reason
        self._apply_mode_style(mode, tripped, reason)

        equity = float(summary.get("equity_usd", summary.get("equity", 0.0)) or 0.0)
        cash = float(summary.get("cash_usd", summary.get("cash", equity)) or 0.0)
        reserved = float(summary.get("reserved_usd", 0.0) or 0.0)
        pos_val = float(summary.get("pos_value_usd", 0.0) or 0.0)
        self._kpi_equity.set_value(
            f"${equity:.2f}",
            CYAN if not tripped else "#FF8DA1",
            f"现金: ${cash:.2f} | 冻结: ${reserved:.2f} | 持仓市值: ${pos_val:.2f}",
        )

        if "total_pnl_usd" in summary:
            total_pnl = float(summary["total_pnl_usd"] or 0.0)
        elif "net_pnl_usd" in summary:
            total_pnl = float(summary["net_pnl_usd"] or 0.0)
        else:
            realized = float(summary.get("realized_pnl_usd", 0.0) or 0.0)
            unrealized = float(summary.get("unrealized_pnl_usd", 0.0) or 0.0)
            total_pnl = realized + unrealized
        txt, col = self._fmt_signed_usd(total_pnl)
        realized_tip = float(summary.get("realized_pnl_usd", 0.0) or 0.0)
        unreal_tip = float(summary.get("unrealized_pnl_usd", 0.0) or 0.0)
        self._kpi_total_pnl.set_value(
            txt,
            col,
            f"已实现: ${realized_tip:+.2f} | 未实现: ${unreal_tip:+.2f}",
        )

        daily_pnl = float(summary.get("daily_pnl_usd", summary.get("daily_pnl", 0.0)) or 0.0)
        d_txt, d_col = self._fmt_signed_usd(daily_pnl)
        limit = float(cfg.daily_loss_limit_usd) if cfg is not None else 6.0
        self._kpi_daily_pnl.set_value(d_txt, d_col, f"今日熔断上限: -${limit:.2f}")

        bss_raw = summary.get("engine2_bss_pct", summary.get("bss_pct", summary.get("bss", None)))
        bss_n = int(summary.get("engine2_bss_samples", summary.get("bss_samples", 0)) or 0)
        if bss_raw is None:
            self._kpi_bss.set_value("--", TEXT_MUTED, "引擎二 Brier Skill Score（暂无已结算样本）")
        else:
            bss_val = float(bss_raw)
            b_col = GREEN if bss_val > 0 else RED
            self._kpi_bss.set_value(
                f"{bss_val:+.1f}%",
                b_col,
                f"引擎二校准技能分 BSS (相对于市场隐含概率，样本数 n={bss_n})",
            )

        dd = float(summary.get("drawdown_pct", summary.get("max_drawdown_pct", 0.0)) or 0.0)
        if dd >= 10.0:
            dd_col = RED
        elif dd >= 5.0:
            dd_col = AMBER
        else:
            dd_col = TEXT_PRIMARY
        peak = float(summary.get("peak_equity_usd", equity) or equity)
        self._kpi_dd.set_value(
            f"{dd:.1f}%",
            dd_col,
            f"当前回撤: {dd:.2f}% | 历史峰值净值: ${peak:.2f}",
        )

    def update_heartbeats(self, hb: dict) -> None:
        """Update WS / METAR / NWP heartbeat pills. Values may be (state, detail), dict, or bool/None."""
        hb = hb or {}
        mapping = (
            ("ws", self._hb_ws),
            ("metar", self._hb_metar),
            ("nwp", self._hb_nwp),
        )
        for key, widget in mapping:
            val = hb.get(key)
            if isinstance(val, dict):
                widget.set_state(val.get("state", val.get("ok", "INIT")), str(val.get("detail", "")))
            elif isinstance(val, (tuple, list)) and len(val) >= 1:
                detail = str(val[1]) if len(val) >= 2 else ""
                widget.set_state(val[0], detail)
            elif isinstance(val, (bool, str)) or val is None and key in hb:
                widget.set_state(val, "")
