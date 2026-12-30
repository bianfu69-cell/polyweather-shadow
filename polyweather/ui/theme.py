"""Dark quant terminal theme, QSS stylesheet, and procedural icon builder."""

from __future__ import annotations

import os
import struct
from pathlib import Path

from polyweather.config import DATA_DIR

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication

# Core Quant Terminal Palette (exported contract)
BG_ROOT = "#0B0F17"
BG_CARD = "#131A26"
BG_ELEVATED = "#182234"
BORDER = "#1E293B"
TEXT_PRIMARY = "#F1F5F9"
TEXT_MUTED = "#94A3B8"
GREEN = "#00C896"
RED = "#FF4D6A"
AMBER = "#F59E0B"
CYAN = "#38BDF8"
PURPLE = "#A855F7"

# Supporting UI tokens
BORDER_BRIGHT = "#2C3B55"
BG_INPUT = "#0E1521"
BG_HOVER = "#1E2B42"
BG_SELECTED = "#1A2E44"
TEXT_DIM = "#64748B"

FONT_FAMILY_UI = "Microsoft YaHei UI"
FONT_FAMILY_MONO = "Consolas"
FONT_CSS_UI = '"Microsoft YaHei UI", "Segoe UI", "PingFang SC", sans-serif'
FONT_CSS_MONO = '"Consolas", "Cascadia Mono", "Courier New", monospace'


def make_mono_font(point_size: int = 9, bold: bool = False) -> QFont:
    """Return a crisp monospace QFont suitable for tabular numbers."""
    font = QFont(FONT_FAMILY_MONO, point_size)
    font.setFamilies(["Consolas", "Cascadia Mono", "Courier New"])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setBold(bold)
    return font


def make_ui_font(point_size: int = 9, bold: bool = False) -> QFont:
    """Return a Chinese-friendly UI QFont."""
    font = QFont(FONT_FAMILY_UI, point_size)
    font.setFamilies(["Microsoft YaHei UI", "Segoe UI", "PingFang SC"])
    font.setBold(bold)
    return font


