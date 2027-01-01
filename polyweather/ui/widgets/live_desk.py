"""3-pane native Qt6 + PyQtGraph live weather trading desk."""

from __future__ import annotations

import datetime as dt
from collections import deque
from typing import Any

import pyqtgraph as pg
from PySide6.QtCore import QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QPainter,
    QPen,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from polyweather.config import (
    ENGINE_LABELS_CN,
    ENGINE_MERGE_SANDBOX,
    ENGINE_METAR_ARB,
    ENGINE_WEATHER_MAKER,
    MIN_ORDER_SHARES,
)
from polyweather.core.models import (
    BucketData,
    OrderBookSnapshot,
    SignalCard,
    TradePrint,
    WeatherEventData,
)
from polyweather.ui.theme import (
    AMBER,
    BG_CARD,
    BG_ELEVATED,
    BG_INPUT,
    BORDER,
    BORDER_BRIGHT,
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

_DEPTH_RATIO_ROLE = Qt.ItemDataRole.UserRole + 10
_DEPTH_SIDE_ROLE = Qt.ItemDataRole.UserRole + 11  # "ASK" | "BID" | "SPREAD"


def _lookup_book(book_store: Any, token_id: str) -> OrderBookSnapshot | None:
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


def _fmt_vol(vol: float) -> str:
    if vol >= 1_000_000:
        return f"${vol / 1_000_000:.2f}M"
    if vol >= 1_000:
        return f"${vol / 1_000:.1f}k"
    return f"${vol:.0f}"


def _fmt_cents(price: float | None) -> str:
    if price is None:
        return "--"
    return f"{price * 100:.1f}"


def _short_bucket_label(label: str) -> str:
    s = (label or "").strip()
    if len(s) <= 10:
        return s
    return s.replace("°C", "C").replace("°F", "F").replace(" or below", "≤").replace(" or higher", "≥")[:10]


def _make_badge(text: str, fg: str, bg: str, border: str, font_pt: int = 8) -> QLabel:
    lbl = QLabel(text)
    lbl.setFont(make_ui_font(font_pt, bold=True))
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setStyleSheet(
        f"color: {fg}; background-color: {bg}; border: 1px solid {border}; "
        f"border-radius: 4px; padding: 1px 6px;"
    )
    return lbl


def _set_badge(lbl: QLabel, text: str, fg: str, bg: str, border: str) -> None:
    lbl.setText(text)
    lbl.setStyleSheet(
        f"color: {fg}; background-color: {bg}; border: 1px solid {border}; "
        f"border-radius: 4px; padding: 1px 6px;"
    )


class _PopupSafeComboBox(QComboBox):
    """QComboBox emitting popup_closed when its dropdown closes."""

    popup_closed = Signal()

    def hidePopup(self) -> None:
        super().hidePopup()
        self.popup_closed.emit()


class _DepthBarDelegate(QStyledItemDelegate):
    """Paints smooth right-aligned L2 orderbook depth bars natively with QPainter."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        ratio = index.data(_DEPTH_RATIO_ROLE)
        side = index.data(_DEPTH_SIDE_ROLE)

        if side == "SPREAD":
            painter.save()
            painter.fillRect(option.rect, QColor("#182234"))
            pen = QPen(QColor(BORDER_BRIGHT), 1)
            painter.setPen(pen)
            painter.drawLine(option.rect.topLeft(), option.rect.topRight())
            painter.drawLine(option.rect.bottomLeft(), option.rect.bottomRight())
            painter.restore()
            super().paint(painter, option, index)
            return

        painter.save()
        painter.fillRect(option.rect, QColor(BG_CARD))
        if ratio is not None and float(ratio) > 0:
            r = max(0.0, min(1.0, float(ratio)))
            w = option.rect.width() * r
            bar_rect = QRectF(option.rect.right() - w, option.rect.top() + 1, w, option.rect.height() - 2)
            if side == "ASK":
                painter.fillRect(bar_rect, QColor(255, 77, 106, 52))
            elif side == "BID":
                painter.fillRect(bar_rect, QColor(0, 200, 150, 50))
        painter.restore()
        super().paint(painter, option, index)


class _EventRowWidget(QWidget):
    """Compact two-line styled row inside the left-pane event QListWidget."""

    def __init__(self, event: WeatherEventData, sig_count: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(5)

        city_lbl = QLabel(event.city or event.title[:12])
        city_lbl.setFont(make_ui_font(9, bold=True))
        city_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; background: transparent;")
        top.addWidget(city_lbl)

        is_high = (event.temp_mode or "HIGH").upper() == "HIGH"
        mode_badge = _make_badge(
            "最高" if is_high else "最低",
            "#FF9EB0" if is_high else "#7DD3FC",
            "rgba(255, 77, 106, 0.16)" if is_high else "rgba(56, 189, 248, 0.16)",
            "rgba(255, 77, 106, 0.55)" if is_high else "rgba(56, 189, 248, 0.55)",
            font_pt=7,
        )
        top.addWidget(mode_badge)
        top.addStretch(1)

        if sig_count > 0:
            sig_badge = _make_badge(
                f"{sig_count} 信号",
                GREEN,
                "rgba(0, 200, 150, 0.16)",
                "rgba(0, 200, 150, 0.65)",
                font_pt=7,
            )
            top.addWidget(sig_badge)

        bot = QHBoxLayout()
        bot.setContentsMargins(0, 0, 0, 0)
        bot.setSpacing(6)

        date_short = event.target_date[5:] if len(event.target_date) >= 10 else event.target_date
        icao_txt = event.icao if event.icao else "非METAR"
        meta_lbl = QLabel(f"{date_short} · {icao_txt}")
        meta_lbl.setFont(make_mono_font(8))
        meta_lbl.setStyleSheet(f"color: {TEXT_MUTED if event.is_metar_official else AMBER}; background: transparent;")
        bot.addWidget(meta_lbl)

        bot.addStretch(1)

        vol_lbl = QLabel(_fmt_vol(event.volume_24h))
        vol_lbl.setFont(make_mono_font(8))
        vol_lbl.setStyleSheet(f"color: {TEXT_DIM}; background: transparent;")
        bot.addWidget(vol_lbl)

        lay.addLayout(top)
        lay.addLayout(bot)


class LiveDeskWidget(QWidget):
    """Main 3-pane live weather trading desk."""

    place_shadow_requested = Signal(str)
    place_live_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._events: list[WeatherEventData] = []
        self._events_by_slug: dict[str, WeatherEventData] = {}
        self._event_tokens_by_slug: dict[str, set[str]] = {}
        self._token_meta: dict[str, tuple[str, str, str]] = {}
        self._signals: list[SignalCard] = []
        self._signals_by_id: dict[str, SignalCard] = {}
        self._book_store: Any = None

        self._selected_slug: str = ""
        self._selected_market_id: str = ""
        self._selected_signal_id: str = ""
        self._user_picked_bucket: bool = False
        self._ladder_side: str = "YES"  # "YES" | "NO"
        self._active_filter: str = "ALL"  # "ALL" | "HIGH" | "LOW" | "SIG"
        self._tape_filter: str = "ALL"  # "BUCKET" | "EVENT" | "ALL"
        self._trades: deque[TradePrint] = deque(maxlen=120)
        self._updating_sig_combo = False
        self._updating_event_list = False
        self._pending_sig_refresh = False
        self._dirty_tape = False
        self._dirty_books = False
        self._pending_book_tokens: set[str] = set()
        self._chart_buckets: list[BucketData] = []
        self._cloud_readonly: bool = False

        self._tape_coalesce_timer = QTimer(self)
        self._tape_coalesce_timer.setSingleShot(True)
        self._tape_coalesce_timer.setInterval(120)
        self._tape_coalesce_timer.timeout.connect(self._flush_tape_repaint)

        self._book_coalesce_timer = QTimer(self)
        self._book_coalesce_timer.setSingleShot(True)
        self._book_coalesce_timer.setInterval(100)
        self._book_coalesce_timer.timeout.connect(self._flush_book_ticks)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1200)
        self._copy_reset_timer.timeout.connect(self._restore_copy_button_text)

        self._build_ui()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(0)

        self._main_split = QSplitter(Qt.Orientation.Horizontal)
        self._main_split.setChildrenCollapsible(False)
        root.addWidget(self._main_split)

        self._main_split.addWidget(self._build_left_pane())
        self._main_split.addWidget(self._build_center_pane())
        self._main_split.addWidget(self._build_right_pane())

        self._main_split.setSizes([215, 580, 325])
        self._main_split.setStretchFactor(0, 0)
        self._main_split.setStretchFactor(1, 3)
        self._main_split.setStretchFactor(2, 1)

    def _build_left_pane(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        panel.setMinimumWidth(180)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(2, 0, 2, 0)
        title = QLabel("活跃气象市场")
        title.setFont(make_ui_font(9, bold=True))
        self._lbl_event_count = QLabel("0 场")
        self._lbl_event_count.setFont(make_mono_font(8))
        self._lbl_event_count.setStyleSheet(f"color: {TEXT_MUTED};")
        hdr.addWidget(title)
        hdr.addStretch(1)
        hdr.addWidget(self._lbl_event_count)
        lay.addLayout(hdr)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("搜索城市 / 机场 / 日期...")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._rebuild_event_list)
        lay.addWidget(self._search_edit)

        chip_row = QHBoxLayout()
        chip_row.setContentsMargins(0, 0, 0, 0)
        chip_row.setSpacing(4)
        self._filter_group = QButtonGroup(self)
        self._filter_group.setExclusive(True)
        for key, label in (("ALL", "全部"), ("HIGH", "最高"), ("LOW", "最低"), ("SIG", "信号")):
            btn = QPushButton(label)
            btn.setObjectName("chipBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("filter_key", key)
            if key == "ALL":
                btn.setChecked(True)
            self._filter_group.addButton(btn)
            chip_row.addWidget(btn)
        self._filter_group.buttonClicked.connect(self._on_filter_clicked)
        lay.addLayout(chip_row)

        self._event_list = QListWidget()
        self._event_list.setUniformItemSizes(False)
        self._event_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self._event_list.itemSelectionChanged.connect(self._on_event_selected)
        lay.addWidget(self._event_list, 1)

        return panel

    def _build_center_pane(self) -> QWidget:
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.setMinimumWidth(380)

        split.addWidget(self._build_metar_banner())
        split.addWidget(self._build_bucket_chart_card())
        split.addWidget(self._build_bucket_table_card())

        split.setSizes([134, 270, 270])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 2)
        split.setStretchFactor(2, 2)
        return split

    def _build_metar_banner(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        card.setMinimumHeight(120)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        # Row 1: Event title + station + official badge + status pills
        row1 = QHBoxLayout()
        row1.setSpacing(6)

        self._lbl_event_title = QLabel("请从左侧选择气象市场")
        self._lbl_event_title.setFont(make_ui_font(10, bold=True))
        self._lbl_event_title.setStyleSheet(f"color: {TEXT_PRIMARY};")
        self._lbl_event_title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        row1.addWidget(self._lbl_event_title, 1)

        self._badge_icao = _make_badge("----", CYAN, "rgba(56,189,248,0.14)", "rgba(56,189,248,0.5)")
        self._badge_official = _make_badge("待加载", TEXT_MUTED, BG_ELEVATED, BORDER)
        self._badge_day_status = _make_badge("--", TEXT_MUTED, BG_ELEVATED, BORDER)
        self._badge_nws = _make_badge("NWS --", TEXT_MUTED, BG_ELEVATED, BORDER)
        for b in (self._badge_icao, self._badge_official, self._badge_day_status, self._badge_nws):
            row1.addWidget(b)
        lay.addLayout(row1)

        # Row 2: Raw METAR strip
        metar_strip = QFrame()
        metar_strip.setObjectName("elevatedCard")
        metar_strip.setStyleSheet(
            f"QFrame#elevatedCard {{ background-color: {BG_INPUT}; border: 1px solid {BORDER}; border-radius: 5px; }}"
        )
        m_lay = QHBoxLayout(metar_strip)
        m_lay.setContentsMargins(8, 4, 8, 4)
        m_lay.setSpacing(8)

        m_tag = QLabel("METAR")
        m_tag.setFont(make_mono_font(8, bold=True))
        m_tag.setStyleSheet(f"color: {CYAN};")
        m_lay.addWidget(m_tag)

        self._lbl_raw_metar = QLabel("暂无实时报文")
        self._lbl_raw_metar.setFont(make_mono_font(8, bold=False))
        self._lbl_raw_metar.setStyleSheet(f"color: {TEXT_PRIMARY};")
        self._lbl_raw_metar.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        m_lay.addWidget(self._lbl_raw_metar, 1)

        self._badge_temp_src = _make_badge("--", TEXT_MUTED, BG_ELEVATED, BORDER, font_pt=7)
        self._lbl_speci = QLabel("SPECI跳过: 0")
        self._lbl_speci.setFont(make_mono_font(8))
        self._lbl_speci.setStyleSheet(f"color: {TEXT_MUTED};")
        m_lay.addWidget(self._badge_temp_src)
        m_lay.addWidget(self._lbl_speci)
        lay.addWidget(metar_strip)

        # Row 3: Compact metrics strip (concise labels so n=122 & raw->app never clip)
        metrics = QHBoxLayout()
        metrics.setSpacing(8)
        self._m_local = self._make_metric_box("当地时间")
        self._m_obs = self._make_metric_box("实测极值")
        self._m_ens = self._make_metric_box("集成均值/σ")
        self._m_bias = self._make_metric_box("偏差修正")
        self._m_shrink = self._make_metric_box("收缩权重")
        for box, _ in (self._m_local, self._m_obs, self._m_ens, self._m_bias, self._m_shrink):
            metrics.addWidget(box, 1)
        lay.addLayout(metrics)

        return card

    def _make_metric_box(self, title: str) -> tuple[QFrame, QLabel]:
        f = QFrame()
        f.setStyleSheet(f"background-color: {BG_ELEVATED}; border: 1px solid {BORDER}; border-radius: 4px;")
        l = QVBoxLayout(f)
        l.setContentsMargins(6, 3, 6, 3)
        l.setSpacing(0)
        t = QLabel(title)
        t.setFont(make_ui_font(7))
        t.setStyleSheet(f"color: {TEXT_MUTED}; border: none; background: transparent;")
        v = QLabel("--")
        v.setFont(make_mono_font(8, bold=True))
        v.setStyleSheet(f"color: {TEXT_PRIMARY}; border: none; background: transparent;")
        l.addWidget(t)
        l.addWidget(v)
        return f, v

    def _build_bucket_chart_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        card.setMinimumHeight(180)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title = QLabel("分桶概率分布")
        title.setFont(make_ui_font(9, bold=True))
        hdr.addWidget(title)

        hdr.addStretch(1)

        self._lbl_chart_hover = QLabel("悬停或点击柱体查看档位")
        self._lbl_chart_hover.setFont(make_mono_font(8))
        self._lbl_chart_hover.setStyleSheet(f"color: {TEXT_MUTED};")
        hdr.addWidget(self._lbl_chart_hover)

        for color, label in (
            (CYAN, "校准 p_cal"),
            (AMBER, "市场 p_mkt"),
            (GREEN, "锁定赢"),
            (RED, "死盘/输"),
        ):
            dot = QLabel("■")
            dot.setStyleSheet(f"color: {color}; font-size: 9pt;")
            txt = QLabel(label)
            txt.setFont(make_ui_font(7))
            txt.setStyleSheet(f"color: {TEXT_MUTED};")
            hdr.addWidget(dot)
            hdr.addWidget(txt)
        lay.addLayout(hdr)

        self._plot = pg.PlotWidget(background=BG_CARD)
        self._plot.setMouseEnabled(x=False, y=False)
        self._plot.setMenuEnabled(False)
        self._plot.hideButtons()
        self._plot.showGrid(x=False, y=True, alpha=0.18)
        self._plot.setYRange(0, 100, padding=0.04)
        self._plot.getAxis("left").setPen(QPen(QColor(BORDER_BRIGHT)))
        self._plot.getAxis("bottom").setPen(QPen(QColor(BORDER_BRIGHT)))
        self._plot.getAxis("left").setTextPen(QColor(TEXT_MUTED))
        self._plot.getAxis("bottom").setTextPen(QColor(TEXT_MUTED))
        self._plot.getAxis("left").setLabel("概率 (%)", color=TEXT_MUTED)
        self._plot.getViewBox().setBorder(None)

        self._bar_cal = pg.BarGraphItem(
            x=[],
            height=[],
            width=0.36,
            brush=QColor(56, 189, 248, 215),
            pen=QPen(QColor(CYAN), 0.8),
        )
        self._bar_mkt = pg.BarGraphItem(
            x=[],
            height=[],
            width=0.36,
            brush=QColor(245, 158, 11, 175),
            pen=QPen(QColor(AMBER), 0.7),
        )
        self._plot.addItem(self._bar_mkt)
        self._plot.addItem(self._bar_cal)

        self._hover_line = pg.InfiniteLine(
            angle=90,
            movable=False,
            pen=QPen(QColor(56, 189, 248, 110), 1, Qt.PenStyle.DashLine),
        )
        self._hover_line.setVisible(False)
        self._plot.addItem(self._hover_line)

        self._plot.scene().sigMouseMoved.connect(self._on_chart_hover)
        self._plot.scene().sigMouseClicked.connect(self._on_chart_click)
        lay.addWidget(self._plot, 1)

        return card

    def _build_bucket_table_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        card.setMinimumHeight(175)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        title = QLabel("温度分桶盘口与模型明细 (点击行查看右栏 L2 深度)")
        title.setFont(make_ui_font(9, bold=True))
        self._lbl_bucket_summary = QLabel("--")
        self._lbl_bucket_summary.setFont(make_mono_font(8))
        self._lbl_bucket_summary.setStyleSheet(f"color: {TEXT_MUTED};")
        hdr.addWidget(title)
        hdr.addStretch(1)
        hdr.addWidget(self._lbl_bucket_summary)
        lay.addLayout(hdr)

        cols = ["档位", "状态", "买一(¢)", "买量($)", "卖一(¢)", "卖量($)", "集成%", "市场%", "校准%", "净优势%"]
        self._bucket_table = QTableWidget(0, len(cols))
        self._bucket_table.setHorizontalHeaderLabels(cols)
        self._bucket_table.verticalHeader().setVisible(False)
        self._bucket_table.setAlternatingRowColors(True)
        self._bucket_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._bucket_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._bucket_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self._bucket_table.verticalHeader().setDefaultSectionSize(25)

        hh = self._bucket_table.horizontalHeader()
        hh.setMinimumSectionSize(48)
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self._bucket_table.setColumnWidth(0, 120)
        for i in range(1, len(cols)):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)

        self._bucket_table.cellClicked.connect(self._on_bucket_row_clicked)
        lay.addWidget(self._bucket_table, 1)
        return card

    def _build_right_pane(self) -> QWidget:
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.setMinimumWidth(260)

        split.addWidget(self._build_signal_ticket_card())
        split.addWidget(self._build_l2_ladder_card())
        split.addWidget(self._build_trade_tape_card())

        split.setSizes([320, 230, 180])
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 2)
        split.setStretchFactor(2, 1)
        return split

    def _build_signal_ticket_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        title = QLabel("白盒信号 / 下单卡")
        title.setFont(make_ui_font(9, bold=True))
        hdr.addWidget(title)
        hdr.addStretch(1)
        self._lbl_sig_count = QLabel("0 条实时信号")
        self._lbl_sig_count.setFont(make_mono_font(8))
        self._lbl_sig_count.setStyleSheet(f"color: {CYAN};")
        hdr.addWidget(self._lbl_sig_count)
        lay.addLayout(hdr)

        self._sig_combo = _PopupSafeComboBox()
        self._sig_combo.setMinimumHeight(26)
        self._sig_combo.currentIndexChanged.connect(self._on_signal_combo_changed)
        self._sig_combo.popup_closed.connect(self._on_sig_popup_closed)
        lay.addWidget(self._sig_combo)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(5)
        self._sig_badge_engine = _make_badge("无信号", TEXT_MUTED, BG_ELEVATED, BORDER)
        self._sig_badge_grade = _make_badge("--", TEXT_MUTED, BG_ELEVATED, BORDER)
        self._sig_badge_side = _make_badge("--", TEXT_MUTED, BG_ELEVATED, BORDER)
        self._sig_badge_minsz = _make_badge("≥5份?", TEXT_MUTED, BG_ELEVATED, BORDER)
        badge_row.addWidget(self._sig_badge_engine)
        badge_row.addWidget(self._sig_badge_grade)
        badge_row.addWidget(self._sig_badge_side)
        badge_row.addStretch(1)
        badge_row.addWidget(self._sig_badge_minsz)
        lay.addLayout(badge_row)

        grid_frame = QFrame()
        grid_frame.setStyleSheet(f"background-color: {BG_ELEVATED}; border: 1px solid {BORDER}; border-radius: 5px;")
        grid = QGridLayout(grid_frame)
        grid.setContentsMargins(8, 6, 8, 6)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)

        def _kv(row: int, col: int, label: str) -> QLabel:
            k = QLabel(label)
            k.setFont(make_ui_font(7))
            k.setStyleSheet(f"color: {TEXT_MUTED}; border: none; background: transparent;")
            v = QLabel("--")
            v.setFont(make_mono_font(9, bold=True))
            v.setStyleSheet(f"color: {TEXT_PRIMARY}; border: none; background: transparent;")
            grid.addWidget(k, row * 2, col)
            grid.addWidget(v, row * 2 + 1, col)
            return v

        self._sv_price = _kv(0, 0, "限价")
        self._sv_shares = _kv(0, 1, "目标份额")
        self._sv_cost = _kv(0, 2, "预计成本")
        self._sv_fee = _kv(1, 0, "预估手续费")
        self._sv_depth = _kv(1, 1, "L2 深度")
        self._sv_edge = _kv(1, 2, "净优势")

        self._sv_prob_chain = QLabel("概率链路: 集成 -- → 市场 -- → 收缩 --")
        self._sv_prob_chain.setFont(make_mono_font(8))
        self._sv_prob_chain.setStyleSheet(f"color: {CYAN}; border: none; background: transparent; padding-top: 2px;")
        grid.addWidget(self._sv_prob_chain, 4, 0, 1, 3)
        lay.addWidget(grid_frame)

        self._sig_reason = QTextEdit()
        self._sig_reason.setReadOnly(True)
        self._sig_reason.setMaximumHeight(68)
        self._sig_reason.setMinimumHeight(44)
        self._sig_reason.setFont(make_ui_font(8))
        self._sig_reason.setPlaceholderText("当前暂无可执行策略信号...")
        lay.addWidget(self._sig_reason)

        btn_row1 = QHBoxLayout()
        btn_row1.setSpacing(6)
        self._btn_shadow = QPushButton("模拟挂单")
        self._btn_shadow.setObjectName("primaryBtn")
        self._btn_shadow.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_shadow.clicked.connect(self._on_place_shadow)

        self._btn_live = QPushButton("实盘下单")
        self._btn_live.setObjectName("dangerOutlineBtn")
        self._btn_live.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_live.clicked.connect(self._on_place_live)

        btn_row1.addWidget(self._btn_shadow, 1)
        btn_row1.addWidget(self._btn_live, 1)
        lay.addLayout(btn_row1)

        btn_row2 = QHBoxLayout()
        btn_row2.setSpacing(6)
        self._btn_copy = QPushButton("复制参数")
        self._btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_copy.clicked.connect(self._on_copy_params)

        self._btn_open_url = QPushButton("打开盘口")
        self._btn_open_url.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_open_url.clicked.connect(self._on_open_url)

        btn_row2.addWidget(self._btn_copy, 1)
        btn_row2.addWidget(self._btn_open_url, 1)
        lay.addLayout(btn_row2)

        self._render_signal_card(None)
        return card

    def _build_l2_ladder_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setSpacing(5)
        self._lbl_l2_title = QLabel("L2 深度阶梯")
        self._lbl_l2_title.setFont(make_ui_font(9, bold=True))
        hdr.addWidget(self._lbl_l2_title, 1)

        self._btn_l2_yes = QPushButton("YES")
        self._btn_l2_yes.setObjectName("chipBtn")
        self._btn_l2_yes.setCheckable(True)
        self._btn_l2_yes.setChecked(True)
        self._btn_l2_no = QPushButton("NO")
        self._btn_l2_no.setObjectName("chipBtn")
        self._btn_l2_no.setCheckable(True)
        side_grp = QButtonGroup(self)
        side_grp.setExclusive(True)
        side_grp.addButton(self._btn_l2_yes)
        side_grp.addButton(self._btn_l2_no)
        self._btn_l2_yes.clicked.connect(self._on_l2_yes_clicked)
        self._btn_l2_no.clicked.connect(self._on_l2_no_clicked)
        hdr.addWidget(self._btn_l2_yes)
        hdr.addWidget(self._btn_l2_no)

        self._lbl_l2_src = _make_badge("--", TEXT_MUTED, BG_ELEVATED, BORDER, font_pt=7)
        hdr.addWidget(self._lbl_l2_src)
        lay.addLayout(hdr)

        self._l2_table = QTableWidget(11, 3)
        self._l2_table.setHorizontalHeaderLabels(["价格(¢)", "份额", "累计($)"])
        self._l2_table.verticalHeader().setVisible(False)
        self._l2_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._l2_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._l2_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._l2_table.setShowGrid(False)
        self._l2_table.setItemDelegate(_DepthBarDelegate(self._l2_table))
        self._l2_table.verticalHeader().setDefaultSectionSize(20)

        hh = self._l2_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)

        self._clear_l2_ladder("未选中档位")
        lay.addWidget(self._l2_table, 1)
        return card

    def _build_trade_tape_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setSpacing(4)
        title = QLabel("WS成交流")
        title.setFont(make_ui_font(9, bold=True))
        hdr.addWidget(title)

        self._tape_filter_group = QButtonGroup(self)
        self._tape_filter_group.setExclusive(True)
        for key, label in (("BUCKET", "当前档位"), ("EVENT", "当前城市"), ("ALL", "全部")):
            btn = QPushButton(label)
            btn.setObjectName("chipBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("tape_filter", key)
            if key == "ALL":
                btn.setChecked(True)
            self._tape_filter_group.addButton(btn)
            hdr.addWidget(btn)
        self._tape_filter_group.buttonClicked.connect(self._on_tape_filter_clicked)

        hdr.addStretch(1)
        self._lbl_tape_count = QLabel("0 笔")
        self._lbl_tape_count.setFont(make_mono_font(8))
        self._lbl_tape_count.setStyleSheet(f"color: {TEXT_MUTED};")
        hdr.addWidget(self._lbl_tape_count)
        lay.addLayout(hdr)

        cols = ["时间", "合约", "方向", "价格¢", "份额", "金额$"]
        self._tape_table = QTableWidget(0, len(cols))
        self._tape_table.setHorizontalHeaderLabels(cols)
        self._tape_table.verticalHeader().setVisible(False)
        self._tape_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._tape_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._tape_table.verticalHeader().setDefaultSectionSize(21)
        hh = self._tape_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self._tape_table.setColumnWidth(0, 68)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for i in range(2, len(cols)):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self._tape_table, 1)
        return card

    # ------------------------------------------------------------------
    # Book / Token Lookup Helpers (read-only on BucketData)
    # ------------------------------------------------------------------
    def _resolve_book(self, b: BucketData, side: str) -> OrderBookSnapshot | None:
        token_id = b.yes_token_id if side == "YES" else b.no_token_id
        live = _lookup_book(self._book_store, token_id)
        if live is not None:
            return live
        return b.yes_book if side == "YES" else b.no_book

    def _adjust_bucket_col0_width(self) -> None:
        if self._bucket_table.columnCount() < 10:
            return
        viewport_w = self._bucket_table.viewport().width()
        other_w = sum(self._bucket_table.columnWidth(c) for c in range(1, self._bucket_table.columnCount()))
        target = max(110, viewport_w - other_w - 2)
        if abs(self._bucket_table.columnWidth(0) - target) > 4:
            self._bucket_table.setColumnWidth(0, target)

    # ------------------------------------------------------------------
    # Public Update Slots
    # ------------------------------------------------------------------
    def update_events(self, events: list[WeatherEventData], book_store: Any = None) -> None:
        self._events = list(events or [])
        self._events_by_slug = {ev.slug: ev for ev in self._events}
        if book_store is not None:
            self._book_store = book_store

        token_meta: dict[str, tuple[str, str, str]] = {}
        event_tokens: dict[str, set[str]] = {}
        for ev in self._events:
            toks: set[str] = set()
            for b in ev.buckets:
                if b.yes_token_id:
                    token_meta[b.yes_token_id] = (ev.city, b.label, "YES")
                    toks.add(b.yes_token_id)
                if b.no_token_id:
                    token_meta[b.no_token_id] = (ev.city, b.label, "NO")
                    toks.add(b.no_token_id)
            event_tokens[ev.slug] = toks
        self._token_meta = token_meta
        self._event_tokens_by_slug = event_tokens

        if self._selected_slug not in self._events_by_slug:
            self._selected_slug = self._events[0].slug if self._events else ""
            self._selected_market_id = ""
            self._user_picked_bucket = False

        self._rebuild_event_list()
        self._render_selected_event()
        self._refresh_signal_combo()
        if self._tape_filter != "ALL":
            self._schedule_tape_repaint()

    def update_signals(self, signals: list[SignalCard]) -> None:
        self._signals = list(signals or [])
        self._signals_by_id = {s.signal_id: s for s in self._signals}
        self._lbl_sig_count.setText(f"{len(self._signals)} 条实时信号")
        self._rebuild_event_list()
        self._refresh_signal_combo()

    def on_book_tick(self, token_id: str, book_store: Any = None) -> None:
        if book_store is not None:
            self._book_store = book_store
        if not token_id:
            return
        self._pending_book_tokens.add(token_id)
        if not self.isVisible():
            self._dirty_books = True
            return
        if not self._book_coalesce_timer.isActive():
            self._book_coalesce_timer.start()

    def _flush_book_ticks(self) -> None:
        tokens = set(self._pending_book_tokens)
        self._pending_book_tokens.clear()
        self._dirty_books = False
        if not tokens:
            return
        ev = self._events_by_slug.get(self._selected_slug)
        if ev is None:
            return

        for row_idx, b in enumerate(ev.buckets):
            hit_yes = b.yes_token_id in tokens
            hit_no = b.no_token_id in tokens
            if hit_yes:
                self._update_bucket_table_row(row_idx, b)
            if b.market_id == self._selected_market_id:
                if hit_yes and self._ladder_side == "YES":
                    self._render_l2_ladder(b, self._resolve_book(b, "YES"), "YES")
                elif hit_no and self._ladder_side == "NO":
                    self._render_l2_ladder(b, self._resolve_book(b, "NO"), "NO")

    def on_trade_print(self, trade: TradePrint) -> None:
        if trade is None:
            return
        self._trades.appendleft(trade)
        self._schedule_tape_repaint()

    def _schedule_tape_repaint(self) -> None:
        if not self.isVisible():
            self._dirty_tape = True
            return
        if not self._tape_coalesce_timer.isActive():
            self._tape_coalesce_timer.start()

    def _flush_tape_repaint(self) -> None:
        self._dirty_tape = False
        self._render_trade_tape()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._pending_sig_refresh:
            self._refresh_signal_combo()
        if self._dirty_books or self._pending_book_tokens:
            self._flush_book_ticks()
        if self._dirty_tape:
            self._flush_tape_repaint()

    # ------------------------------------------------------------------
    # Internal Event List Logic
    # ------------------------------------------------------------------
    def _on_filter_clicked(self, btn: QPushButton) -> None:
        self._active_filter = str(btn.property("filter_key") or "ALL")
        self._rebuild_event_list()

    def _on_tape_filter_clicked(self, btn: QPushButton) -> None:
        self._tape_filter = str(btn.property("tape_filter") or "ALL")
        self._render_trade_tape()

    def _rebuild_event_list(self) -> None:
        query = (self._search_edit.text() or "").strip().lower()
        sig_counts: dict[str, int] = {}
        for s in self._signals:
            sig_counts[s.event_slug] = sig_counts.get(s.event_slug, 0) + 1

        filtered: list[WeatherEventData] = []
        for ev in self._events:
            sc = sig_counts.get(ev.slug, 0)
            if self._active_filter == "HIGH" and (ev.temp_mode or "").upper() != "HIGH":
                continue
            if self._active_filter == "LOW" and (ev.temp_mode or "").upper() != "LOW":
                continue
            if self._active_filter == "SIG" and sc <= 0:
                continue
            if query:
                hay = f"{ev.city} {ev.title} {ev.icao or ''} {ev.target_date} {ev.slug}".lower()
                if query not in hay:
                    continue
            filtered.append(ev)

        vsb = self._event_list.verticalScrollBar()
        saved_scroll = vsb.value()

        self._updating_event_list = True
        self._event_list.clear()
        selected_row = -1
        for idx, ev in enumerate(filtered):
            item = QListWidgetItem(self._event_list)
            item.setData(Qt.ItemDataRole.UserRole, ev.slug)
            row_widget = _EventRowWidget(ev, sig_counts.get(ev.slug, 0))
            item.setSizeHint(row_widget.sizeHint())
            self._event_list.addItem(item)
            self._event_list.setItemWidget(item, row_widget)
            if ev.slug == self._selected_slug:
                selected_row = idx

        self._lbl_event_count.setText(f"{len(filtered)}/{len(self._events)} 场")
        if selected_row >= 0:
            self._event_list.setCurrentRow(selected_row)
        self._updating_event_list = False
        vsb.setValue(min(saved_scroll, vsb.maximum()))

    def _on_event_selected(self) -> None:
        if self._updating_event_list:
            return
        items = self._event_list.selectedItems()
        if not items:
            return
        slug = items[0].data(Qt.ItemDataRole.UserRole) or ""
        if slug and slug != self._selected_slug:
            self._selected_slug = slug
            self._selected_market_id = ""
            self._user_picked_bucket = False
            self._selected_signal_id = ""
            self._render_selected_event()
            self._refresh_signal_combo()
            if self._tape_filter in ("EVENT", "BUCKET"):
                self._render_trade_tape()

    # ------------------------------------------------------------------
    # Center Pane Rendering
    # ------------------------------------------------------------------
    def _render_selected_event(self) -> None:
        ev = self._events_by_slug.get(self._selected_slug)
        if ev is None:
            self._lbl_event_title.setText("暂无匹配的气象市场")
            self._lbl_raw_metar.setText("请等待数据拉取或清空筛选条件")
            self._bucket_table.setRowCount(0)
            self._chart_buckets = []
            self._render_bucket_chart([])
            self._clear_l2_ladder("未选中档位")
            return

        self._lbl_event_title.setText(ev.title or f"{ev.city} · {ev.target_date}")

        icao = ev.icao or "N/A"
        _set_badge(self._badge_icao, icao, CYAN, "rgba(56,189,248,0.14)", "rgba(56,189,248,0.5)")
        if ev.is_metar_official:
            _set_badge(self._badge_official, "官方 METAR", GREEN, "rgba(0,200,150,0.16)", "rgba(0,200,150,0.6)")
        else:
            _set_badge(self._badge_official, "非官方源", AMBER, "rgba(245,158,11,0.16)", "rgba(245,158,11,0.6)")

        m = ev.metar
        if m is not None:
            status_map = {
                "IN_PROGRESS": ("进行中", CYAN, "rgba(56,189,248,0.15)", "rgba(56,189,248,0.55)"),
                "COMPLETED_METAR": ("已完结", GREEN, "rgba(0,200,150,0.16)", "rgba(0,200,150,0.6)"),
                "FUTURE": ("未开始", TEXT_MUTED, BG_ELEVATED, BORDER_BRIGHT),
                "PAST_NON_METAR": ("历史非METAR", AMBER, "rgba(245,158,11,0.16)", "rgba(245,158,11,0.6)"),
            }
            st_txt, fg, bg, bd = status_map.get(m.day_status, (m.day_status, TEXT_MUTED, BG_ELEVATED, BORDER))
            _set_badge(self._badge_day_status, st_txt, fg, bg, bd)

            raw_ob = m.latest_raw or "今日暂无 METAR 例行报文"
            if m.latest_temp_c is not None:
                temp_str = f"  ⇒  {m.latest_temp_c:.1f}°C"
                if ev.unit == "F" and m.latest_temp_unit is not None:
                    temp_str += f" ({m.latest_temp_unit:.1f}°F)"
                self._lbl_raw_metar.setText(raw_ob + temp_str)
            else:
                self._lbl_raw_metar.setText(raw_ob)

            if m.latest_used_t_group:
                _set_badge(self._badge_temp_src, "T组 0.1°C", CYAN, "rgba(56,189,248,0.16)", "rgba(56,189,248,0.6)")
            elif m.latest_temp_c is not None:
                _set_badge(self._badge_temp_src, "正文整数", AMBER, "rgba(245,158,11,0.16)", "rgba(245,158,11,0.6)")
            else:
                _set_badge(self._badge_temp_src, "无温度", TEXT_MUTED, BG_ELEVATED, BORDER)

            self._lbl_speci.setText(f"SPECI跳过: {m.speci_skipped}")
            self._m_local[1].setText(m.local_now_str or "--")

            if (ev.temp_mode or "HIGH").upper() == "HIGH":
                obs_raw = f"{m.obs_max_raw:.1f}°{ev.unit}" if m.obs_max_raw is not None else "--"
                obs_rnd = f"{m.obs_max_rounded}°{ev.unit}" if m.obs_max_rounded is not None else "--"
                has_obs = m.obs_max_rounded is not None
            else:
                obs_raw = f"{m.obs_min_raw:.1f}°{ev.unit}" if m.obs_min_raw is not None else "--"
                obs_rnd = f"{m.obs_min_rounded}°{ev.unit}" if m.obs_min_rounded is not None else "--"
                has_obs = m.obs_min_rounded is not None
            self._m_obs[1].setText(f"{obs_raw}/{obs_rnd}")
            self._m_obs[1].setStyleSheet(
                f"color: {GREEN if has_obs else TEXT_MUTED}; "
                "border: none; background: transparent;"
            )
        else:
            _set_badge(self._badge_day_status, "无METAR", TEXT_MUTED, BG_ELEVATED, BORDER)
            self._lbl_raw_metar.setText("尚未获取该站点 METAR 数据")
            _set_badge(self._badge_temp_src, "--", TEXT_MUTED, BG_ELEVATED, BORDER)
            self._lbl_speci.setText("SPECI跳过: 0")
            self._m_local[1].setText("--")
            self._m_obs[1].setText("--/--")
            self._m_obs[1].setStyleSheet(f"color: {TEXT_MUTED}; border: none; background: transparent;")

        if ev.nws_temp is None:
            _set_badge(self._badge_nws, "NWS --", TEXT_MUTED, BG_ELEVATED, BORDER)
        elif ev.nws_agrees is True:
            _set_badge(self._badge_nws, f"NWS {ev.nws_temp:.0f}°{ev.unit} ✓", GREEN, "rgba(0,200,150,0.14)", "rgba(0,200,150,0.55)")
        elif ev.nws_agrees is False:
            _set_badge(self._badge_nws, f"NWS {ev.nws_temp:.0f}°{ev.unit} ⚠", AMBER, "rgba(245,158,11,0.16)", "rgba(245,158,11,0.6)")
        else:
            _set_badge(self._badge_nws, f"NWS {ev.nws_temp:.0f}°{ev.unit}", CYAN, "rgba(56,189,248,0.14)", "rgba(56,189,248,0.5)")

        if ev.ensemble_mean is not None and ev.ensemble_std is not None:
            self._m_ens[1].setText(f"{ev.ensemble_mean:.1f}°{ev.unit}/±{ev.ensemble_std:.1f} n={ev.ensemble_count}")
            self._m_ens[1].setStyleSheet(f"color: {CYAN}; border: none; background: transparent;")
        else:
            self._m_ens[1].setText("--")
            self._m_ens[1].setStyleSheet(f"color: {TEXT_MUTED}; border: none; background: transparent;")

        self._m_bias[1].setText(f"{ev.raw_bias:+.1f}→{ev.applied_bias:+.1f}°{ev.unit}")
        self._m_shrink[1].setText(f"w={ev.shrinkage_w:.2f}")

        buckets = ev.buckets or []
        self._chart_buckets = buckets
        self._render_bucket_chart(buckets)
        self._render_bucket_table(buckets)

        chosen_bucket: BucketData | None = None
        if self._user_picked_bucket and self._selected_market_id:
            for idx, b in enumerate(buckets):
                if b.market_id == self._selected_market_id:
                    chosen_bucket = b
                    self._bucket_table.selectRow(idx)
                    break

        if chosen_bucket is None and buckets:
            best_idx = max(range(len(buckets)), key=lambda i: buckets[i].p_cal)
            chosen_bucket = buckets[best_idx]
            self._selected_market_id = chosen_bucket.market_id
            self._bucket_table.selectRow(best_idx)

        if chosen_bucket is not None:
            self._refresh_l2_for_bucket(chosen_bucket)
        else:
            self._clear_l2_ladder("无档位数据")

    def _render_bucket_chart(self, buckets: list[BucketData]) -> None:
        if not buckets:
            self._bar_cal.setOpts(
                x=[],
                height=[],
                brush=QColor(56, 189, 248, 215),
                pen=QPen(QColor(CYAN), 0.8),
            )
            self._bar_mkt.setOpts(x=[], height=[])
            self._plot.getAxis("bottom").setTicks([[]])
            self._lbl_chart_hover.setText("暂无分桶数据")
            return

        xs_cal = []
        xs_mkt = []
        hs_cal = []
        hs_mkt = []
        brushes = []
        pens = []
        ticks = []

        for i, b in enumerate(buckets):
            xs_cal.append(i - 0.19)
            xs_mkt.append(i + 0.19)
            hs_cal.append(round(b.p_cal * 100.0, 2))
            hs_mkt.append(round(b.p_market * 100.0, 2))
            ticks.append((i, _short_bucket_label(b.label)))

            tag = (b.status_tag or "").upper()
            if tag == "LOCKED_WIN":
                c = QColor(0, 200, 150, 225)
                p = QColor(GREEN)
            elif tag in ("DEAD", "LOCKED_LOSE"):
                c = QColor(255, 77, 106, 120)
                p = QColor(255, 77, 106, 185)
            else:
                c = QColor(56, 189, 248, 215)
                p = QColor(CYAN)
            brushes.append(QBrush(c))
            pens.append(QPen(p, 0.8))

        self._bar_cal.setOpts(x=xs_cal, height=hs_cal, width=0.36, brushes=brushes, pens=pens)
        self._bar_mkt.setOpts(x=xs_mkt, height=hs_mkt, width=0.36)
        self._plot.getAxis("bottom").setTicks([ticks])
        self._plot.setXRange(-0.6, len(buckets) - 0.4, padding=0.02)
        top_y = max(max(hs_cal, default=0.0), max(hs_mkt, default=0.0), 15.0)
        self._plot.setYRange(0, min(105.0, max(25.0, top_y * 1.18)), padding=0.02)

    def _on_chart_hover(self, pos) -> None:
        if not self._chart_buckets:
            return
        vb = self._plot.getViewBox()
        if not vb.sceneBoundingRect().contains(pos):
            self._hover_line.setVisible(False)
            return
        pt = vb.mapSceneToView(pos)
        idx = int(round(pt.x()))
        if 0 <= idx < len(self._chart_buckets):
            b = self._chart_buckets[idx]
            self._hover_line.setPos(idx)
            self._hover_line.setVisible(True)
            tag_txt = f" [{b.status_tag}]" if b.status_tag else ""
            self._lbl_chart_hover.setText(
                f"{b.label}{tag_txt} · 集成 {b.p_ens * 100:.1f}% | 市场 {b.p_market * 100:.1f}% | 校准 {b.p_cal * 100:.1f}%"
            )
        else:
            self._hover_line.setVisible(False)

    def _on_chart_click(self, ev) -> None:
        if not self._chart_buckets:
            return
        vb = self._plot.getViewBox()
        pos = ev.scenePos()
        if not vb.sceneBoundingRect().contains(pos):
            return
        pt = vb.mapSceneToView(pos)
        idx = int(round(pt.x()))
        if 0 <= idx < len(self._chart_buckets):
            b = self._chart_buckets[idx]
            self._selected_market_id = b.market_id
            self._user_picked_bucket = True
            self._bucket_table.selectRow(idx)
            self._refresh_l2_for_bucket(b)
            if self._tape_filter == "BUCKET":
                self._render_trade_tape()

    def _render_bucket_table(self, buckets: list[BucketData]) -> None:
        self._bucket_table.setRowCount(len(buckets))
        sum_ens = sum(b.p_ens for b in buckets) * 100.0
        sum_mkt = sum(b.p_market for b in buckets) * 100.0
        sum_cal = sum(b.p_cal for b in buckets) * 100.0
        self._lbl_bucket_summary.setText(f"Σ集成 {sum_ens:.1f}% | Σ市场 {sum_mkt:.1f}% | Σ校准 {sum_cal:.1f}%")

        for r, b in enumerate(buckets):
            self._update_bucket_table_row(r, b)
        self._adjust_bucket_col0_width()

    def _update_bucket_table_row(self, row: int, b: BucketData) -> None:
        if row < 0 or row >= self._bucket_table.rowCount():
            return
        mono = make_mono_font(8)
        mono_b = make_mono_font(8, bold=True)

        book = self._resolve_book(b, "YES")
        best_bid = book.best_bid if book else None
        best_ask = book.best_ask if book else None
        bid_usd = (best_bid * book.best_bid_size) if (book and best_bid is not None) else 0.0
        ask_usd = (best_ask * book.best_ask_size) if (book and best_ask is not None) else 0.0

        tag = (b.status_tag or "").upper()
        if tag == "LOCKED_WIN":
            st_txt, st_col = "锁定赢", GREEN
        elif tag == "LOCKED_LOSE":
            st_txt, st_col = "锁定输", RED
        elif tag == "DEAD":
            st_txt, st_col = "死盘", TEXT_DIM
        else:
            st_txt, st_col = "活跃", TEXT_MUTED

        ref_mkt = best_ask if best_ask is not None else b.p_market
        edge_pct = (b.p_cal - ref_mkt) * 100.0
        if edge_pct >= 3.0:
            edge_col = GREEN
        elif edge_pct <= -3.0:
            edge_col = RED
        else:
            edge_col = TEXT_MUTED

        vals = [
            (b.label, make_ui_font(8, bold=True), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY),
            (st_txt, make_ui_font(8, bold=(tag != "")), Qt.AlignmentFlag.AlignCenter, st_col),
            (_fmt_cents(best_bid), mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, GREEN if best_bid else TEXT_DIM),
            (f"${bid_usd:.0f}" if bid_usd > 0 else "--", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_MUTED),
            (_fmt_cents(best_ask), mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, RED if best_ask else TEXT_DIM),
            (f"${ask_usd:.0f}" if ask_usd > 0 else "--", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_MUTED),
            (f"{b.p_ens * 100:.1f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_MUTED),
            (f"{b.p_market * 100:.1f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, AMBER),
            (f"{b.p_cal * 100:.1f}", mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, CYAN),
            (f"{edge_pct:+.1f}%", mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, edge_col),
        ]

        row_tint = None
        if tag == "LOCKED_WIN":
            row_tint = QColor(0, 200, 150, 24)
        elif tag in ("DEAD", "LOCKED_LOSE"):
            row_tint = QColor(255, 77, 106, 16)

        for c, (text, font, align, color) in enumerate(vals):
            item = self._bucket_table.item(row, c)
            if item is None:
                item = QTableWidgetItem()
                self._bucket_table.setItem(row, c, item)
            item.setText(text)
            item.setFont(font)
            item.setTextAlignment(align)
            item.setForeground(QBrush(QColor(color)))
            if row_tint is not None:
                item.setBackground(QBrush(row_tint))
            else:
                item.setData(Qt.ItemDataRole.BackgroundRole, None)
            if c == 0:
                item.setData(Qt.ItemDataRole.UserRole, b.market_id)

    def _on_bucket_row_clicked(self, row: int, _col: int) -> None:
        ev = self._events_by_slug.get(self._selected_slug)
        if ev is None or row < 0 or row >= len(ev.buckets):
            return
        b = ev.buckets[row]
        self._selected_market_id = b.market_id
        self._user_picked_bucket = True
        self._refresh_l2_for_bucket(b)
        if self._tape_filter == "BUCKET":
            self._render_trade_tape()

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        super().resizeEvent(event)
        self._adjust_bucket_col0_width()

    # ------------------------------------------------------------------
    # Right Pane: Signal Ticket
    # ------------------------------------------------------------------
    def _on_sig_popup_closed(self) -> None:
        if self._pending_sig_refresh:
            self._pending_sig_refresh = False
            self._refresh_signal_combo()

    def _refresh_signal_combo(self) -> None:
        if self._sig_combo.view().isVisible():
            self._pending_sig_refresh = True
            return

        self._pending_sig_refresh = False
        self._updating_sig_combo = True
        prev_id = self._selected_signal_id

        ev_sigs = [s for s in self._signals if s.event_slug == self._selected_slug]
        other_sigs = [s for s in self._signals if s.event_slug != self._selected_slug]
        ordered = ev_sigs + other_sigs

        self._sig_combo.clear()
        chosen_idx = -1
        for i, s in enumerate(ordered):
            star = "★ " if s.event_slug == self._selected_slug else ""
            txt = f"{star}[{s.grade}] {s.city} · {s.bucket_label} · {s.side} ({s.edge_pct:+.1f}%)"
            self._sig_combo.addItem(txt, s.signal_id)
            if prev_id and s.signal_id == prev_id:
                chosen_idx = i

        if chosen_idx < 0 and ordered:
            chosen_idx = 0

        if chosen_idx >= 0:
            self._sig_combo.setCurrentIndex(chosen_idx)
            self._selected_signal_id = ordered[chosen_idx].signal_id
            self._render_signal_card(ordered[chosen_idx])
        else:
            self._selected_signal_id = ""
            self._render_signal_card(None)

        self._updating_sig_combo = False

    def _on_signal_combo_changed(self, idx: int) -> None:
        if self._updating_sig_combo:
            return
        if idx < 0:
            self._selected_signal_id = ""
            self._render_signal_card(None)
            return
        sid = str(self._sig_combo.itemData(idx) or "")
        self._selected_signal_id = sid
        self._render_signal_card(self._signals_by_id.get(sid))

    def _render_signal_card(self, sig: SignalCard | None) -> None:
        if sig is None:
            _set_badge(self._sig_badge_engine, "无实时信号", TEXT_MUTED, BG_ELEVATED, BORDER)
            _set_badge(self._sig_badge_grade, "--", TEXT_MUTED, BG_ELEVATED, BORDER)
            _set_badge(self._sig_badge_side, "--", TEXT_MUTED, BG_ELEVATED, BORDER)
            _set_badge(self._sig_badge_minsz, "≥5份", TEXT_MUTED, BG_ELEVATED, BORDER)
            self._sv_price.setText("--")
            self._sv_shares.setText("--")
            self._sv_cost.setText("--")
            self._sv_fee.setText("--")
            self._sv_depth.setText("--")
            self._sv_edge.setText("--")
            self._sv_edge.setStyleSheet(f"color: {TEXT_MUTED}; border: none; background: transparent;")
            self._sv_fee.setStyleSheet(f"color: {TEXT_MUTED}; border: none; background: transparent;")
            self._sv_prob_chain.setText("概率链路: 集成 -- → 市场 -- → 收缩 --")
            self._sig_reason.setPlainText("")
            self._btn_shadow.setEnabled(False)
            self._btn_live.setEnabled(False)
            if self._cloud_readonly:
                self._btn_shadow.setToolTip("云端统一账本只读模式：禁止在本地模拟挂单")
                self._btn_live.setToolTip("云端统一账本只读模式：禁止在本地实盘下单")
            else:
                self._btn_shadow.setToolTip("")
                self._btn_live.setToolTip("")
            self._btn_copy.setEnabled(False)
            self._btn_open_url.setEnabled(False)
            return

        eng_short = {
            ENGINE_METAR_ARB: ("引擎一 METAR", PURPLE, "rgba(168,85,247,0.16)", "rgba(168,85,247,0.6)"),
            ENGINE_WEATHER_MAKER: ("引擎二 Maker", CYAN, "rgba(56,189,248,0.16)", "rgba(56,189,248,0.6)"),
            ENGINE_MERGE_SANDBOX: ("引擎三 沙盒", AMBER, "rgba(245,158,11,0.16)", "rgba(245,158,11,0.6)"),
        }.get(sig.engine, (ENGINE_LABELS_CN.get(sig.engine, sig.engine), TEXT_MUTED, BG_ELEVATED, BORDER))
        _set_badge(self._sig_badge_engine, *eng_short)

        grade_style = {
            "DET": ("DET", PURPLE, "rgba(168,85,247,0.22)", PURPLE),
            "A+": ("A+", GREEN, "rgba(0,200,150,0.20)", GREEN),
            "A": ("A", CYAN, "rgba(56,189,248,0.18)", CYAN),
            "SANDBOX": ("SANDBOX", AMBER, "rgba(245,158,11,0.18)", AMBER),
        }.get(sig.grade, (sig.grade, TEXT_PRIMARY, BG_ELEVATED, BORDER_BRIGHT))
        _set_badge(self._sig_badge_grade, *grade_style)

        side_fg = GREEN if sig.side == "YES" else (RED if sig.side == "NO" else AMBER)
        side_label = "双边 · PAIR" if sig.order_type == "MAKER_PAIR" else f"{sig.side} · {sig.order_type}"
        _set_badge(self._sig_badge_side, side_label, side_fg, BG_INPUT, BORDER_BRIGHT)

        shares_ok = sig.target_shares + 1e-6 >= MIN_ORDER_SHARES
        if shares_ok:
            _set_badge(self._sig_badge_minsz, "≥5份 ✓", GREEN, "rgba(0,200,150,0.16)", "rgba(0,200,150,0.6)")
        else:
            _set_badge(self._sig_badge_minsz, "<5份 ✗", RED, "rgba(255,77,106,0.16)", RED)

        if sig.order_type == "MAKER_PAIR":
            self._sv_price.setText(f"{sig.limit_price * 100:.1f}+{sig.pair_no_price * 100:.1f}¢")
        else:
            self._sv_price.setText(f"{sig.limit_price * 100:.1f}¢")

        self._sv_shares.setText(f"{sig.target_shares:.1f} 份")
        self._sv_cost.setText(f"${sig.est_cost_usd:.2f}")

        if sig.est_fee_usd <= 1e-6:
            self._sv_fee.setText("$0.00 Maker")
            self._sv_fee.setStyleSheet(f"color: {GREEN}; border: none; background: transparent;")
        else:
            self._sv_fee.setText(f"${sig.est_fee_usd:.3f} Taker")
            self._sv_fee.setStyleSheet(f"color: {AMBER}; border: none; background: transparent;")

        self._sv_depth.setText(f"${sig.depth_usd:.1f}")
        self._sv_edge.setText(f"{sig.edge_pct:+.2f}%")
        self._sv_edge.setStyleSheet(
            f"color: {GREEN if sig.edge_pct > 0 else RED}; border: none; background: transparent;"
        )

        self._sv_prob_chain.setText(
            f"概率链路: 集成 {sig.p_ens * 100:.1f}% → 市场 {sig.p_market * 100:.1f}% → 校准 {sig.p_cal * 100:.1f}%"
        )

        reason = sig.reason_cn or "无说明"
        if sig.rejected_reason:
            reason += f"\n\n[风控拦截] {sig.rejected_reason}"
        self._sig_reason.setPlainText(reason)

        is_sandbox = sig.engine == ENGINE_MERGE_SANDBOX or sig.grade == "SANDBOX"
        rejected = bool(sig.rejected_reason)
        if self._cloud_readonly:
            self._btn_shadow.setEnabled(False)
            self._btn_shadow.setToolTip("云端统一账本只读模式：禁止在本地模拟挂单")
            self._btn_live.setEnabled(False)
            self._btn_live.setToolTip("云端统一账本只读模式：禁止在本地实盘下单")
        else:
            self._btn_shadow.setEnabled(not rejected)
            self._btn_shadow.setToolTip(
                f"风控拦截: {sig.rejected_reason}" if rejected else "向影子模拟盘发送委托"
            )
            self._btn_live.setEnabled((not rejected) and (not is_sandbox) and shares_ok)
            if is_sandbox:
                self._btn_live.setToolTip("引擎三 MERGE 沙盒严禁实盘下单")
            elif rejected:
                self._btn_live.setToolTip(f"风控拦截: {sig.rejected_reason}")
            else:
                self._btn_live.setToolTip("向实盘券商提交限价单（受毕业门与密钥保护）")

        self._btn_copy.setEnabled(True)
        self._btn_open_url.setEnabled(bool(sig.event_url))

    def set_cloud_readonly_mode(self, cloud_active: bool) -> None:
        self._cloud_readonly = bool(cloud_active)
        self._render_signal_card(self._current_signal())

    def _current_signal(self) -> SignalCard | None:
        return self._signals_by_id.get(self._selected_signal_id)

    def _on_place_shadow(self) -> None:
        sig = self._current_signal()
        if sig is not None:
            self.place_shadow_requested.emit(sig.signal_id)

    def _on_place_live(self) -> None:
        sig = self._current_signal()
        if sig is not None:
            self.place_live_requested.emit(sig.signal_id)

    def _restore_copy_button_text(self) -> None:
        self._btn_copy.setText("复制参数")

    def _on_copy_params(self) -> None:
        sig = self._current_signal()
        if sig is None:
            return
        text = (
            f"PolyWeather 信号 | {sig.city} · {sig.bucket_label}\n"
            f"引擎: {ENGINE_LABELS_CN.get(sig.engine, sig.engine)} | 等级: {sig.grade}\n"
            f"方向/类型: {sig.side} / {sig.order_type}\n"
            f"限价: {sig.limit_price * 100:.1f}¢ | 份额: {sig.target_shares:.1f} | 成本: ${sig.est_cost_usd:.2f}\n"
            f"手续费: ${sig.est_fee_usd:.3f} | 净优势: {sig.edge_pct:+.2f}%\n"
            f"说明: {sig.reason_cn}\n"
            f"盘口: {sig.event_url}"
        )
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        self._btn_copy.setText("已复制 ✓")
        self._copy_reset_timer.start()

    def _on_open_url(self) -> None:
        sig = self._current_signal()
        if sig and sig.event_url:
            QDesktopServices.openUrl(QUrl(sig.event_url))

    # ------------------------------------------------------------------
    # Right Pane: L2 Depth Ladder
    # ------------------------------------------------------------------
    def _on_l2_yes_clicked(self) -> None:
        self._switch_ladder_side("YES")

    def _on_l2_no_clicked(self) -> None:
        self._switch_ladder_side("NO")

    def _switch_ladder_side(self, side: str) -> None:
        self._ladder_side = side
        ev = self._events_by_slug.get(self._selected_slug)
        if ev is None:
            return
        for b in ev.buckets:
            if b.market_id == self._selected_market_id:
                self._refresh_l2_for_bucket(b)
                return

    def _refresh_l2_for_bucket(self, b: BucketData) -> None:
        book = self._resolve_book(b, self._ladder_side)
        self._render_l2_ladder(b, book, self._ladder_side)

    def _clear_l2_ladder(self, msg: str) -> None:
        self._lbl_l2_title.setText(f"L2 深度阶梯 · {msg}")
        _set_badge(self._lbl_l2_src, "--", TEXT_MUTED, BG_ELEVATED, BORDER)
        for r in range(11):
            for c in range(3):
                it = QTableWidgetItem("" if r != 5 else ("--" if c != 1 else "无盘口"))
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter if r == 5 else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                it.setFont(make_mono_font(8))
                it.setData(_DEPTH_RATIO_ROLE, 0.0)
                it.setData(_DEPTH_SIDE_ROLE, "SPREAD" if r == 5 else "")
                it.setForeground(QBrush(QColor(TEXT_DIM)))
                self._l2_table.setItem(r, c, it)

    def _render_l2_ladder(self, b: BucketData, book: OrderBookSnapshot | None, side_label: str) -> None:
        short_lbl = _short_bucket_label(b.label)
        self._lbl_l2_title.setText(f"L2 深度 · {short_lbl} ({side_label})")

        if book is None or (not book.bids and not book.asks):
            self._clear_l2_ladder(f"{short_lbl} ({side_label} 空)")
            return

        src = (book.source or "REST").upper()
        if src == "WS":
            _set_badge(self._lbl_l2_src, "WS 实时", GREEN, "rgba(0,200,150,0.16)", "rgba(0,200,150,0.6)")
        else:
            _set_badge(self._lbl_l2_src, "REST 快照", CYAN, "rgba(56,189,248,0.14)", "rgba(56,189,248,0.5)")

        asks_top = list(book.asks[:5])
        bids_top = list(book.bids[:5])

        ask_cum: list[float] = []
        running = 0.0
        for lv in asks_top:
            running += lv.usd
            ask_cum.append(running)

        bid_cum: list[float] = []
        running = 0.0
        for lv in bids_top:
            running += lv.usd
            bid_cum.append(running)

        max_cum = max(max(ask_cum, default=0.0), max(bid_cum, default=0.0), 1.0)
        mono = make_mono_font(8)
        mono_b = make_mono_font(8, bold=True)

        padded_asks: list[tuple[float, float, float] | None] = [None] * (5 - len(asks_top))
        for lv, cum in reversed(list(zip(asks_top, ask_cum))):
            padded_asks.append((lv.price, lv.size, cum))

        for r, entry in enumerate(padded_asks):
            if entry is None:
                for c in range(3):
                    self._set_l2_cell(r, c, "--", mono, TEXT_DIM, 0.0, "ASK")
            else:
                px, sz, cum = entry
                self._set_l2_cell(r, 0, f"{px * 100:.1f}", mono_b, RED, cum / max_cum, "ASK")
                self._set_l2_cell(r, 1, f"{sz:.1f}", mono, TEXT_PRIMARY, cum / max_cum, "ASK")
                self._set_l2_cell(r, 2, f"${cum:.1f}", mono, TEXT_MUTED, cum / max_cum, "ASK")

        sp = book.spread
        mid = book.mid
        sp_txt = f"价差 {sp * 100:.1f}¢" if sp is not None else "价差 --"
        mid_txt = f"中价 {mid * 100:.1f}¢" if mid is not None else "中价 --"
        self._set_l2_cell(5, 0, mid_txt, mono_b, CYAN, 0.0, "SPREAD", Qt.AlignmentFlag.AlignCenter)
        self._set_l2_cell(5, 1, sp_txt, mono_b, AMBER, 0.0, "SPREAD", Qt.AlignmentFlag.AlignCenter)
        self._set_l2_cell(5, 2, f"5档比 {book.top_bid_usd(5):.0f}/{book.top_ask_usd(5):.0f}", mono, TEXT_MUTED, 0.0, "SPREAD", Qt.AlignmentFlag.AlignCenter)

        for i in range(5):
            r = 6 + i
            if i < len(bids_top):
                lv = bids_top[i]
                cum = bid_cum[i]
                self._set_l2_cell(r, 0, f"{lv.price * 100:.1f}", mono_b, GREEN, cum / max_cum, "BID")
                self._set_l2_cell(r, 1, f"{lv.size:.1f}", mono, TEXT_PRIMARY, cum / max_cum, "BID")
                self._set_l2_cell(r, 2, f"${cum:.1f}", mono, TEXT_MUTED, cum / max_cum, "BID")
            else:
                for c in range(3):
                    self._set_l2_cell(r, c, "--", mono, TEXT_DIM, 0.0, "BID")

    def _set_l2_cell(
        self,
        row: int,
        col: int,
        text: str,
        font,
        color: str,
        ratio: float,
        side: str,
        align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    ) -> None:
        item = self._l2_table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            self._l2_table.setItem(row, col, item)
        item.setText(text)
        item.setFont(font)
        item.setForeground(QBrush(QColor(color)))
        item.setTextAlignment(align)
        item.setData(_DEPTH_RATIO_ROLE, ratio)
        item.setData(_DEPTH_SIDE_ROLE, side)

    # ------------------------------------------------------------------
    # Right Pane: Live Trade Tape
    # ------------------------------------------------------------------
    def _selected_bucket_tokens(self) -> set[str]:
        ev = self._events_by_slug.get(self._selected_slug)
        if ev is None or not self._selected_market_id:
            return set()
        for b in ev.buckets:
            if b.market_id == self._selected_market_id:
                return {t for t in (b.yes_token_id, b.no_token_id) if t}
        return set()

    def _render_trade_tape(self) -> None:
        all_trades = list(self._trades)
        if self._tape_filter == "BUCKET":
            allowed = self._selected_bucket_tokens()
            trades = [t for t in all_trades if t.token_id in allowed] if allowed else []
        elif self._tape_filter == "EVENT":
            allowed = self._event_tokens_by_slug.get(self._selected_slug, set())
            trades = [t for t in all_trades if t.token_id in allowed] if allowed else []
        else:
            trades = all_trades

        trades = trades[:60]
        self._lbl_tape_count.setText(f"{len(trades)} 笔")
        self._tape_table.setRowCount(len(trades))
        mono = make_mono_font(8)
        mono_b = make_mono_font(8, bold=True)

        for r, t in enumerate(trades):
            if t.timestamp_ms:
                sec = t.timestamp_ms / 1000.0 if t.timestamp_ms > 1e11 else float(t.timestamp_ms)
                try:
                    ts_str = dt.datetime.fromtimestamp(sec).strftime("%H:%M:%S")
                except Exception:
                    ts_str = "--:--:--"
            else:
                ts_str = dt.datetime.now().strftime("%H:%M:%S")

            meta = self._token_meta.get(t.token_id)
            if meta is not None:
                city, b_label, tok_side = meta
                contract_str = f"{city[:6]}·{_short_bucket_label(b_label)} {tok_side}"
                contract_col = CYAN if tok_side == "YES" else AMBER
            else:
                contract_str = t.token_id[:8] if t.token_id else "--"
                contract_col = TEXT_MUTED

            is_buy = (t.side or "").upper() == "BUY"
            side_txt = "买入" if is_buy else "卖出"
            side_col = GREEN if is_buy else RED
            usd = t.price * t.size

            cells = [
                (ts_str, mono, Qt.AlignmentFlag.AlignCenter, TEXT_MUTED),
                (contract_str, make_ui_font(8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, contract_col),
                (side_txt, make_ui_font(8, bold=True), Qt.AlignmentFlag.AlignCenter, side_col),
                (f"{t.price * 100:.1f}", mono_b, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, side_col),
                (f"{t.size:.1f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_PRIMARY),
                (f"${usd:.2f}", mono, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, TEXT_MUTED),
            ]
            for c, (txt, font, align, col) in enumerate(cells):
                it = self._tape_table.item(r, c)
                if it is None:
                    it = QTableWidgetItem()
                    self._tape_table.setItem(r, c, it)
                it.setText(txt)
                it.setFont(font)
                it.setTextAlignment(align)
                it.setForeground(QBrush(QColor(col)))
