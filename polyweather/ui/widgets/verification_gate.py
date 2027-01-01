"""Verification & Live-Graduation Gate view with KPI cards, equity curve, and BSS calibration."""

from __future__ import annotations

import datetime as dt

import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from polyweather.config import (
    ENGINE_LABELS_CN,
    ENGINE_MERGE_SANDBOX,
    ENGINE_METAR_ARB,
    ENGINE_WEATHER_MAKER,
    SANDBOX_INITIAL_BANKROLL_USD,
)
from polyweather.core.models import GateStatus
from polyweather.storage.db import TerminalDB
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
    TEXT_MUTED,
    TEXT_PRIMARY,
)


def _fmt_signed_usd(val: float) -> str:
    if val > 1e-6:
        return f"+${val:.2f}"
    if val < -1e-6:
        return f"-${abs(val):.2f}"
    return "$0.00"


def _parse_epoch_ts(iso_str: str) -> float | None:
    if not iso_str:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(iso_str).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return float(parsed.timestamp())
    except Exception:
        return None


class _GateKpiCard(QFrame):
    """Single graduation gate KPI card with status dot, big number, and progress bar."""

    def __init__(self, title: str, target_hint: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GateKpiCard")
        self.setStyleSheet(
            f"#GateKpiCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        layout = QVBoxLayout(layout_parent := self)
        layout.setContentsMargins(15, 13, 15, 13)
        layout.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self._dot = QLabel("●")
        self._dot.setStyleSheet(f"color: {AMBER}; font-size: 13px; border: none;")
        self._title = QLabel(title)
        self._title.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px; font-weight: 600; border: none;")
        self._badge = QLabel("累计中")
        self._badge.setStyleSheet(
            f"color: {AMBER}; background: rgba(245,158,11,0.14); border: 1px solid rgba(245,158,11,0.35); "
            "border-radius: 8px; padding: 1px 7px; font-size: 10.5px; font-weight: 700;"
        )
        hdr.addWidget(self._dot)
        hdr.addWidget(self._title)
        hdr.addStretch(1)
        hdr.addWidget(self._badge)
        layout.addLayout(hdr)

        self._value = QLabel("--")
        self._value.setStyleSheet(
            f"color: {TEXT_PRIMARY}; font-size: 26px; font-weight: 700; "
            "font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        layout.addWidget(self._value)

        self._sub = QLabel(target_hint)
        self._sub.setWordWrap(True)
        self._sub.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 11px; border: none;")
        layout.addWidget(self._sub)

        self._bar = QProgressBar()
        self._bar.setRange(0, 100)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(6)
        layout.addWidget(self._bar)

    def update_state(
        self,
        *,
        value_text: str,
        sub_text: str,
        progress_pct: float,
        status: str,  # "PASS" | "WARN" | "FAIL"
        badge_text: str,
    ) -> None:
        if status == "PASS":
            color, bg_rgba = GREEN, "rgba(16,185,129,0.15)"
            bd_rgba = "rgba(16,185,129,0.45)"
        elif status == "FAIL":
            color, bg_rgba = RED, "rgba(239,68,68,0.15)"
            bd_rgba = "rgba(239,68,68,0.45)"
        else:
            color, bg_rgba = AMBER, "rgba(245,158,11,0.14)"
            bd_rgba = "rgba(245,158,11,0.40)"

        self.setStyleSheet(
            f"#GateKpiCard {{ background: {BG_CARD}; border: 1px solid {bd_rgba}; border-radius: 10px; }}"
        )
        self._dot.setStyleSheet(f"color: {color}; font-size: 13px; border: none;")
        self._badge.setText(badge_text)
        self._badge.setStyleSheet(
            f"color: {color}; background: {bg_rgba}; border: 1px solid {bd_rgba}; "
            "border-radius: 8px; padding: 1px 7px; font-size: 10.5px; font-weight: 700;"
        )
        self._value.setText(value_text)
        val_color = color if (status != "PASS" or value_text.startswith(("+", "-"))) else TEXT_PRIMARY
        self._value.setStyleSheet(
            f"color: {val_color}; font-size: 25px; font-weight: 700; "
            "font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        self._sub.setText(sub_text)
        self._bar.setValue(max(0, min(100, int(round(progress_pct)))))
        self._bar.setStyleSheet(
            f"QProgressBar {{ background: {BG_ELEVATED}; border: none; border-radius: 3px; }}"
            f"QProgressBar::chunk {{ background: {color}; border-radius: 3px; }}"
        )


class VerificationGateWidget(QWidget):
    """Graduation Gate KPI dashboard, equity curve chart, engine breakdown & BSS calibration."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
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
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 14, 16, 16)
        layout.setSpacing(14)

        # ── Top Verdict Banner ────────────────────────────────────────────
        self._banner = QFrame()
        self._banner.setObjectName("GateBanner")
        bl = QHBoxLayout(self._banner)
        bl.setContentsMargins(18, 14, 18, 14)
        bl.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setSpacing(3)
        self._banner_title = QLabel("⛔ 尚未达到实盘通关标准（已通过 0/4 项）· 保持影子盘验真")
        self._banner_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 16px; font-weight: 700; border: none;")
        self._banner_sub = QLabel(
            "门禁仅统计实盘候选引擎（引擎一 + 引擎二）；引擎三双边 MERGE 运行于独立 $100 虚拟沙盒账本，不计入门禁。"
        )
        self._banner_sub.setStyleSheet(f"color: {TEXT_MUTED}; font-size: 12px; border: none;")
        text_col.addWidget(self._banner_title)
        text_col.addWidget(self._banner_sub)
        bl.addLayout(text_col, 1)

        self._banner_score = QLabel("0 / 4")
        self._banner_score.setStyleSheet(
            f"color: {AMBER}; font-size: 28px; font-weight: 800; "
            "font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        bl.addWidget(self._banner_score)
        layout.addWidget(self._banner)

        # ── 4 KPI Gate Cards ──────────────────────────────────────────────
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)
        self._card_settled = _GateKpiCard("已结算样本 ≥ 30笔", "目标 ≥ 30 笔")
        self._card_pnl = _GateKpiCard("扣费净收益 > $0.00", "已扣除全部真实手续费")
        self._card_bss = _GateKpiCard("引擎二 BSS > 0% (样本 ≥ 30笔)", "0 / 30 笔 · 优于市场基准")
        self._card_dd = _GateKpiCard("最大回撤 < 12.0%", "权益峰值回撤上限")
        for card in (self._card_settled, self._card_pnl, self._card_bss, self._card_dd):
            kpi_row.addWidget(card, 1)
        layout.addLayout(kpi_row)

        # ── PyQtGraph Equity Curve Card ───────────────────────────────────
        chart_card = QFrame()
        chart_card.setObjectName("EquityCard")
        chart_card.setStyleSheet(
            f"#EquityCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        chart_layout = QVBoxLayout(chart_card)
        chart_layout.setContentsMargins(14, 12, 14, 12)
        chart_layout.setSpacing(8)

        ch_hdr = QHBoxLayout()
        ch_title = QLabel("净值曲线 (Equity Curve · 引擎一+二实盘门禁账户)")
        ch_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 13.5px; font-weight: 700; border: none;")
        ch_hdr.addWidget(ch_title)
        ch_hdr.addStretch(1)
        self._eq_meta = QLabel("权益 $100.00  ·  现金 $100.00  ·  挂单冻结 $0.00  ·  基准线 $100.00")
        self._eq_meta.setStyleSheet(
            f"color: {TEXT_MUTED}; font-size: 11.5px; font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        ch_hdr.addWidget(self._eq_meta)
        chart_layout.addLayout(ch_hdr)

        axis_bottom = pg.DateAxisItem(orientation="bottom")
        self._plot = pg.PlotWidget(axisItems={"bottom": axis_bottom})
        self._plot.setMinimumHeight(230)
        self._plot.setMaximumHeight(300)
        self._plot.setBackground(BG_CARD)
        self._plot.showGrid(x=True, y=True, alpha=0.16)
        self._plot.getPlotItem().getAxis("left").setPen(pg.mkPen(BORDER))
        self._plot.getPlotItem().getAxis("left").setTextPen(pg.mkPen(TEXT_MUTED))
        self._plot.getPlotItem().getAxis("bottom").setPen(pg.mkPen(BORDER))
        self._plot.getPlotItem().getAxis("bottom").setTextPen(pg.mkPen(TEXT_MUTED))
        self._plot.setMouseEnabled(x=False, y=False)
        self._plot.hideButtons()

        self._baseline = pg.InfiniteLine(
            pos=100.0,
            angle=0,
            pen=pg.mkPen(color=TEXT_MUTED, width=1.2, style=Qt.PenStyle.DashLine),
            label="$100 基准",
            labelOpts={"position": 0.96, "color": TEXT_MUTED, "anchors": [(1, 1), (1, 1)]},
        )
        self._plot.addItem(self._baseline)
        self._eq_curve = self._plot.plot(pen=pg.mkPen(GREEN, width=2.2))
        self._eq_empty = pg.TextItem(
            "暂无历史净值快照 · 运行中每分钟自动记录",
            color=TEXT_MUTED,
            anchor=(0.5, 0.5),
        )
        self._plot.addItem(self._eq_empty)
        chart_layout.addWidget(self._plot)
        layout.addWidget(chart_card)

        # ── Bottom Two Tables Side-by-Side ────────────────────────────────
        tables_row = QHBoxLayout()
        tables_row.setSpacing(12)

        # Left: Per-Engine Breakdown
        eng_card = QFrame()
        eng_card.setObjectName("EngineTableCard")
        eng_card.setStyleSheet(
            f"#EngineTableCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        el = QVBoxLayout(eng_card)
        el.setContentsMargins(14, 12, 14, 12)
        el.setSpacing(8)

        el_hdr = QHBoxLayout()
        el_title = QLabel("分引擎绩效拆解")
        el_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 13.5px; font-weight: 700; border: none;")
        self._sandbox_note = QLabel(f"引擎三独立沙盒 (${SANDBOX_INITIAL_BANKROLL_USD:.0f}虚拟本金·不计入门禁): $0.00")
        self._sandbox_note.setStyleSheet(
            f"color: {PURPLE}; font-size: 11px; font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        el_hdr.addWidget(el_title)
        el_hdr.addStretch(1)
        el_hdr.addWidget(self._sandbox_note)
        el.addLayout(el_hdr)

        self._eng_table = self._create_styled_table(
            ["引擎", "成交数", "胜/负", "MERGE", "单边瘸腿", "手续费$", "净盈亏$"]
        )
        self._eng_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 7):
            self._eng_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self._eng_table.setMinimumHeight(205)
        self._eng_table.verticalHeader().setDefaultSectionSize(31)
        el.addWidget(self._eng_table)
        tables_row.addWidget(eng_card, 3)

        # Right: BSS Calibration Table
        bss_card = QFrame()
        bss_card.setObjectName("BssTableCard")
        bss_card.setStyleSheet(
            f"#BssTableCard {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 10px; }}"
        )
        bsl = QVBoxLayout(bss_card)
        bsl.setContentsMargins(14, 12, 14, 12)
        bsl.setSpacing(8)

        bs_hdr = QHBoxLayout()
        bs_title = QLabel("引擎二 BSS 校准分箱")
        bs_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 13.5px; font-weight: 700; border: none;")
        self._bss_meta = QLabel("已结算样本: 0  ·  BS_m: --  ·  BS_mkt: --")
        self._bss_meta.setStyleSheet(
            f"color: {TEXT_MUTED}; font-size: 11px; font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
        )
        bs_hdr.addWidget(bs_title)
        bs_hdr.addStretch(1)
        bs_hdr.addWidget(self._bss_meta)
        bsl.addLayout(bs_hdr)

        self._bss_table = self._create_styled_table(
            ["概率区间", "样本数", "模型均概率", "实际胜率", "校准偏差"]
        )
        for col in range(5):
            self._bss_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        self._bss_table.setMinimumHeight(205)
        self._bss_table.verticalHeader().setDefaultSectionSize(31)
        bsl.addWidget(self._bss_table)
        tables_row.addWidget(bss_card, 2)

        layout.addLayout(tables_row)
        layout.addStretch(1)

        scroll.setWidget(body)
        outer.addWidget(scroll)

    @staticmethod
    def _create_styled_table(headers: list[str]) -> QTableWidget:
        tbl = QTableWidget(0, len(headers))
        tbl.setHorizontalHeaderLabels(headers)
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tbl.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        tbl.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tbl.setAlternatingRowColors(True)
        tbl.setStyleSheet(
            f"QTableWidget {{ background: {BG_ROOT}; alternate-background-color: #101724; "
            f"color: {TEXT_PRIMARY}; border: 1px solid {BORDER}; border-radius: 6px; gridline-color: {BORDER}; "
            "font-size: 12px; }}"
            f"QHeaderView::section {{ background: {BG_ELEVATED}; color: {TEXT_MUTED}; "
            f"border: none; border-bottom: 1px solid {BORDER}; padding: 6px 8px; font-size: 11px; font-weight: 700; }}"
            "QTableWidget::item { padding: 5px 8px; border: none; }"
        )
        return tbl

    def refresh(self, db: TerminalDB, summary: dict, gate: GateStatus) -> None:
        summary = summary or {}
        if gate is None:
            return

        # 1. Verdict Banner
        if gate.all_passed:
            self._banner.setStyleSheet(
                "QFrame#GateBanner { background: rgba(16, 185, 129, 0.14); "
                f"border: 1.5px solid {GREEN}; border-radius: 10px; }}"
            )
            self._banner_title.setText("✅ 四项全部达标！已具备小额实盘试水条件")
            self._banner_title.setStyleSheet(f"color: {GREEN}; font-size: 16px; font-weight: 700; border: none;")
            self._banner_sub.setText(
                "建议前往【风控与保险箱】配置 DPAPI 私钥并维持极简学费档 ($2-$5) 起步（引擎三仍仅限独立 $100 虚拟沙盒）。"
            )
            self._banner_score.setText("4 / 4")
            self._banner_score.setStyleSheet(
                f"color: {GREEN}; font-size: 28px; font-weight: 800; "
                "font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
            )
        else:
            missing = []
            if not gate.settled_ok:
                missing.append(f"样本数差 {max(0, gate.settled_target - gate.settled_count)} 笔")
            if not gate.net_pnl_ok:
                missing.append(f"门禁净收益 {_fmt_signed_usd(gate.net_pnl_usd)} (需 > $0)")
            if not gate.bss_ok:
                bss_str = (
                    f" ({gate.engine2_bss_pct:+.2f}%)"
                    if gate.engine2_bss_pct is not None
                    else ""
                )
                if gate.engine2_bss_samples < gate.engine2_bss_target:
                    missing.append(
                        f"引擎二 BSS 样本 {gate.engine2_bss_samples}/{gate.engine2_bss_target}{bss_str}"
                    )
                else:
                    missing.append(f"引擎二 BSS{bss_str} 未大于 0%")
            if not gate.drawdown_ok:
                missing.append("回撤超限")
            accent = AMBER if gate.passed_count >= 2 else RED
            tint = "rgba(245, 158, 11, 0.12)" if gate.passed_count >= 2 else "rgba(239, 68, 68, 0.12)"
            self._banner.setStyleSheet(
                f"QFrame#GateBanner {{ background: {tint}; border: 1.5px solid {accent}; border-radius: 10px; }}"
            )
            self._banner_title.setText(
                f"⛔ 尚未达到实盘通关标准（已通过 {gate.passed_count}/4 项）· 保持影子盘验真"
            )
            self._banner_title.setStyleSheet(f"color: {accent}; font-size: 16px; font-weight: 700; border: none;")
            self._banner_sub.setText(
                f"未达标项：{' · '.join(missing)} ｜ 引擎三双边 MERGE 独立运行于 $100 虚拟沙盒，不计入实盘门禁"
            )
            self._banner_score.setText(f"{gate.passed_count} / 4")
            self._banner_score.setStyleSheet(
                f"color: {accent}; font-size: 28px; font-weight: 800; "
                "font-family: 'Cascadia Mono', 'Consolas', monospace; border: none;"
            )

        # 2. KPI Cards
        settled_pct = (gate.settled_count / max(1, gate.settled_target)) * 100.0
        self._card_settled.update_state(
            value_text=f"{gate.settled_count} / {gate.settled_target}",
            sub_text=f"已完成 {min(100.0, settled_pct):.0f}% · 目标 ≥ {gate.settled_target} 笔结算",
            progress_pct=settled_pct,
            status="PASS" if gate.settled_ok else "WARN",
            badge_text="已达标" if gate.settled_ok else "累计中",
        )

        realized_pnl = float(
            summary.get("realized_pnl_usd", gate.total_pnl_usd - gate.unrealized_pnl_usd)
            or 0.0
        )
        unrealized_pnl = float(
            summary.get("unrealized_pnl_usd", gate.unrealized_pnl_usd) or 0.0
        )
        total_pnl = float(summary.get("total_pnl_usd", gate.total_pnl_usd) or 0.0)
        pnl_status = "PASS" if gate.net_pnl_ok else ("FAIL" if gate.net_pnl_usd < -2.0 else "WARN")
        pnl_bar = 50.0 + (gate.net_pnl_usd / 12.0) * 50.0
        self._card_pnl.update_state(
            value_text=_fmt_signed_usd(gate.net_pnl_usd),
            sub_text=(
                f"已实现 {_fmt_signed_usd(realized_pnl)} | "
                f"未实现 {_fmt_signed_usd(unrealized_pnl)} | "
                f"总盈亏 {_fmt_signed_usd(total_pnl)}"
            ),
            progress_pct=100.0 if gate.net_pnl_ok else max(5.0, pnl_bar),
            status=pnl_status,
            badge_text="已达标" if gate.net_pnl_ok else ("亏损" if gate.net_pnl_usd < 0 else "持平"),
        )
        self._card_pnl.setToolTip(
            "实盘门禁采用保守净收益口径：min(已实现盈亏, 总盈亏) > $0.00。\n"
            f"当前：已实现 {_fmt_signed_usd(realized_pnl)} · 未实现 {_fmt_signed_usd(unrealized_pnl)} · "
            f"总盈亏 {_fmt_signed_usd(total_pnl)} ⇒ 门禁考核值 {_fmt_signed_usd(gate.net_pnl_usd)}\n"
            "（防止账面浮盈虚高掩盖真实已实现亏损，也防止用未实现浮亏掩耳盗铃；仅统计引擎一+二）"
        )

        bss_target = max(1, int(getattr(gate, "engine2_bss_target", 30) or 30))
        sample_pct = min(100.0, (gate.engine2_bss_samples / bss_target) * 100.0)
        if gate.engine2_bss_pct is None or gate.engine2_bss_samples == 0:
            self._card_bss.update_state(
                value_text="暂无样本",
                sub_text=f"样本进度 {gate.engine2_bss_samples} / {bss_target} 笔 · 需 ≥{bss_target} 笔且 >0%",
                progress_pct=sample_pct,
                status="WARN",
                badge_text=f"{gate.engine2_bss_samples}/{bss_target}",
            )
        else:
            bss_val = gate.engine2_bss_pct
            if gate.bss_ok:
                bss_status = "PASS"
                bss_badge = "优于市场"
            elif gate.engine2_bss_samples < bss_target:
                bss_status = "WARN"
                bss_badge = f"{gate.engine2_bss_samples}/{bss_target}"
            else:
                bss_status = "FAIL"
                bss_badge = "劣于市场"
            self._card_bss.update_state(
                value_text=f"{bss_val:+.2f}%",
                sub_text=f"样本进度 {gate.engine2_bss_samples} / {bss_target} 笔 · BSS = 1 - BS_model / BS_mkt",
                progress_pct=sample_pct,
                status=bss_status,
                badge_text=bss_badge,
            )

        dd_ratio = gate.max_drawdown_pct / max(0.1, gate.max_drawdown_limit_pct)
        dd_status = "PASS" if (gate.drawdown_ok and dd_ratio < 0.75) else ("WARN" if gate.drawdown_ok else "FAIL")
        self._card_dd.update_state(
            value_text=f"{gate.max_drawdown_pct:.2f}%",
            sub_text=f"硬上限 {gate.max_drawdown_limit_pct:.1f}% · 越低越稳健",
            progress_pct=min(100.0, dd_ratio * 100.0),
            status=dd_status,
            badge_text="安全" if dd_status == "PASS" else ("偏高" if dd_status == "WARN" else "超限"),
        )

        # 3. Equity Curve
        self._refresh_equity_chart(db, summary)

        # 4. Tables
        self._refresh_engine_table(db, summary, gate)
        self._refresh_bss_table(db)

    def _refresh_equity_chart(self, db: TerminalDB, summary: dict) -> None:
        cfg = db.load_risk_config()
        baseline = float(cfg.initial_bankroll_usd or 100.0)
        snaps = db.get_equity_curve(limit=2000)

        equity = float(summary.get("equity_usd", baseline))
        cash = float(summary.get("cash_usd", baseline))
        reserved = float(summary.get("reserved_usd", 0.0))
        self._eq_meta.setText(
            f"权益 ${equity:.2f}  ·  现金 ${cash:.2f}  ·  挂单冻结 ${reserved:.2f}  ·  基准线 ${baseline:.2f}"
        )

        self._baseline.setValue(baseline)
        self._baseline.label.setFormat(f"${baseline:.0f} 基准")

        xs: list[float] = []
        ys: list[float] = []
        for s in snaps:
            ep = _parse_epoch_ts(str(s.get("ts", "")))
            if ep is None:
                continue
            xs.append(ep)
            ys.append(float(s.get("equity_usd", baseline)))

        now_epoch = float(dt.datetime.now(dt.timezone.utc).timestamp())
        if not xs:
            xs = [now_epoch - 60.0, now_epoch]
            ys = [baseline, equity]
            self._eq_empty.setVisible(True)
            self._eq_empty.setPos(now_epoch - 30.0, baseline)
        else:
            if now_epoch > xs[-1]:
                xs.append(now_epoch)
                ys.append(equity)
            self._eq_empty.setVisible(False)

        latest = ys[-1] if ys else baseline
        color = GREEN if latest >= baseline else RED
        fill_c = QColor(color)
        fill_c.setAlpha(38)
        self._eq_curve.setData(xs, ys, pen=pg.mkPen(color, width=2.3), fillLevel=baseline, brush=pg.mkBrush(fill_c))

        ymin = min(min(ys), baseline)
        ymax = max(max(ys), baseline)
        pad = max(1.0, (ymax - ymin) * 0.25)
        self._plot.setYRange(ymin - pad, ymax + pad, padding=0)
        x_min = xs[0]
        x_max = max(xs[-1], x_min + 60.0)
        self._plot.setXRange(x_min, x_max, padding=0.02)

    def _refresh_engine_table(self, db: TerminalDB, summary: dict, gate: GateStatus) -> None:
        raw_stats = summary.get("engine_stats")
        engines = [ENGINE_METAR_ARB, ENGINE_WEATHER_MAKER, ENGINE_MERGE_SANDBOX]
        stats: dict[str, dict] = {}

        if isinstance(raw_stats, dict) and raw_stats:
            for e in engines:
                src = raw_stats.get(e) or {}
                stats[e] = {
                    "fills": int(src.get("trades", 0) or 0),
                    "wins": int(src.get("wins", 0) or 0),
                    "losses": int(src.get("losses", 0) or 0),
                    "merges": int(src.get("merges", 0) or 0),
                    "one_leg": int(src.get("one_legged", 0) or 0),
                    "fees": float(src.get("fees_usd", 0.0) or 0.0),
                    "pnl": float(src.get("pnl_usd", 0.0) or 0.0),
                }
        else:
            positions = db.get_positions(limit=2000)
            stats = {
                e: {"fills": 0, "wins": 0, "losses": 0, "merges": 0, "one_leg": 0, "fees": 0.0, "pnl": 0.0, "_m": set()}
                for e in engines
            }
            for p in positions:
                eng = p.get("engine", "")
                if eng not in stats:
                    continue
                st = stats[eng]
                st["fills"] += 1
                status = p.get("status", "")
                if status == "WON":
                    st["wins"] += 1
                elif status == "LOST":
                    st["losses"] += 1
                elif status == "MERGED":
                    st["_m"].add(p.get("pair_group_id") or f"{p.get('condition_id')}:{p.get('closed_at')}")
                elif status in ("ONE_LEGGED_EXPOSED", "UNWOUND"):
                    st["one_leg"] += 1
                st["fees"] += float(p.get("entry_fee_usd", 0.0) or 0.0) + float(p.get("exit_fee_usd", 0.0) or 0.0)
                st["pnl"] += float(p.get("pnl_usd", 0.0) or 0.0)
            for st in stats.values():
                st["merges"] = len(st.pop("_m"))

        live_gate_engines = [ENGINE_METAR_ARB, ENGINE_WEATHER_MAKER]
        gate_total = {"fills": 0, "wins": 0, "losses": 0, "merges": 0, "one_leg": 0, "fees": 0.0, "pnl": 0.0}
        rows = []
        for e in live_gate_engines:
            st = stats[e]
            rows.append((ENGINE_LABELS_CN.get(e, e), st, False, e))
            for k in gate_total:
                gate_total[k] += st[k]
        rows.append(("实盘门禁合计 (E1+E2)", gate_total, True, "TOTAL"))

        sb_st = dict(stats[ENGINE_MERGE_SANDBOX])
        if hasattr(gate, "sandbox_pnl_usd") and abs(float(gate.sandbox_pnl_usd)) > 1e-6 and abs(sb_st["pnl"]) <= 1e-6:
            sb_st["pnl"] = float(gate.sandbox_pnl_usd)
        sandbox_pnl_disp = float(getattr(gate, "sandbox_pnl_usd", sb_st["pnl"]) or sb_st["pnl"])
        self._sandbox_note.setText(
            f"引擎三独立沙盒 (${SANDBOX_INITIAL_BANKROLL_USD:.0f}虚拟本金·不计入门禁): {_fmt_signed_usd(sandbox_pnl_disp)}"
        )
        rows.append((f"{ENGINE_LABELS_CN[ENGINE_MERGE_SANDBOX]} (独立虚拟$100·不计入门禁)", sb_st, False, ENGINE_MERGE_SANDBOX))

        self._eng_table.setRowCount(len(rows))
        eng_colors = {
            ENGINE_METAR_ARB: GREEN,
            ENGINE_WEATHER_MAKER: CYAN,
            ENGINE_MERGE_SANDBOX: PURPLE,
        }
        mono = QFont("Cascadia Mono", 9)
        for r, (label, st, is_total, tag) in enumerate(rows):
            vals = [
                label,
                str(st["fills"]),
                f"{st['wins']}/{st['losses']}",
                str(st["merges"]),
                str(st["one_leg"]),
                f"${st['fees']:.2f}",
                _fmt_signed_usd(float(st["pnl"])),
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                item.setTextAlignment(
                    (Qt.AlignmentFlag.AlignLeft if c == 0 else Qt.AlignmentFlag.AlignRight)
                    | Qt.AlignmentFlag.AlignVCenter
                )
                if c > 0:
                    item.setFont(mono)
                if is_total:
                    f = item.font()
                    f.setBold(True)
                    item.setFont(f)
                if c == 0 and tag in eng_colors:
                    item.setForeground(QColor(eng_colors[tag]))
                elif c == 4 and st["one_leg"] > 0:
                    item.setForeground(QColor(AMBER))
                elif c == 6:
                    item.setForeground(QColor(GREEN if st["pnl"] > 1e-6 else (RED if st["pnl"] < -1e-6 else TEXT_MUTED)))
                self._eng_table.setItem(r, c, item)

    def _refresh_bss_table(self, db: TerminalDB) -> None:
        samples = db.get_bss_samples(engine=ENGINE_WEATHER_MAKER, settled_only=True)
        n = len(samples)
        if n > 0:
            bs_m = sum((float(s["p_model"]) - int(s["outcome"])) ** 2 for s in samples) / n
            bs_k = sum((float(s["p_market"]) - int(s["outcome"])) ** 2 for s in samples) / n
            self._bss_meta.setText(f"已结算样本: {n}  ·  BS_m: {bs_m:.4f}  ·  BS_mkt: {bs_k:.4f}")
        else:
            self._bss_meta.setText("已结算样本: 0  ·  BS_m: --  ·  BS_mkt: --")

        bins = [
            ("0-20%", 0.0, 0.2),
            ("20-40%", 0.2, 0.4),
            ("40-60%", 0.4, 0.6),
            ("60-80%", 0.6, 0.8),
            ("80-100%", 0.8, 1.01),
        ]
        self._bss_table.setRowCount(len(bins))
        mono = QFont("Cascadia Mono", 9)
        for r, (name, lo, hi) in enumerate(bins):
            bucket = [s for s in samples if lo <= float(s["p_model"]) < hi]
            cnt = len(bucket)
            if cnt > 0:
                avg_p = sum(float(s["p_model"]) for s in bucket) / cnt
                actual = sum(int(s["outcome"]) for s in bucket) / cnt
                diff = actual - avg_p
                avg_txt = f"{avg_p * 100:.1f}%"
                act_txt = f"{actual * 100:.1f}%"
                diff_txt = f"{diff * 100:+.1f}%"
                diff_color = GREEN if abs(diff) < 0.08 else (AMBER if abs(diff) < 0.16 else RED)
            else:
                avg_txt = "--"
                act_txt = "--"
                diff_txt = "--"
                diff_color = TEXT_MUTED

            for c, txt in enumerate([name, str(cnt), avg_txt, act_txt, diff_txt]):
                item = QTableWidgetItem(txt)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setFont(mono)
                if c == 4:
                    item.setForeground(QColor(diff_color))
                elif cnt == 0 and c > 0:
                    item.setForeground(QColor(TEXT_MUTED))
                self._bss_table.setItem(r, c, item)