DARK_QUANT_QSS = f"""
/* ==================== Global Base ==================== */
QMainWindow, QDialog {{
    background-color: {BG_ROOT};
    color: {TEXT_PRIMARY};
    font-family: {FONT_CSS_UI};
    font-size: 9pt;
}}

QWidget {{
    background-color: transparent;
    color: {TEXT_PRIMARY};
    font-family: {FONT_CSS_UI};
    font-size: 9pt;
    selection-background-color: #1E4976;
    selection-color: {TEXT_PRIMARY};
}}

QLabel {{
    background-color: transparent;
    color: {TEXT_PRIMARY};
    border: none;
}}

QFrame {{
    border: none;
}}

QFrame#topBar {{
    background-color: {BG_CARD};
    border-bottom: 1px solid {BORDER_BRIGHT};
}}

QFrame#card {{
    background-color: {BG_CARD};
    border: 1px solid {BORDER};
    border-radius: 6px;
}}

QFrame#elevatedCard {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER_BRIGHT};
    border-radius: 6px;
}}

QFrame#kpiChip {{
    background-color: {BG_ELEVATED};
    border: 1px solid {BORDER};
    border-radius: 5px;
}}

QFrame#hbPill {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER};
    border-radius: 10px;
}}

QFrame#vSep {{
    background-color: {BORDER_BRIGHT};
    max-width: 1px;
    min-width: 1px;
}}

QFrame#hSep {{
    background-color: {BORDER};
    max-height: 1px;
    min-height: 1px;
}}

/* ==================== Buttons ==================== */
QPushButton {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_BRIGHT};
    border-radius: 5px;
    padding: 5px 12px;
    font-weight: 500;
}}

QPushButton:hover {{
    background-color: {BG_HOVER};
    border-color: #3B5175;
}}

QPushButton:pressed {{
    background-color: #131E30;
}}

QPushButton:disabled {{
    background-color: #111827;
    color: {TEXT_DIM};
    border-color: {BORDER};
}}

QPushButton#primaryBtn {{
    background-color: #059669;
    color: #FFFFFF;
    border: 1px solid {GREEN};
    font-weight: 700;
    padding: 6px 14px;
}}

QPushButton#primaryBtn:hover {{
    background-color: {GREEN};
    border-color: #33DFB2;
}}

QPushButton#primaryBtn:pressed {{
    background-color: #008F6B;
}}

QPushButton#primaryBtn:disabled {{
    background-color: #122B25;
    color: #4A7C6F;
    border-color: #1B4238;
}}

QPushButton#killBtn {{
    background-color: #C81E3E;
    color: #FFFFFF;
    border: 1px solid {RED};
    border-radius: 5px;
    font-weight: 700;
    padding: 6px 14px;
}}

QPushButton#killBtn:hover {{
    background-color: {RED};
    border-color: #FF8599;
}}

QPushButton#killBtn:pressed {{
    background-color: #9F1230;
}}

QPushButton#dangerOutlineBtn {{
    background-color: rgba(255, 77, 106, 0.12);
    color: #FF8599;
    border: 1px solid {RED};
    border-radius: 5px;
    font-weight: 700;
    padding: 6px 12px;
}}

QPushButton#dangerOutlineBtn:hover {{
    background-color: rgba(255, 77, 106, 0.28);
    color: #FFFFFF;
}}

QPushButton#dangerOutlineBtn:disabled {{
    background-color: #161822;
    color: {TEXT_DIM};
    border-color: #2B2430;
}}

QPushButton#navBtn {{
    background-color: transparent;
    color: {TEXT_MUTED};
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 6px 14px;
    font-weight: 600;
}}

QPushButton#navBtn:hover {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border-color: {BORDER};
}}

QPushButton#navBtn:checked {{
    background-color: rgba(56, 189, 248, 0.15);
    color: {CYAN};
    border: 1px solid rgba(56, 189, 248, 0.55);
}}

QPushButton#chipBtn {{
    background-color: {BG_INPUT};
    color: {TEXT_MUTED};
    border: 1px solid {BORDER};
    border-radius: 11px;
    padding: 3px 10px;
    font-size: 8.5pt;
    font-weight: 500;
}}

QPushButton#chipBtn:hover {{
    color: {TEXT_PRIMARY};
    border-color: {BORDER_BRIGHT};
    background-color: {BG_ELEVATED};
}}

QPushButton#chipBtn:checked {{
    background-color: rgba(56, 189, 248, 0.18);
    color: {CYAN};
    border: 1px solid {CYAN};
    font-weight: 600;
}}

QPushButton#miniBtn {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_BRIGHT};
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 8pt;
}}

QPushButton#miniBtn:hover {{
    background-color: {BG_HOVER};
    border-color: {CYAN};
}}

QPushButton#miniDangerBtn {{
    background-color: rgba(255, 77, 106, 0.14);
    color: #FF8095;
    border: 1px solid rgba(255, 77, 106, 0.65);
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 600;
}}

QPushButton#miniDangerBtn:hover {{
    background-color: {RED};
    color: #FFFFFF;
}}

QPushButton#miniGreenBtn {{
    background-color: rgba(0, 200, 150, 0.14);
    color: {GREEN};
    border: 1px solid rgba(0, 200, 150, 0.65);
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 600;
}}

QPushButton#miniGreenBtn:hover {{
    background-color: {GREEN};
    color: #061310;
}}

QPushButton#miniGreenBtn:disabled, QPushButton#miniDangerBtn:disabled {{
    background-color: #131A26;
    color: {TEXT_DIM};
    border-color: {BORDER};
}}

/* ==================== Inputs ==================== */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: {BG_INPUT};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_BRIGHT};
    border-radius: 5px;
    padding: 5px 9px;
    min-height: 22px;
}}

QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {CYAN};
    background-color: #101929;
}}

QLineEdit::placeholder {{
    color: {TEXT_DIM};
}}

QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 22px;
    border-left: 1px solid {BORDER};
}}

QComboBox QAbstractItemView {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_BRIGHT};
    selection-background-color: {BG_SELECTED};
    selection-color: {CYAN};
    outline: 0;
    padding: 3px;
}}

QTextEdit, QPlainTextEdit {{
    background-color: {BG_INPUT};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER};
    border-radius: 5px;
    padding: 5px 7px;
}}

QCheckBox {{
    spacing: 6px;
    color: {TEXT_MUTED};
    background-color: transparent;
}}

QCheckBox:hover {{
    color: {TEXT_PRIMARY};
}}

QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 3px;
    border: 1px solid {BORDER_BRIGHT};
    background-color: {BG_INPUT};
}}

QCheckBox::indicator:checked {{
    background-color: {CYAN};
    border-color: {CYAN};
    image: url(__PW_CHECK_ICON__);
}}

/* ==================== Tables & Headers ==================== */
QTableWidget, QTableView {{
    background-color: {BG_CARD};
    alternate-background-color: #101622;
    color: {TEXT_PRIMARY};
    gridline-color: #1A2332;
    border: 1px solid {BORDER};
    border-radius: 5px;
    outline: 0;
    selection-background-color: {BG_SELECTED};
    selection-color: {TEXT_PRIMARY};
}}

QTableWidget::item, QTableView::item {{
    padding: 3px 6px;
    border-bottom: 1px solid #172030;
}}

QTableWidget::item:hover {{
    background-color: rgba(56, 189, 248, 0.08);
}}

QTableWidget::item:selected {{
    background-color: {BG_SELECTED};
    color: {TEXT_PRIMARY};
}}

QHeaderView {{
    background-color: {BG_ELEVATED};
    border: none;
}}

QHeaderView::section {{
    background-color: {BG_ELEVATED};
    color: {TEXT_MUTED};
    border: none;
    border-right: 1px solid {BORDER};
    border-bottom: 1px solid {BORDER_BRIGHT};
    padding: 6px 6px;
    font-size: 8.5pt;
    font-weight: 600;
}}

QHeaderView::section:last {{
    border-right: none;
}}

QTableCornerButton::section {{
    background-color: {BG_ELEVATED};
    border: none;
    border-bottom: 1px solid {BORDER_BRIGHT};
}}

/* ==================== Lists ==================== */
QListWidget {{
    background-color: {BG_CARD};
    border: 1px solid {BORDER};
    border-radius: 5px;
    outline: 0;
    padding: 3px;
}}

QListWidget::item {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 5px;
    margin: 2px 1px;
    padding: 0px;
}}

QListWidget::item:hover {{
    background-color: rgba(30, 43, 66, 0.65);
    border-color: {BORDER_BRIGHT};
}}

QListWidget::item:selected {{
    background-color: {BG_SELECTED};
    border: 1px solid rgba(56, 189, 248, 0.6);
}}

/* ==================== Tabs ==================== */
QTabWidget::pane {{
    background-color: {BG_CARD};
    border: 1px solid {BORDER};
    border-radius: 6px;
    top: -1px;
}}

QTabBar {{
    background-color: transparent;
}}

QTabBar::tab {{
    background-color: {BG_INPUT};
    color: {TEXT_MUTED};
    border: 1px solid {BORDER};
    border-bottom: none;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    padding: 7px 16px;
    margin-right: 4px;
    font-weight: 600;
}}

QTabBar::tab:hover {{
    color: {TEXT_PRIMARY};
    background-color: {BG_ELEVATED};
}}

QTabBar::tab:selected {{
    background-color: {BG_CARD};
    color: {CYAN};
    border-color: {BORDER_BRIGHT};
    border-top: 2px solid {CYAN};
}}

/* ==================== GroupBox ==================== */
QGroupBox {{
    background-color: {BG_CARD};
    border: 1px solid {BORDER};
    border-radius: 6px;
    margin-top: 10px;
    padding: 10px 8px 8px 8px;
    font-weight: 600;
    color: {TEXT_MUTED};
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 6px;
    background-color: {BG_CARD};
    color: {CYAN};
}}

/* ==================== Splitter ==================== */
QSplitter::handle {{
    background-color: {BG_ROOT};
}}

QSplitter::handle:horizontal {{
    width: 6px;
    margin: 2px 0;
}}

QSplitter::handle:vertical {{
    height: 6px;
    margin: 0 2px;
}}

QSplitter::handle:hover {{
    background-color: rgba(56, 189, 248, 0.35);
}}

/* ==================== ScrollBars ==================== */
QScrollBar:vertical {{
    background-color: {BG_ROOT};
    width: 9px;
    margin: 0px;
    border-radius: 4px;
}}

QScrollBar::handle:vertical {{
    background-color: #2A374D;
    min-height: 28px;
    border-radius: 4px;
    margin: 1px;
}}

QScrollBar::handle:vertical:hover {{
    background-color: #3E5375;
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    height: 0px;
}}

QScrollBar:horizontal {{
    background-color: {BG_ROOT};
    height: 9px;
    margin: 0px;
    border-radius: 4px;
}}

QScrollBar::handle:horizontal {{
    background-color: #2A374D;
    min-width: 28px;
    border-radius: 4px;
    margin: 1px;
}}

QScrollBar::handle:horizontal:hover {{
    background-color: #3E5375;
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    width: 0px;
}}

/* ==================== ProgressBar ==================== */
QProgressBar {{
    background-color: {BG_INPUT};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_BRIGHT};
    border-radius: 4px;
    text-align: center;
    font-family: {FONT_CSS_MONO};
    font-size: 7.8pt;
    font-weight: 600;
    min-height: 18px;
}}

QProgressBar::chunk {{
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0284C7, stop:1 {CYAN});
    border-radius: 3px;
}}

/* ==================== ToolTip & Menu ==================== */
QToolTip {{
    background-color: #0F172A;
    color: {TEXT_PRIMARY};
    border: 1px solid {CYAN};
    border-radius: 4px;
    padding: 5px 8px;
    font-size: 8.5pt;
}}

QMenu {{
    background-color: {BG_ELEVATED};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_BRIGHT};
    border-radius: 5px;
    padding: 4px;
}}

QMenu::item {{
    padding: 5px 20px;
    border-radius: 3px;
}}

QMenu::item:selected {{
    background-color: {BG_SELECTED};
    color: {CYAN};
}}

QStatusBar {{
    background-color: {BG_CARD};
    color: {TEXT_MUTED};
    border-top: 1px solid {BORDER};
    font-size: 8.3pt;
}}
"""


