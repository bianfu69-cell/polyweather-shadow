"""Orders, positions (one-legged exposure monitor), and broker-grade audit ledger."""

from __future__ import annotations

import csv
import datetime as dt
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from polyweather.config import ENGINE_MERGE_SANDBOX, ENGINE_METAR_ARB, ENGINE_WEATHER_MAKER
from polyweather.storage.db import TerminalDB
from polyweather.ui.theme import (
    AMBER,
    BG_ELEVATED,
    BORDER,
    CYAN,
    GREEN,
    PURPLE,
    RED,
    TEXT_DIM,
    TEXT_MUTED,
    TEXT_PRIMARY,
    make_mono_font,
    make_ui_font,
)

_ENGINE_SHORT_CN = {
    ENGINE_METAR_ARB: "METAR套利",
    ENGINE_WEATHER_MAKER: "气象Maker",
    ENGINE_MERGE_SANDBOX: "MERGE沙盒",
    "SYSTEM": "系统",
}

_ACTION_OPTIONS = [
    ("ALL", "全部动作"),
    ("PLACE_MAKER", "PLACE_MAKER"),
    ("PLACE_TAKER", "PLACE_TAKER"),
    ("FILL_MAKER", "FILL_MAKER"),
    ("FILL_TAKER", "FILL_TAKER"),
    ("CANCEL", "CANCEL"),
    ("EXPIRE", "EXPIRE"),
    ("REJECT", "REJECT"),
    ("ONE_LEGGED", "ONE_LEGGED"),
    ("UNWIND", "UNWIND"),
    ("MERGE", "MERGE"),
    ("SETTLE_WON", "SETTLE_WON"),
    ("SETTLE_LOST", "SETTLE_LOST"),
    ("KILL_SWITCH", "KILL_SWITCH"),
    ("DAILY_CB", "DAILY_CB"),
    ("SYSTEM", "SYSTEM"),
]

_CASH_OUTFLOW_ACTIONS = {"PLACE_MAKER", "PLACE_TAKER", "FILL_TAKER"}


def _lookup_book(book_store: Any, token_id: str):
    if book_store is None or not token_id:
        return None
    for attr in ("get_book", "get_snapshot", "get"):
        fn = getattr(book_store, attr, None)
        if callable(fn):
            try:
                res = fn(token_id)
                if res is not None:
                    return res
            except Exception:
                pass
    try:
        return book_store[token_id]
    except Exception:
        return None


def _short_ts(iso_str: str) -> str:
    if not iso_str:
        return "--"
    try:
        parsed = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%m-%d %H:%M:%S")
    except Exception:
        return iso_str.replace("T", " ")[:19]


def _engine_color(engine: str) -> str:
    return {
        ENGINE_METAR_ARB: PURPLE,
        ENGINE_WEATHER_MAKER: CYAN,
        ENGINE_MERGE_SANDBOX: AMBER,
    }.get(engine, TEXT_MUTED)


def _mode_display(engine: str, raw_mode: str) -> tuple[str, str]:
    if engine == ENGINE_MERGE_SANDBOX:
        return "SANDBOX", AMBER
    m = (raw_mode or "SHADOW").strip().upper()
    if m == "LIVE":
        return "LIVE", RED
    return "SHADOW", CYAN


