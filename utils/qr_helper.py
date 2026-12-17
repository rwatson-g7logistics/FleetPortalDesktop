"""
FleetPortalDesktop/utils/qr_helper.py
-------------------------------------
Unified QR Code Engine and Dialog for G7 Fleet Portal Desktop.
Uses direct QPainter vector rendering on US Letter (4 columns x 6 rows,
24 badges per page, 1.75" x 1.60" each) for consistent macOS/Windows scaling,
provider-stripped unit display labels, Google Drive cloud sync, and the
interactive QR Generator modal.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import qrcode
from qrcode.constants import ERROR_CORRECT_M

from PySide6.QtCore import Qt, QMarginsF, QRectF
from PySide6.QtGui import QColor, QFont, QPageLayout, QPageSize, QPainter, QPen
from PySide6.QtPrintSupport import QPrinter
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QTabWidget, QTextEdit,
    QVBoxLayout, QWidget,
)

from cloud_sync import upload_file_to_drive_sync
from config import SUBFOLDER_QR_CODES
from utils.platform_helper import get_app_data_directory, get_default_font_family
from utils.unit_id_helper import clean_vin_value, strip_provider_prefix

if TYPE_CHECKING:
    from db_manager import DatabaseManager


# --- GRID LAYOUT CONSTANTS (US LETTER, 24 LABELS/PAGE) ---
QR_COLS = 4
QR_ROWS = 6
PAGE_MARGIN_IN = 0.35
BADGE_WIDTH_IN = 1.75
BADGE_HEIGHT_IN = 1.60
GAP_X_IN = 0.14
GAP_Y_IN = 0.12
QR_SIZE_IN = 1.00


# =====================================================================
# --- 1. CORE RENDERING ENGINE ---
# =====================================================================

def clean_vin(raw_vin: str) -> str:
    """
    Strips whitespace, control characters, newlines, invisible Unicode,
    and non-standard symbols to avoid ghost characters in the QR payload.
    """
    return clean_vin_value(raw_vin)


def _draw_qr_badge(
    painter: QPainter,
    x: float,
    y: float,
    badge_w: float,
    badge_h: float,
    dpi: float,
    display_uid: str,
    vin: str,
    header_font: QFont,
    vin_font: QFont,
) -> None:
    """Draws a single vector-crisp QR sticker badge onto the active QPainter."""
    badge_rect = QRectF(x, y, badge_w, badge_h)
    pad_x = 0.08 * dpi
    corner_r = 0.08 * dpi

    # Rounded badge border (cut guide)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(QColor("#FFFFFF"))
    painter.setPen(QPen(QColor("#45475A"), max(1.0, 0.012 * dpi)))
    painter.drawRoundedRect(badge_rect, corner_r, corner_r)

    # Top Unit ID Header
    label_text = display_uid if display_uid.upper().startswith("UNIT") else f"UNIT {display_uid}"
    painter.setFont(header_font)
    painter.setPen(QColor("#11111B"))
    title_rect = QRectF(x + pad_x, y + 0.06 * dpi, badge_w - 2 * pad_x, 0.21 * dpi)
    painter.drawText(title_rect, Qt.AlignmentFlag.AlignCenter, label_text)

    # Vector QR Code Matrix (integer-snapped cells prevent anti-aliasing hairline gaps)
    qr = qrcode.QRCode(
        version=1,
        error_correction=ERROR_CORRECT_M,
        box_size=1,
        border=2,
    )
    qr.add_data(vin)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    count = len(matrix)

    qr_box = min(QR_SIZE_IN * dpi, badge_w - 2 * pad_x, badge_h * 0.65)
    cell_px = max(1, int(qr_box // count))
    actual_qr_px = cell_px * count
    qr_x = int(x + (badge_w - actual_qr_px) / 2.0)
    qr_y = int(y + 0.29 * dpi + (qr_box - actual_qr_px) / 2.0)

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    black = QColor("#000000")
    for r_idx, row in enumerate(matrix):
        py = qr_y + r_idx * cell_px
        for c_idx, is_dark in enumerate(row):
            if is_dark:
                painter.fillRect(qr_x + c_idx * cell_px, py, cell_px, cell_px, black)

    # Bottom VIN String
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setFont(vin_font)
    painter.setPen(QColor("#313244"))
    vin_rect = QRectF(x + pad_x, y + badge_h - 0.27 * dpi, badge_w - 2 * pad_x, 0.19 * dpi)
    painter.drawText(vin_rect, Qt.AlignmentFlag.AlignCenter, vin)


def export_grid_to_pdf(
    items: List[Dict[str, str]],
    default_filename: str,
    parent_widget: Optional[QWidget] = None,
    upload_to_drive: bool = True,
) -> str:
    """
    Renders items into a 4x6 vector PDF grid (24 badges per US Letter page),
    saves locally under FPD / QR Codes, and optionally uploads to Google Drive.
    """
    valid_items: List[Tuple[str, str]] = []
    for item in items:
        raw_uid = str(item.get("unit_number") or item.get("unit_id") or item.get("vehicle_id", "")).strip()
        prov = str(item.get("provider", "")).strip()
        display_uid = strip_provider_prefix(raw_uid, known_provider=prov)["unit_id"] or raw_uid or "UNIT"
        vin = clean_vin(item.get("vin", ""))
        if vin:
            valid_items.append((display_uid, vin))

    if not valid_items:
        if parent_widget:
            QMessageBox.warning(parent_widget, "QR Generation", "No valid VINs found to render.")
        return ""

    # 1. Resolve Local Output Directory & Filepath
    qr_dir = get_app_data_directory() / SUBFOLDER_QR_CODES
    os.makedirs(qr_dir, exist_ok=True)
    pdf_path = str(qr_dir / default_filename)

    # 2. Configure Printer with Explicit US Letter Layout & Margins
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(pdf_path)
    page_layout = QPageLayout(
        QPageSize(QPageSize.PageSizeId.Letter),
        QPageLayout.Orientation.Portrait,
        QMarginsF(PAGE_MARGIN_IN, PAGE_MARGIN_IN, PAGE_MARGIN_IN, PAGE_MARGIN_IN),
        QPageLayout.Unit.Inch,
    )
    printer.setPageLayout(page_layout)

    painter = QPainter()
    if not painter.begin(printer):
        if parent_widget:
            QMessageBox.warning(parent_widget, "PDF Error", f"Could not write QR PDF to:\n{pdf_path}")
        return ""

    dpi = float(printer.resolution())
    paint_rect = printer.pageLayout().paintRectPixels(printer.resolution())
    printable_w = float(paint_rect.width())
    printable_h = float(paint_rect.height())

    gap_x = GAP_X_IN * dpi
    gap_y = GAP_Y_IN * dpi
    badge_w = min(BADGE_WIDTH_IN * dpi, (printable_w - (QR_COLS - 1) * gap_x) / QR_COLS)
    badge_h = min(BADGE_HEIGHT_IN * dpi, (printable_h - (QR_ROWS - 1) * gap_y) / QR_ROWS)

    grid_w = QR_COLS * badge_w + (QR_COLS - 1) * gap_x
    grid_h = QR_ROWS * badge_h + (QR_ROWS - 1) * gap_y
    offset_x = max(0.0, (printable_w - grid_w) / 2.0)
    offset_y = max(0.0, (printable_h - grid_h) / 2.0)

    header_font = QFont(get_default_font_family())
    header_font.setPointSizeF(8.5)
    header_font.setBold(True)

    vin_font = QFont("Courier New")
    vin_font.setStyleHint(QFont.StyleHint.TypeWriter)
    vin_font.setPointSizeF(6.5)
    vin_font.setBold(True)

    per_page = QR_COLS * QR_ROWS

    # 3. Render Paginated 4x6 Badge Grid
    try:
        for idx, (display_uid, vin) in enumerate(valid_items):
            if idx > 0 and idx % per_page == 0:
                printer.newPage()
            slot = idx % per_page
            row = slot // QR_COLS
            col = slot % QR_COLS
            bx = offset_x + col * (badge_w + gap_x)
            by = offset_y + row * (badge_h + gap_y)
            _draw_qr_badge(painter, bx, by, badge_w, badge_h, dpi, display_uid, vin, header_font, vin_font)
    finally:
        painter.end()

    if not upload_to_drive:
        return pdf_path

    # 4. Upload Compiled PDF to Google Drive
    success, web_link, err_msg = upload_file_to_drive_sync(
        local_filepath=pdf_path,
        drive_filename=default_filename,
        subfolder_name=SUBFOLDER_QR_CODES,
    )

    # 5. Feedback Notification
    if parent_widget:
        if success:
            QMessageBox.information(
                parent_widget,
                "Google Drive Sync Complete",
                f"✅ QR Code Sheet generated and uploaded successfully!\n\n"
                f"File: {default_filename}\n\nLink: {web_link}",
            )
        else:
            QMessageBox.warning(
                parent_widget,
                "Google Drive Sync Warning",
                f"⚠️ QR Sheet saved locally, but failed to upload to Google Drive.\n\n"
                f"Details: {err_msg}",
            )

    return web_link


# =====================================================================
# --- 2. UNIFIED INTERACTIVE QR DIALOG ---
# =====================================================================

class QRGeneratorDialog(QDialog):
    """Unified modal supporting Multi-select Fleet Roster, Single Unit, and Custom Paste."""

    def __init__(self, db_manager: DatabaseManager, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.db = db_manager
        self.setWindowTitle("QR Code Label Generator")
        self.resize(680, 520)
        self.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")
        self.init_ui()

    def init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        lbl_header = QLabel("🖨️ Fleet QR Code Generator (4-Across / 24 per Sheet)")
        lbl_header.setFont(QFont(get_default_font_family(), 14, QFont.Weight.Bold))
        lbl_header.setStyleSheet("color: #89B4FA;")
        layout.addWidget(lbl_header)

        self.tabs = QTabWidget()
        self.tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #313244; border-radius: 6px; }
            QTabBar::tab {
                background: #181825; color: #CDD6F4; padding: 8px 16px;
                border-top-left-radius: 4px; border-top-right-radius: 4px;
            }
            QTabBar::tab:selected { background: #313244; color: #89B4FA; font-weight: bold; }
        """)

        # Tab 1: Fleet Multi-Select
        self.tab_roster = QWidget()
        self.init_roster_tab()
        self.tabs.addTab(self.tab_roster, "Fleet Selection")

        # Tab 2: Single Unit Search
        self.tab_single = QWidget()
        self.init_single_tab()
        self.tabs.addTab(self.tab_single, "Single Unit")

        # Tab 3: Custom Raw VIN Paste
        self.tab_custom = QWidget()
        self.init_custom_tab()
        self.tabs.addTab(self.tab_custom, "Custom Paste")

        layout.addWidget(self.tabs)

        btn_close = QPushButton("Close")
        btn_close.setFixedHeight(34)
        btn_close.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 5px;")
        btn_close.clicked.connect(self.reject)
        layout.addWidget(btn_close)

    def init_roster_tab(self) -> None:
        tab_layout = QVBoxLayout(self.tab_roster)
        tab_layout.setContentsMargins(12, 12, 12, 12)

        ctrl_layout = QHBoxLayout()
        btn_select_all = QPushButton("Select All")
        btn_select_all.clicked.connect(lambda: self.set_table_selection(True))
        btn_clear_all = QPushButton("Clear Selection")
        btn_clear_all.clicked.connect(lambda: self.set_table_selection(False))

        ctrl_layout.addWidget(btn_select_all)
        ctrl_layout.addWidget(btn_clear_all)
        ctrl_layout.addStretch()

        btn_gen_roster = QPushButton("⚡ Generate PDF Sheet")
        btn_gen_roster.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 5px; padding: 6px 12px;"
        )
        btn_gen_roster.clicked.connect(self.generate_from_roster)
        ctrl_layout.addWidget(btn_gen_roster)

        tab_layout.addLayout(ctrl_layout)

        self.tbl_units = QTableWidget()
        self.tbl_units.setColumnCount(3)
        self.tbl_units.setHorizontalHeaderLabels(["Print?", "Unit ID", "VIN"])
        self.tbl_units.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_units.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_units.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.tbl_units.setStyleSheet("background-color: #181825; gridline-color: #313244; color: #CDD6F4;")
        tab_layout.addWidget(self.tbl_units)

        self.populate_roster()

    def populate_roster(self) -> None:
        df = self.db.get_all_vehicles()
        if df.empty:
            return

        def sort_key(row):
            raw = str(row.get("unit_number") or row.get("unit_id") or row.get("vehicle_id", ""))
            uid = strip_provider_prefix(raw, str(row.get("provider", "")))["unit_id"]
            return int(uid) if uid.isdigit() else 999999

        records = df.to_dict("records")
        records.sort(key=sort_key)

        self.tbl_units.setRowCount(len(records))
        for row_idx, row in enumerate(records):
            prov = str(row.get("provider", "")).strip()
            raw = str(row.get("unit_number") or row.get("unit_id") or row.get("vehicle_id", ""))
            vid = strip_provider_prefix(raw, known_provider=prov)["unit_id"] or raw
            vin = clean_vin(str(row.get("vin", "")))

            item_chk = QTableWidgetItem()
            item_chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            item_chk.setCheckState(Qt.CheckState.Checked)

            item_vid = QTableWidgetItem(vid)
            item_vid.setData(Qt.ItemDataRole.UserRole, prov)
            item_vin = QTableWidgetItem(vin)

            self.tbl_units.setItem(row_idx, 0, item_chk)
            self.tbl_units.setItem(row_idx, 1, item_vid)
            self.tbl_units.setItem(row_idx, 2, item_vin)

    def set_table_selection(self, check: bool) -> None:
        state = Qt.CheckState.Checked if check else Qt.CheckState.Unchecked
        for r in range(self.tbl_units.rowCount()):
            item = self.tbl_units.item(r, 0)
            if item:
                item.setCheckState(state)

    def generate_from_roster(self) -> None:
        selected_items = []
        for r in range(self.tbl_units.rowCount()):
            chk = self.tbl_units.item(r, 0)
            if chk and chk.checkState() == Qt.CheckState.Checked:
                item_vid = self.tbl_units.item(r, 1)
                item_vin = self.tbl_units.item(r, 2)
                if item_vid and item_vin:
                    vid = item_vid.text().strip()
                    prov = str(item_vid.data(Qt.ItemDataRole.UserRole) or "")
                    vin = item_vin.text().strip()
                    if vin:
                        selected_items.append({"vehicle_id": vid, "unit_id": vid, "provider": prov, "vin": vin})

        if not selected_items:
            QMessageBox.warning(self, "No Units Selected", "Select at least one unit.")
            return

        export_grid_to_pdf(selected_items, "Master_Fleet_QR_Labels.pdf", parent_widget=self)

    def init_single_tab(self) -> None:
        tab_layout = QVBoxLayout(self.tab_single)
        tab_layout.setContentsMargins(12, 12, 12, 12)
        tab_layout.setSpacing(10)

        tab_layout.addWidget(QLabel("Unit ID:"))
        self.txt_single_vid = QLineEdit()
        self.txt_single_vid.setFixedHeight(32)
        self.txt_single_vid.setStyleSheet(
            "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding-left: 8px;"
        )
        tab_layout.addWidget(self.txt_single_vid)

        tab_layout.addWidget(QLabel("VIN (17 Characters):"))
        self.txt_single_vin = QLineEdit()
        self.txt_single_vin.setMaxLength(17)
        self.txt_single_vin.setFixedHeight(32)
        self.txt_single_vin.setStyleSheet(
            "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding-left: 8px;"
        )
        tab_layout.addWidget(self.txt_single_vin)

        tab_layout.addStretch()

        btn_single_gen = QPushButton("⚡ Generate Single Label")
        btn_single_gen.setFixedHeight(38)
        btn_single_gen.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 5px;"
        )
        btn_single_gen.clicked.connect(self.generate_single)
        tab_layout.addWidget(btn_single_gen)

    def generate_single(self) -> None:
        raw_vid = self.txt_single_vid.text().strip()
        vid = strip_provider_prefix(raw_vid)["unit_id"] or raw_vid
        vin = clean_vin(self.txt_single_vin.text().strip())
        if not vid or not vin:
            QMessageBox.warning(self, "Validation Error", "Unit ID and VIN are required.")
            return

        export_grid_to_pdf([{"vehicle_id": vid, "unit_id": vid, "vin": vin}], f"QR_Label_{vid}.pdf", parent_widget=self)

    def init_custom_tab(self) -> None:
        tab_layout = QVBoxLayout(self.tab_custom)
        tab_layout.setContentsMargins(12, 12, 12, 12)
        tab_layout.setSpacing(8)

        tab_layout.addWidget(QLabel("Paste raw VINs or 'UnitID, VIN' rows (one per line):"))
        self.txt_custom_input = QTextEdit()
        self.txt_custom_input.setPlaceholderText("AMZN_101, 1FTNE2EW0KDC...\nKB-102, 1FTNE2EW1KDC...\n1FTNE2EW2KDC...")
        self.txt_custom_input.setStyleSheet(
            "background-color: #181825; color: #CDD6F4; border: 1px solid #313244; border-radius: 5px;"
        )
        tab_layout.addWidget(self.txt_custom_input)

        btn_custom_gen = QPushButton("⚡ Parse & Generate Bulk Grid")
        btn_custom_gen.setFixedHeight(38)
        btn_custom_gen.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 5px;"
        )
        btn_custom_gen.clicked.connect(self.generate_custom)
        tab_layout.addWidget(btn_custom_gen)

    def generate_custom(self) -> None:
        lines = self.txt_custom_input.toPlainText().strip().split("\n")
        items = []
        for idx, line in enumerate(lines, start=1):
            line = line.strip()
            if not line:
                continue

            if "," in line:
                parts = line.split(",", 1)
                raw_vid = parts[0].strip()
                vid = strip_provider_prefix(raw_vid)["unit_id"] or raw_vid
                vin = clean_vin(parts[1].strip())
            else:
                vid = f"Unit-{idx}"
                vin = clean_vin(line)

            if vin:
                items.append({"vehicle_id": vid, "unit_id": vid, "vin": vin})

        if not items:
            QMessageBox.warning(self, "Empty Input", "No valid VINs could be parsed.")
            return

        export_grid_to_pdf(items, "Custom_Batch_QR_Labels.pdf", parent_widget=self)