def _render_icon_pixmap(size: int) -> QPixmap:
    """Render a crisp dark quant weather emblem at exact pixel size."""
    px = QPixmap(size, size)
    px.fill(Qt.GlobalColor.transparent)

    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    s = float(size)
    margin = max(1.0, s * 0.06)
    rect = QRectF(margin, margin, s - 2 * margin, s - 2 * margin)
    radius = s * 0.22

    # Dark rounded square background
    bg_grad = QLinearGradient(0, 0, s, s)
    bg_grad.setColorAt(0.0, QColor("#172235"))
    bg_grad.setColorAt(0.55, QColor("#0F1624"))
    bg_grad.setColorAt(1.0, QColor("#090D14"))
    p.setPen(QPen(QColor(CYAN), max(1.0, s * 0.032)))
    p.setBrush(QBrush(bg_grad))
    p.drawRoundedRect(rect, radius, radius)

    # Subtle radial glow behind barometer curve
    glow = QRadialGradient(QPointF(s * 0.50, s * 0.52), s * 0.40)
    glow.setColorAt(0.0, QColor(56, 189, 248, 70))
    glow.setColorAt(0.6, QColor(0, 200, 150, 26))
    glow.setColorAt(1.0, QColor(11, 15, 23, 0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(glow))
    p.drawRoundedRect(rect.adjusted(2, 2, -2, -2), radius * 0.85, radius * 0.85)

    # Subtle horizontal grid line for terminal feel
    if size >= 32:
        grid_pen = QPen(QColor(148, 163, 184, 48), max(1.0, s * 0.014))
        grid_pen.setStyle(Qt.PenStyle.DashLine)
        p.setPen(grid_pen)
        p.drawLine(QPointF(s * 0.17, s * 0.62), QPointF(s * 0.83, s * 0.62))
        p.drawLine(QPointF(s * 0.17, s * 0.39), QPointF(s * 0.83, s * 0.39))

    # Cyan barometer wave
    wave = QPainterPath()
    wave.moveTo(s * 0.16, s * 0.60)
    wave.cubicTo(s * 0.28, s * 0.60, s * 0.31, s * 0.33, s * 0.46, s * 0.41)
    wave.cubicTo(s * 0.59, s * 0.48, s * 0.63, s * 0.26, s * 0.84, s * 0.28)
    wave_pen = QPen(QColor(CYAN), max(1.8, s * 0.082), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(wave_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(wave)

    # Emerald alpha tick / lightning accent rising across right side
    bolt = QPainterPath()
    bolt.moveTo(s * 0.24, s * 0.77)
    bolt.lineTo(s * 0.44, s * 0.60)
    bolt.lineTo(s * 0.54, s * 0.70)
    bolt.lineTo(s * 0.78, s * 0.43)
    bolt_pen = QPen(QColor(GREEN), max(1.8, s * 0.075), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(bolt_pen)
    p.drawPath(bolt)

    # Peak highlight node
    node_r = max(1.5, s * 0.068)
    p.setPen(QPen(QColor("#FFFFFF"), max(0.8, s * 0.022)))
    p.setBrush(QBrush(QColor(GREEN)))
    p.drawEllipse(QPointF(s * 0.78, s * 0.43), node_r, node_r)

    p.end()
    return px


def build_app_icon(size: int = 128) -> QIcon:
    """Build a multi-resolution QIcon with a crisp procedural quant weather glyph."""
    icon = QIcon()
    sizes = sorted({16, 24, 32, 48, 64, 128, 256, int(size)})
    for sz in sizes:
        if sz > 0:
            icon.addPixmap(_render_icon_pixmap(sz))
    return icon


def _pixmap_to_png_bytes(pixmap: QPixmap) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = pixmap.save(buf, "PNG")
    data = bytes(buf.data())
    buf.close()
    if not ok or not data:
        raise RuntimeError("Failed to encode QPixmap as PNG bytes")
    return data


def save_app_ico(path: Path) -> None:
    """Save a multi-resolution Windows .ico file backed by PNG frames (zero Pillow)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    sizes = [16, 32, 48, 64, 128, 256]
    entries: list[tuple[int, bytes]] = []
    for sz in sizes:
        entries.append((sz, _pixmap_to_png_bytes(_render_icon_pixmap(sz))))

    # ICONDIR header: reserved=0, type=1 (icon), count=len(entries)
    header = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    dir_chunks: list[bytes] = []
    blob_chunks: list[bytes] = []

    for sz, png_bytes in entries:
        w = 0 if sz >= 256 else sz
        h = 0 if sz >= 256 else sz
        dir_chunks.append(
            struct.pack(
                "<BBBBHHII",
                w,
                h,
                0,   # color count
                0,   # reserved
                1,   # color planes
                32,  # bits per pixel
                len(png_bytes),
                offset,
            )
        )
        blob_chunks.append(png_bytes)
        offset += len(png_bytes)

    payload = header + b"".join(dir_chunks) + b"".join(blob_chunks)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_bytes(payload)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


_CHECK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
    '<path d="M3.2 8.4 L6.4 11.6 L12.8 4.4" fill="none" stroke="#06121E" '
    'stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)


def _ensure_check_svg() -> Path:
    svg_path = DATA_DIR / "ui_check.svg"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not svg_path.exists() or svg_path.read_text(encoding="utf-8") != _CHECK_SVG:
            tmp_path = svg_path.with_name(f".{svg_path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(_CHECK_SVG, encoding="utf-8")
            os.replace(tmp_path, svg_path)
    except Exception:
        pass
    return svg_path


def apply_theme(app: QApplication) -> None:
    """Apply dark quant stylesheet, typography, icon, and PyQtGraph defaults."""
    app.setFont(make_ui_font(9))
    svg_url = _ensure_check_svg().as_posix()
    app.setStyleSheet(DARK_QUANT_QSS.replace("__PW_CHECK_ICON__", svg_url))
    app.setWindowIcon(build_app_icon(128))
    try:
        import pyqtgraph as pg

        pg.setConfigOptions(antialias=True, background=BG_CARD, foreground=TEXT_MUTED)
    except Exception:
        pass