def _pill(text: str, fg: str, bg: str, bd: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setFont(make_ui_font(8, bold=True))
    lbl.setStyleSheet(
        f"color: {fg}; background-color: {bg}; border: 1px solid {bd}; "
        f"border-radius: 4px; padding: 2px 8px;"
    )
    return lbl


class OrdersLedgerWidget(QWidget):
    """3-tab execution monitor: open orders, positions/one-legged risk, and CSV audit ledger."""

    cancel_order_requested = Signal(str)
    manual_merge_requested = Signal(str)  # emits condition_id
    manual_close_requested = Signal(str)  # emits pos_id

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last_db: TerminalDB | None = None
        self._last_book_store: Any = None
        self._cached_ledger_rows: list[dict[str, Any]] = []
        self._order_row_meta: list[tuple[str, bool]] = []
        self._pos_row_meta: list[tuple[str, bool]] = []
        self._cloud_readonly: bool = False

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        self._tabs = QTabWidget()
        self._tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self._tabs)

        self._tabs.addTab(self._build_open_orders_tab(), "当前委托挂单 (OPEN_ORDER)")
        self._tabs.addTab(self._build_positions_tab(), "持仓与瘸腿监控")
        self._tabs.addTab(self._build_ledger_tab(), "券商级审计流水")

    # ------------------------------------------------------------------
    # Tab 1: Open Orders
    # ------------------------------------------------------------------
    def _build_open_orders_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._lbl_ord_count = _pill("活跃挂单: 0", CYAN, "rgba(56,189,248,0.14)", "rgba(56,189,248,0.5)")
        self._lbl_ord_frozen = _pill("冻结资金: $0.00", TEXT_PRIMARY, BG_ELEVATED, BORDER)
        bar.addWidget(self._lbl_ord_count)
        bar.addWidget(self._lbl_ord_frozen)
        bar.addStretch(1)

        self._chk_ord_history = QCheckBox("含已结束委托")
        self._chk_ord_history.toggled.connect(self._reload_visible_tab)
        bar.addWidget(self._chk_ord_history)
        lay.addLayout(bar)

        cols = ["时间", "模式", "引擎", "城市/档位", "方向", "挂单价¢", "份额", "排队进度", "冻结$", "过期时间", "操作"]
        self._orders_table = QTableWidget(0, len(cols))
        self._orders_table.setHorizontalHeaderLabels(cols)
        self._orders_table.verticalHeader().setVisible(False)
        self._orders_table.setAlternatingRowColors(True)
        self._orders_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._orders_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._orders_table.verticalHeader().setDefaultSectionSize(30)

        hh = self._orders_table.horizontalHeader()
        for c in (0, 1, 2, 4, 5, 6, 8, 9):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(7, QHeaderView.ResizeMode.Fixed)
        self._orders_table.setColumnWidth(7, 165)
        hh.setSectionResizeMode(10, QHeaderView.ResizeMode.Fixed)
        self._orders_table.setColumnWidth(10, 74)

        lay.addWidget(self._orders_table, 1)
        return tab

    # ------------------------------------------------------------------
    # Tab 2: Positions & One-Legged Monitor
    # ------------------------------------------------------------------
    def _build_positions_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._lbl_pos_count = _pill("持仓数: 0", CYAN, "rgba(56,189,248,0.14)", "rgba(56,189,248,0.5)")
        self._lbl_leg_alert = _pill("单边瘸腿: 0", GREEN, "rgba(0,200,150,0.14)", "rgba(0,200,150,0.5)")
        self._lbl_pos_cost = _pill("成本占用: $0.00", TEXT_PRIMARY, BG_ELEVATED, BORDER)
        self._lbl_pos_upnl = _pill("合计浮盈: $0.00", TEXT_PRIMARY, BG_ELEVATED, BORDER)
        bar.addWidget(self._lbl_pos_count)
        bar.addWidget(self._lbl_leg_alert)
        bar.addWidget(self._lbl_pos_cost)
        bar.addWidget(self._lbl_pos_upnl)
        bar.addStretch(1)

        self._chk_pos_history = QCheckBox("显示历史已平仓")
        self._chk_pos_history.toggled.connect(self._reload_visible_tab)
        bar.addWidget(self._chk_pos_history)
        lay.addLayout(bar)

        cols = ["开仓时间", "模式", "引擎", "城市/档位", "方向", "份额", "成本价¢", "现价¢", "浮盈$", "状态", "操作"]
        self._pos_table = QTableWidget(0, len(cols))
        self._pos_table.setHorizontalHeaderLabels(cols)
        self._pos_table.verticalHeader().setVisible(False)
        self._pos_table.setAlternatingRowColors(True)
        self._pos_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._pos_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._pos_table.verticalHeader().setDefaultSectionSize(31)

        hh = self._pos_table.horizontalHeader()
        for c in (0, 1, 2, 4, 5, 6, 7, 8, 9):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(10, QHeaderView.ResizeMode.Fixed)
        self._pos_table.setColumnWidth(10, 148)

        lay.addWidget(self._pos_table, 1)
        return tab

    # ------------------------------------------------------------------
    # Tab 3: Audit Ledger
    # ------------------------------------------------------------------
    def _build_ledger_tab(self) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(8)

        lbl_e = QLabel("引擎:")
        lbl_e.setStyleSheet(f"color: {TEXT_MUTED};")
        self._cmb_engine = QComboBox()
        self._cmb_engine.addItem("全部引擎", "ALL")
        self._cmb_engine.addItem("引擎一 · METAR 套利", ENGINE_METAR_ARB)
        self._cmb_engine.addItem("引擎二 · 气象 Maker", ENGINE_WEATHER_MAKER)
        self._cmb_engine.addItem("引擎三 · MERGE 沙盒", ENGINE_MERGE_SANDBOX)
        self._cmb_engine.addItem("系统风控", "SYSTEM")
        self._cmb_engine.currentIndexChanged.connect(self._refresh_ledger_only)

        lbl_a = QLabel("动作:")
        lbl_a.setStyleSheet(f"color: {TEXT_MUTED};")
        self._cmb_action = QComboBox()
        for val, label in _ACTION_OPTIONS:
            self._cmb_action.addItem(label, val)
        self._cmb_action.currentIndexChanged.connect(self._refresh_ledger_only)

        self._lbl_ledger_count = _pill("共 0 条", TEXT_MUTED, BG_ELEVATED, BORDER)

        btn_csv = QPushButton("导出 CSV")
        btn_csv.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_csv.clicked.connect(self._export_csv)

        bar.addWidget(lbl_e)
        bar.addWidget(self._cmb_engine)
        bar.addWidget(lbl_a)
        bar.addWidget(self._cmb_action)
        bar.addWidget(self._lbl_ledger_count)
        bar.addStretch(1)
        bar.addWidget(btn_csv)
        lay.addLayout(bar)

        cols = [
            "时间",
            "引擎",
            "动作",
            "城市",
            "档位",
            "方向",
            "份额",
            "价格¢",
            "资金变动$",
            "手续费$",
            "实现盈亏$",
            "现金余额$",
            "说明",
        ]
        self._ledger_table = QTableWidget(0, len(cols))
        self._ledger_table.setHorizontalHeaderLabels(cols)
        self._ledger_table.verticalHeader().setVisible(False)
        self._ledger_table.setAlternatingRowColors(True)
        self._ledger_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._ledger_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._ledger_table.verticalHeader().setDefaultSectionSize(25)

        hh = self._ledger_table.horizontalHeader()
        for i in range(12):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(12, QHeaderView.ResizeMode.Stretch)

        lay.addWidget(self._ledger_table, 1)
        return tab

    # ------------------------------------------------------------------
    # Public Refresh API
    # ------------------------------------------------------------------
    def refresh_from_db(self, db: TerminalDB, book_store: Any = None) -> None:
        self._last_db = db
        if book_store is not None:
            self._last_book_store = book_store
        if db is None:
            return
        cur = self._tabs.currentIndex()
        if cur == 0:
            self._refresh_orders(db)
        elif cur == 1:
            self._refresh_positions(db, self._last_book_store)
        elif cur == 2:
            self._refresh_ledger(db)

    def _on_tab_changed(self, _index: int) -> None:
        self._reload_visible_tab()

    def _reload_visible_tab(self) -> None:
        if self._last_db is not None:
            self.refresh_from_db(self._last_db, self._last_book_store)

    def set_cloud_readonly_mode(self, cloud_active: bool) -> None:
        self._cloud_readonly = bool(cloud_active)
        ro = self._cloud_readonly

        for r in range(self._orders_table.rowCount()):
            wrap = self._orders_table.cellWidget(r, 10)
            if wrap is None:
                continue
            for btn in wrap.findChildren(QPushButton):
                if ro:
                    btn.setEnabled(False)
                    btn.setToolTip("云端统一账本只读模式：禁止在本地撤单")
                else:
                    btn.setEnabled(True)
                    btn.setToolTip("撤销此未成交挂单")

        for r in range(self._pos_table.rowCount()):
            wrap = self._pos_table.cellWidget(r, 10)
            if wrap is None:
                continue
            for btn in wrap.findChildren(QPushButton):
                role = btn.property("btn_role")
                if role == "merge":
                    if ro:
                        btn.setEnabled(False)
                        btn.setToolTip("云端统一账本只读模式：禁止在本地合并持仓")
                    else:
                        btn.setEnabled(bool(btn.property("can_merge")))
                        btn.setToolTip("双边 MERGE 合并为 $1.00 现金（需同一 condition_id 同时持有 YES 与 NO）")
                elif role == "close":
                    if ro:
                        btn.setEnabled(False)
                        btn.setToolTip("云端统一账本只读模式：禁止在本地平仓")
                    else:
                        btn.setEnabled(True)
                        btn.setToolTip("按当前最优买价手动市价平仓")

    def _refresh_ledger_only(self) -> None:
        if self._last_db is not None and self._tabs.currentIndex() == 2:
            self._refresh_ledger(self._last_db)

    # ------------------------------------------------------------------
    # Cell-widget reuse helpers
    # ------------------------------------------------------------------
    def _on_cancel_btn_clicked(self) -> None:
        btn = self.sender()
        if btn is not None:
            oid = str(btn.property("order_id") or "")
            if oid:
                self.cancel_order_requested.emit(oid)

    def _on_merge_btn_clicked(self) -> None:
        btn = self.sender()
        if btn is not None:
            cid = str(btn.property("condition_id") or "")
            if cid:
                self.manual_merge_requested.emit(cid)

    def _on_close_btn_clicked(self) -> None:
        btn = self.sender()
        if btn is not None:
            pid = str(btn.property("pos_id") or "")
            if pid:
                self.manual_close_requested.emit(pid)

    @staticmethod
    def _configure_order_pbar(
        pbar: QProgressBar,
        status: str,
        order_type: str,
        q_init: float,
        q_ahead: float,
    ) -> None:
        if status != "OPEN_ORDER":
            pbar.setValue(100 if status == "FILLED" else 0)
            pbar.setFormat(status)
            color = GREEN if status == "FILLED" else TEXT_DIM
            pbar.setStyleSheet(f"QProgressBar::chunk {{ background-color: {color}; }}")
            pbar.setToolTip("")
        elif order_type == "TAKER":
            pbar.setValue(100)
            pbar.setFormat("TAKER 即时撮合")
            pbar.setStyleSheet(f"QProgressBar::chunk {{ background-color: {PURPLE}; }}")
            pbar.setToolTip("")
        elif q_init > 0:
            done = max(0.0, q_init - q_ahead)
            pct = int(max(0.0, min(100.0, (done / q_init) * 100.0)))
            pbar.setValue(pct)
            pbar.setFormat(f"余 {q_ahead:.1f}份 ({pct}%)")
            pbar.setStyleSheet("")
            pbar.setToolTip(f"初始前方排队: {q_init:.1f} 份 | 当前剩余排队: {q_ahead:.1f} 份")
        else:
            pbar.setValue(100)
            pbar.setFormat("队首 (0.0份)")
            pbar.setStyleSheet(f"QProgressBar::chunk {{ background-color: {GREEN}; }}")
            pbar.setToolTip("位于买单队列最前方")

    # ------------------------------------------------------------------
    # Renderers
    # ------------------------------------------------------------------
    def _refresh_orders(self, db: TerminalDB) -> None:
        show_hist = self._chk_ord_history.isChecked()
        orders = db.get_orders(statuses=None if show_hist else ("OPEN_ORDER",), limit=250)

        open_orders = [o for o in orders if o.get("status") == "OPEN_ORDER"]
        frozen_usd = sum(float(o.get("reserved_usd", 0.0) or 0.0) for o in open_orders)
        self._lbl_ord_count.setText(f"活跃挂单: {len(open_orders)}")
        self._lbl_ord_frozen.setText(f"冻结资金: ${frozen_usd:.2f}")
        self._tabs.setTabText(
            0, f"当前委托挂单 ({len(open_orders)})" if open_orders else "当前委托挂单 (OPEN_ORDER)"
        )

        self._orders_table.setRowCount(len(orders))
        new_meta: list[tuple[str, bool]] = []
        mono = make_mono_font(8)
        mono_b = make_mono_font(8, bold=True)

        for r, o in enumerate(orders):
            status = str(o.get("status", ""))
            engine = str(o.get("engine", ""))
            mode_txt, mode_col = _mode_display(engine, str(o.get("mode", "SHADOW")))
            side = str(o.get("side", ""))
            order_id = str(o.get("order_id", ""))
            order_type = str(o.get("order_type", ""))
            limit_px = float(o.get("limit_price", 0.0) or 0.0)
            shares = float(o.get("shares", 0.0) or 0.0)
            reserved = float(o.get("reserved_usd", 0.0) or 0.0)
            q_ahead = float(o.get("queue_ahead_shares", 0.0) or 0.0)
            q_init = float(o.get("queue_initial_shares", 0.0) or 0.0)
            is_open = status == "OPEN_ORDER"

            self._set_cell(self._orders_table, r, 0, _short_ts(str(o.get("created_at", ""))), mono, Qt.AlignmentFlag.AlignCenter, TEXT_MUTED)
            self._set_cell(self._orders_table, r, 1, mode_txt, mono_b, Qt.AlignmentFlag.AlignCenter, mode_col)
            self._set_cell(self._orders_table, r, 2, _ENGINE_SHORT_CN.get(engine, engine), make_ui_font(8, bold=True), Qt.AlignmentFlag.AlignCenter, _engine_color(engine))
            self._set_cell(self._orders_table, r, 3, f"{o.get('city', '')} · {o.get('bucket_label', '')}", make_ui_font(8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY)
            side_col = GREEN if side == "YES" else RED
            self._set_cell(self._orders_table, r, 4, f"{side} ({order_type})", mono_b, Qt.AlignmentFlag.AlignCenter, side_col)
            self._set_cell(self._orders_table, r, 5, f"{limit_px * 100:.1f}", mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY)
            self._set_cell(self._orders_table, r, 6, f"{shares:.1f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY)

            same_row = (
                r < len(self._order_row_meta)
                and self._order_row_meta[r] == (order_id, is_open)
            )
            pbar = self._orders_table.cellWidget(r, 7) if same_row else None
            if not isinstance(pbar, QProgressBar):
                pbar = QProgressBar()
                pbar.setRange(0, 100)
                pbar.setFixedHeight(20)
                self._orders_table.setCellWidget(r, 7, pbar)
            self._configure_order_pbar(pbar, status, order_type, q_init, q_ahead)

            self._set_cell(self._orders_table, r, 8, f"${reserved:.2f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, AMBER if is_open else TEXT_MUTED)
            self._set_cell(self._orders_table, r, 9, _short_ts(str(o.get("expires_at", ""))), mono, Qt.AlignmentFlag.AlignCenter, TEXT_MUTED)

            if is_open:
                btn = None
                if same_row:
                    wrap = self._orders_table.cellWidget(r, 10)
                    btn = wrap.findChild(QPushButton) if wrap is not None else None
                    if btn is not None:
                        btn.setProperty("order_id", order_id)
                if not same_row or btn is None:
                    wrap = QWidget()
                    wl = QHBoxLayout(wrap)
                    wl.setContentsMargins(4, 2, 4, 2)
                    wl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    btn = QPushButton("撤单")
                    btn.setObjectName("miniDangerBtn")
                    btn.setProperty("order_id", order_id)
                    btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn.clicked.connect(self._on_cancel_btn_clicked)
                    wl.addWidget(btn)
                    self._orders_table.setCellWidget(r, 10, wrap)
                if self._cloud_readonly:
                    btn.setEnabled(False)
                    btn.setToolTip("云端统一账本只读模式：禁止在本地撤单")
                else:
                    btn.setEnabled(True)
                    btn.setToolTip("撤销此未成交挂单")
            else:
                if self._orders_table.cellWidget(r, 10) is not None:
                    self._orders_table.removeCellWidget(r, 10)
                self._set_cell(self._orders_table, r, 10, status, mono, Qt.AlignmentFlag.AlignCenter, TEXT_DIM)

            new_meta.append((order_id, is_open))

        self._order_row_meta = new_meta

    def _refresh_positions(self, db: TerminalDB, book_store: Any) -> None:
        show_hist = self._chk_pos_history.isChecked()
        positions = db.get_positions(
            statuses=None if show_hist else ("OPEN", "ONE_LEGGED_EXPOSED"),
            limit=300,
        )

        open_list = [p for p in positions if p.get("status") in ("OPEN", "ONE_LEGGED_EXPOSED")]
        active_sides_by_cid: dict[str, set[str]] = {}
        for p in open_list:
            cid = str(p.get("condition_id", "") or "")
            side = str(p.get("side", "") or "").upper()
            if cid and side in ("YES", "NO"):
                active_sides_by_cid.setdefault(cid, set()).add(side)

        one_legged_cnt = sum(1 for p in open_list if p.get("status") == "ONE_LEGGED_EXPOSED")
        total_cost = sum(
            float(p.get("cost_usd", 0.0) or 0.0)
            for p in open_list
            if p.get("engine") != ENGINE_MERGE_SANDBOX
        )
        total_upnl = 0.0

        self._pos_table.setRowCount(len(positions))
        new_meta: list[tuple[str, bool]] = []
        mono = make_mono_font(8)
        mono_b = make_mono_font(8, bold=True)

        for r, p in enumerate(positions):
            pos_id = str(p.get("pos_id", ""))
            condition_id = str(p.get("condition_id", "") or "")
            status = str(p.get("status", ""))
            engine = str(p.get("engine", ""))
            mode_txt, mode_col = _mode_display(engine, str(p.get("mode", "SHADOW")))
            side = str(p.get("side", ""))
            shares = float(p.get("shares", 0.0) or 0.0)
            entry_px = float(p.get("entry_price", 0.0) or 0.0)
            entry_fee = float(p.get("entry_fee_usd", 0.0) or 0.0)
            is_active = status in ("OPEN", "ONE_LEGGED_EXPOSED")
            is_one_legged = status == "ONE_LEGGED_EXPOSED"
            can_merge = is_active and bool(condition_id) and ({"YES", "NO"}.issubset(active_sides_by_cid.get(condition_id, set())))

            cur_px = float(p["current_price"]) if p.get("current_price") is not None else entry_px
            if is_active:
                bk = _lookup_book(book_store, str(p.get("token_id", "")))
                if bk is not None and bk.best_bid is not None:
                    cur_px = float(bk.best_bid)
                pnl_val = (cur_px - entry_px) * shares - entry_fee
                if engine != ENGINE_MERGE_SANDBOX:
                    total_upnl += pnl_val
            else:
                pnl_val = float(p.get("pnl_usd", 0.0) or 0.0)

            row_tint = None
            if is_one_legged:
                row_tint = QColor(245, 158, 11, 42)
                st_txt, st_col = "⚠ 单边瘸腿", "#FCD34D"
            elif status == "OPEN":
                st_txt, st_col = "持仓中", CYAN
            elif status == "WON":
                st_txt, st_col = "已赢结算", GREEN
            elif status == "LOST":
                st_txt, st_col = "已输结算", RED
            elif status == "MERGED":
                st_txt, st_col = "已合并", GREEN
            elif status == "UNWOUND":
                st_txt, st_col = "已强平", AMBER
            else:
                st_txt, st_col = status, TEXT_MUTED

            pnl_col = GREEN if pnl_val > 1e-6 else (RED if pnl_val < -1e-6 else TEXT_MUTED)
            side_col = GREEN if side == "YES" else RED
            pnl_txt = f"+{pnl_val:.2f}" if pnl_val > 1e-6 else (f"-{abs(pnl_val):.2f}" if pnl_val < -1e-6 else "0.00")

            self._set_cell(self._pos_table, r, 0, _short_ts(str(p.get("opened_at", ""))), mono, Qt.AlignmentFlag.AlignCenter, TEXT_MUTED, row_tint)
            self._set_cell(self._pos_table, r, 1, mode_txt, mono_b, Qt.AlignmentFlag.AlignCenter, mode_col, row_tint)
            self._set_cell(self._pos_table, r, 2, _ENGINE_SHORT_CN.get(engine, engine), make_ui_font(8, bold=True), Qt.AlignmentFlag.AlignCenter, _engine_color(engine), row_tint)
            self._set_cell(self._pos_table, r, 3, f"{p.get('city', '')} · {p.get('bucket_label', '')}", make_ui_font(8, bold=is_one_legged), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY, row_tint)
            self._set_cell(self._pos_table, r, 4, side, mono_b, Qt.AlignmentFlag.AlignCenter, side_col, row_tint)
            self._set_cell(self._pos_table, r, 5, f"{shares:.1f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY, row_tint)
            self._set_cell(self._pos_table, r, 6, f"{entry_px * 100:.1f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_MUTED, row_tint)
            self._set_cell(self._pos_table, r, 7, f"{cur_px * 100:.1f}", mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY, row_tint)
            self._set_cell(self._pos_table, r, 8, pnl_txt, mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, pnl_col, row_tint)
            self._set_cell(self._pos_table, r, 9, st_txt, make_ui_font(8, bold=True), Qt.AlignmentFlag.AlignCenter, st_col, row_tint)

            same_row = (
                r < len(self._pos_row_meta)
                and self._pos_row_meta[r] == (pos_id, is_active)
            )
            if is_active:
                wrap = self._pos_table.cellWidget(r, 10) if same_row else None
                btn_merge = None
                btn_close = None
                if wrap is not None:
                    for b in wrap.findChildren(QPushButton):
                        role = b.property("btn_role")
                        if role == "merge":
                            btn_merge = b
                        elif role == "close":
                            btn_close = b
                if btn_merge is None or btn_close is None:
                    wrap = QWidget()
                    wl = QHBoxLayout(wrap)
                    wl.setContentsMargins(4, 2, 4, 2)
                    wl.setSpacing(4)
                    wl.setAlignment(Qt.AlignmentFlag.AlignCenter)

                    btn_merge = QPushButton("合并")
                    btn_merge.setObjectName("miniGreenBtn")
                    btn_merge.setProperty("btn_role", "merge")
                    btn_merge.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_merge.clicked.connect(self._on_merge_btn_clicked)

                    btn_close = QPushButton("平仓")
                    btn_close.setObjectName("miniDangerBtn")
                    btn_close.setProperty("btn_role", "close")
                    btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_close.clicked.connect(self._on_close_btn_clicked)

                    wl.addWidget(btn_merge)
                    wl.addWidget(btn_close)
                    self._pos_table.setCellWidget(r, 10, wrap)

                btn_merge.setProperty("condition_id", condition_id)
                btn_merge.setProperty("can_merge", can_merge)
                btn_close.setProperty("pos_id", pos_id)
                if self._cloud_readonly:
                    btn_merge.setEnabled(False)
                    btn_merge.setToolTip("云端统一账本只读模式：禁止在本地合并持仓")
                    btn_close.setEnabled(False)
                    btn_close.setToolTip("云端统一账本只读模式：禁止在本地平仓")
                else:
                    btn_merge.setEnabled(can_merge)
                    btn_merge.setToolTip("双边 MERGE 合并为 $1.00 现金（需同一 condition_id 同时持有 YES 与 NO）")
                    btn_close.setEnabled(True)
                    btn_close.setToolTip("按当前最优买价手动市价平仓")
            else:
                if self._pos_table.cellWidget(r, 10) is not None:
                    self._pos_table.removeCellWidget(r, 10)
                self._set_cell(self._pos_table, r, 10, "已结束", mono, Qt.AlignmentFlag.AlignCenter, TEXT_DIM, row_tint)

            new_meta.append((pos_id, is_active))

        self._pos_row_meta = new_meta

        self._lbl_pos_count.setText(f"持仓数: {len(open_list)}")
        if one_legged_cnt > 0:
            self._lbl_leg_alert.setText(f"⚠ 单边瘸腿: {one_legged_cnt}")
            self._lbl_leg_alert.setStyleSheet(
                f"color: #FFFFFF; background-color: rgba(255, 77, 106, 0.85); "
                f"border: 1px solid {RED}; border-radius: 4px; padding: 2px 8px;"
            )
            self._tabs.setTabText(1, f"持仓与瘸腿监控 (⚠ {one_legged_cnt})")
        else:
            self._lbl_leg_alert.setText("单边瘸腿: 0")
            self._lbl_leg_alert.setStyleSheet(
                f"color: {GREEN}; background-color: rgba(0, 200, 150, 0.14); "
                f"border: 1px solid rgba(0, 200, 150, 0.5); border-radius: 4px; padding: 2px 8px;"
            )
            self._tabs.setTabText(1, "持仓与瘸腿监控")

        self._lbl_pos_cost.setText(f"成本占用: ${total_cost:.2f}")
        upnl_col = GREEN if total_upnl > 1e-6 else (RED if total_upnl < -1e-6 else TEXT_PRIMARY)
        upnl_str = f"+${total_upnl:.2f}" if total_upnl > 1e-6 else (f"-${abs(total_upnl):.2f}" if total_upnl < -1e-6 else "$0.00")
        self._lbl_pos_upnl.setText(f"合计浮盈: {upnl_str}")
        self._lbl_pos_upnl.setStyleSheet(
            f"color: {upnl_col}; background-color: {BG_ELEVATED}; border: 1px solid {BORDER}; "
            f"border-radius: 4px; padding: 2px 8px;"
        )

    def _refresh_ledger(self, db: TerminalDB) -> None:
        eng_filter = str(self._cmb_engine.currentData() or "ALL")
        act_filter = str(self._cmb_action.currentData() or "ALL")
        rows = db.get_action_log(engine_filter=eng_filter, action_filter=act_filter, limit=600)
        self._cached_ledger_rows = rows
        self._lbl_ledger_count.setText(f"共 {len(rows)} 条")

        self._ledger_table.setRowCount(len(rows))
        mono = make_mono_font(8)
        mono_b = make_mono_font(8, bold=True)

        for r, row in enumerate(rows):
            engine = str(row.get("engine", ""))
            action = str(row.get("action", ""))
            side = str(row.get("side", ""))
            shares = float(row.get("shares", 0.0) or 0.0)
            price = float(row.get("price", 0.0) or 0.0)
            amt = float(row.get("amount_usd", 0.0) or 0.0)
            fee = float(row.get("fee_usd", 0.0) or 0.0)
            pnl = row.get("pnl_usd", None)
            cash_after = row.get("cash_after", None)

            if action in ("FILL_MAKER", "FILL_TAKER", "SETTLE_WON", "MERGE"):
                act_col = GREEN
            elif action in ("REJECT", "ONE_LEGGED", "KILL_SWITCH", "DAILY_CB", "SETTLE_LOST"):
                act_col = RED
            elif action in ("CANCEL", "EXPIRE", "UNWIND"):
                act_col = AMBER
            else:
                act_col = CYAN

            if abs(amt) <= 1e-9:
                amt_str = "--"
                amt_col = TEXT_DIM
            elif action in _CASH_OUTFLOW_ACTIONS:
                amt_str = f"-${abs(amt):.2f}"
                amt_col = AMBER
            else:
                amt_str = f"+${abs(amt):.2f}"
                amt_col = GREEN

            pnl_str = "--"
            pnl_col = TEXT_DIM
            if pnl is not None:
                pv = float(pnl)
                if pv > 1e-6:
                    pnl_str = f"+${pv:.2f}"
                    pnl_col = GREEN
                elif pv < -1e-6:
                    pnl_str = f"-${abs(pv):.2f}"
                    pnl_col = RED
                else:
                    pnl_str = "$0.00"
                    pnl_col = TEXT_MUTED

            cash_str = f"${float(cash_after):.2f}" if cash_after is not None else "--"

            self._set_cell(self._ledger_table, r, 0, _short_ts(str(row.get("ts", ""))), mono, Qt.AlignmentFlag.AlignCenter, TEXT_MUTED)
            self._set_cell(self._ledger_table, r, 1, _ENGINE_SHORT_CN.get(engine, engine), make_ui_font(8, bold=True), Qt.AlignmentFlag.AlignCenter, _engine_color(engine))
            self._set_cell(self._ledger_table, r, 2, action, mono_b, Qt.AlignmentFlag.AlignCenter, act_col)
            self._set_cell(self._ledger_table, r, 3, str(row.get("city", "")), make_ui_font(8), Qt.AlignmentFlag.AlignCenter, TEXT_PRIMARY)
            self._set_cell(self._ledger_table, r, 4, str(row.get("bucket_label", "")), make_ui_font(8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY)
            self._set_cell(self._ledger_table, r, 5, side, mono_b, Qt.AlignmentFlag.AlignCenter, GREEN if side == "YES" else (RED if side == "NO" else TEXT_MUTED))
            self._set_cell(self._ledger_table, r, 6, f"{shares:.1f}" if shares else "--", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY)
            self._set_cell(self._ledger_table, r, 7, f"{price * 100:.1f}" if price else "--", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY)
            self._set_cell(self._ledger_table, r, 8, amt_str, mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, amt_col)
            self._set_cell(self._ledger_table, r, 9, f"${fee:.3f}" if fee else "$0.00", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, AMBER if fee > 0 else TEXT_DIM)
            self._set_cell(self._ledger_table, r, 10, pnl_str, mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, pnl_col)
            self._set_cell(self._ledger_table, r, 11, cash_str, mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, CYAN)
            self._set_cell(self._ledger_table, r, 12, str(row.get("detail_cn", "")), make_ui_font(8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, TEXT_MUTED)

    @staticmethod
    def _set_cell(
        table: QTableWidget,
        row: int,
        col: int,
        text: str,
        font,
        align,
        color: str,
        bg_tint: QColor | None = None,
    ) -> None:
        it = table.item(row, col)
        if it is None:
            it = QTableWidgetItem()
            table.setItem(row, col, it)
        it.setText(text)
        it.setFont(font)
        it.setTextAlignment(align)
        it.setForeground(QBrush(QColor(color)))
        if bg_tint is not None:
            it.setBackground(QBrush(bg_tint))
        else:
            it.setData(Qt.ItemDataRole.BackgroundRole, None)

    def _export_csv(self) -> None:
        if not self._cached_ledger_rows:
            QMessageBox.information(self, "导出 CSV", "当前筛选条件下没有可导出的审计流水。")
            return
        default_name = f"polyweather_ledger_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        path_str, _ = QFileDialog.getSaveFileName(self, "导出券商级审计流水", default_name, "CSV Files (*.csv)")
        if not path_str:
            return
        target = Path(path_str)
        headers = [
            "ts",
            "engine",
            "action",
            "city",
            "bucket_label",
            "side",
            "shares",
            "price",
            "amount_usd",
            "fee_usd",
            "pnl_usd",
            "cash_after",
            "detail_cn",
        ]
        try:
            with target.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
                writer.writeheader()
                for row in self._cached_ledger_rows:
                    writer.writerow(row)
            QMessageBox.information(self, "导出成功", f"已导出 {len(self._cached_ledger_rows)} 条流水至：\n{target}")
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", f"写入 CSV 失败：\n{exc}")
