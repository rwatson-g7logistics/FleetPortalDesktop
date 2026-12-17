"""
views/vehicle_profile.py
------------------------
Detailed profile view for a specific fleet unit. Displays full specifications,
live compliance status, dynamic PM intervals, combined Shop + In-House Parts spend,
and tabbed maintenance/parts history. Includes one-click document viewers, unit QR
printing, and retirement auditing.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from cloud_sync import retire_unit_cloud, upload_file_to_drive_sync
from config import SUBFOLDER_PAVE
from utils.date_picker import DatePickerEdit
from utils.fuel_card_manager import FuelCardDialog
from utils.pave import generate_pave_pdf
from utils.platform_helper import get_app_data_directory, get_default_font_family
from utils.profile_card_builder import build_specs_card, build_telemetry_card
from utils.qr_helper import clean_vin, export_grid_to_pdf
from utils.spell_checker import SpellCheckTextEdit
from utils.unit_id_helper import build_lookup_keys, strip_provider_prefix
from views.maintenance_table import MaintenanceHistoryWidget
from views.unit_parts_table import UnitPartsHistoryWidget, get_unit_spend_totals

if TYPE_CHECKING:
    from db_manager import DatabaseManager


class RetireUnitDialog(QDialog):
    """Modal dialog to retire a unit with digital signature, final mileage, and PAVE outtake."""

    def __init__(self, vehicle_data: dict, parent=None):
        super().__init__(parent)
        self.v_data = vehicle_data
        self.retire_payload: dict = {}
        self.pave_source_path: str = ""

        uid = str(self.v_data.get("vehicle_id", ""))
        self.setWindowTitle(f"Retire Vehicle — {uid}")
        self.setFixedSize(540, 660)
        self.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")
        self.init_ui()

    def init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)

        uid = str(self.v_data.get("vehicle_id", ""))
        prov = str(self.v_data.get("provider", "N/A"))
        raw_id_src = str(self.v_data.get("unit_number") or self.v_data.get("unit_id") or uid)
        display_num = strip_provider_prefix(raw_id_src, known_provider=prov)["unit_id"] or uid
        spec = f"{self.v_data.get('make', '')} {self.v_data.get('model', '')}".strip() or "N/A"
        vin = str(self.v_data.get("vin", "N/A"))

        lbl_warning = QLabel(
            f"⚠️ <b>Retiring Unit: {display_num} ({spec})</b><br>"
            f"<span style='color: #A6ADC8;'>Provider: {prov} | VIN: {vin} | Key: {uid}</span><br>"
            "This will archive the record to <b>FPD_Retired_Sheet</b> in Google Drive."
        )
        lbl_warning.setStyleSheet("color: #F38BA8; font-size: 12px; line-height: 1.4;")
        lbl_warning.setWordWrap(True)
        layout.addWidget(lbl_warning)

        form = QFormLayout()
        form.setVerticalSpacing(12)
        form.setHorizontalSpacing(16)

        # 1. Retirement Date Picker
        self.txt_date = DatePickerEdit(placeholder="YYYY-MM-DD", date_format="yyyy-MM-dd", default_today=True)

        # 2. Final Recorded Mileage
        raw_mil = str(self.v_data.get("mileage", 0) or 0).replace(",", "").split(".")[0]
        cur_mil = int(raw_mil) if raw_mil.isdigit() else 0
        self.spin_final_mileage = QSpinBox()
        self.spin_final_mileage.setRange(0, 1000000)
        self.spin_final_mileage.setValue(cur_mil)

        # 3. Reason Selection
        self.cmb_reason = QComboBox()
        self.cmb_reason.addItems([
            "De-fleeted / End of Lease",
            "Total Loss / Accident",
            "Engine / Transmission Failure",
            "High Mileage / Wear",
            "Sold",
            "Other",
        ])

        # 4. Notes (mounted directly in form layout so toPlainText() captures user input)
        self.txt_notes = SpellCheckTextEdit()
        self.txt_notes.setFixedHeight(68)
        self.txt_notes.setPlaceholderText("Disposition details, insurance claim #, etc.")

        # 5. Camera Uninstalled Status
        self.cmb_cam_uninstalled = QComboBox()
        self.cmb_cam_uninstalled.addItems(["No", "Yes"])

        # 6. PAVE Outtake Upload
        pave_widget = QWidget()
        pave_layout = QHBoxLayout(pave_widget)
        pave_layout.setContentsMargins(0, 0, 0, 0)
        pave_layout.setSpacing(8)

        self.lbl_pave_status = QLabel("No file attached")
        self.lbl_pave_status.setStyleSheet("color: #A6ADC8; font-size: 11px;")

        btn_browse_pave = QPushButton("📎 Attach Outtake")
        btn_browse_pave.setFixedHeight(32)
        btn_browse_pave.setFixedWidth(130)
        btn_browse_pave.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_browse_pave.setStyleSheet("background-color: #313244; color: #89B4FA; border-radius: 5px; font-weight: bold;")
        btn_browse_pave.clicked.connect(self.select_pave_file)

        pave_layout.addWidget(self.lbl_pave_status, stretch=1)
        pave_layout.addWidget(btn_browse_pave)

        # 7. Digital Signature
        self.txt_sig = QLineEdit()
        self.txt_sig.setPlaceholderText("Type Full Name to Sign")

        combo_style = """
            QComboBox {
                background-color: #313244;
                color: #CDD6F4;
                border: 1px solid #45475A;
                border-radius: 5px;
                padding: 4px 10px;
                padding-right: 25px;
                min-height: 32px;
                font-size: 13px;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 25px;
                border-left: 1px solid #45475A;
            }
            QComboBox QAbstractItemView {
                background-color: #181825;
                color: #CDD6F4;
                selection-background-color: #45475A;
                selection-color: #89B4FA;
                border: 1px solid #45475A;
                padding: 4px;
                outline: 0;
            }
            QComboBox QAbstractItemView::item {
                min-height: 32px;
                padding: 6px 10px;
            }
        """

        input_style = """
            background-color: #313244;
            color: #CDD6F4;
            border: 1px solid #45475A;
            border-radius: 5px;
            padding: 4px 10px;
            min-height: 32px;
            font-size: 13px;
        """

        for cb in (self.cmb_reason, self.cmb_cam_uninstalled):
            cb.setStyleSheet(combo_style)
            cb.setMaxVisibleItems(8)

        for w in (self.txt_date, self.spin_final_mileage, self.txt_notes, self.txt_sig):
            w.setStyleSheet(input_style)

        form.addRow("Retirement Date*:", self.txt_date)
        form.addRow("Final Mileage*:", self.spin_final_mileage)
        form.addRow("Reason*:", self.cmb_reason)
        form.addRow("Notes:", self.txt_notes)
        form.addRow("Camera Uninstalled*:", self.cmb_cam_uninstalled)
        form.addRow("PAVE Outtake:", pave_widget)
        form.addRow("Digital Signature*:", self.txt_sig)
        layout.addLayout(form)

        btns = QHBoxLayout()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.setFixedHeight(36)
        btn_cancel.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 6px;")
        btn_cancel.clicked.connect(self.reject)

        btn_retire = QPushButton("🚫 Confirm & Retire Unit")
        btn_retire.setFixedHeight(36)
        btn_retire.setStyleSheet("background-color: #F38BA8; color: #11111B; font-weight: bold; border-radius: 6px;")
        btn_retire.clicked.connect(self.validate_and_retire)

        btns.addWidget(btn_cancel)
        btns.addWidget(btn_retire)
        layout.addLayout(btns)

    def select_pave_file(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Select PAVE Outtake Document", "", "Documents & Images (*.pdf *.png *.jpg *.jpeg *.heic)"
        )
        if file_path:
            self.pave_source_path = file_path
            filename = os.path.basename(file_path)
            self.lbl_pave_status.setText(filename[:22] + "..." if len(filename) > 25 else filename)

    def validate_and_retire(self) -> None:
        sig = self.txt_sig.text().strip()
        if not sig:
            QMessageBox.warning(self, "Signature Required", "You must provide a digital signature to retire this unit.")
            return

        uid = str(self.v_data.get("vehicle_id", ""))
        prov = str(self.v_data.get("provider", ""))
        raw_id_src = str(self.v_data.get("unit_number") or self.v_data.get("unit_id") or uid)
        raw_uid = strip_provider_prefix(raw_id_src, known_provider=prov)["unit_id"] or uid
        pave_cloud_link = ""

        if self.pave_source_path:
            ext = os.path.splitext(self.pave_source_path)[1].lower()
            date_str = datetime.now().strftime("%m-%d-%y")
            pave_dest_name = f"{uid}_PAVE_Outtake_{date_str}.pdf"

            if ext == ".pdf":
                local_pave_pdf = self.pave_source_path
            else:
                paves_dir = str(get_app_data_directory() / "PAVES")
                local_pave_pdf = generate_pave_pdf(
                    unit_id=raw_uid,
                    source_image_path=self.pave_source_path,
                    output_dir=paves_dir,
                )

            if local_pave_pdf and os.path.exists(local_pave_pdf):
                pave_ok, pave_url, _ = upload_file_to_drive_sync(
                    local_filepath=local_pave_pdf,
                    drive_filename=pave_dest_name,
                    subfolder_name=SUBFOLDER_PAVE,
                )
                if pave_ok:
                    pave_cloud_link = pave_url

        self.retire_payload = {
            "vehicle_id": uid,
            "unit_id": raw_uid,
            "provider": prov,
            "make": self.v_data.get("make", ""),
            "model": self.v_data.get("model", ""),
            "year": self.v_data.get("year", ""),
            "vin": self.v_data.get("vin", ""),
            "plate": self.v_data.get("plate", ""),
            "state": self.v_data.get("state", ""),
            "mileage": self.spin_final_mileage.value(),
            "retired_date": self.txt_date.text().strip(),
            "reason": self.cmb_reason.currentText().strip(),
            "notes": self.txt_notes.toPlainText().strip(),
            "camera_uninstalled": self.cmb_cam_uninstalled.currentText().strip(),
            "signature": sig,
            "pave_link": pave_cloud_link,
        }
        self.accept()


class VehicleProfileView(QWidget):
    """Standardized Deep Dive view for a single vehicle, acting as an operational hub."""

    back_requested = Signal()
    log_service_requested = Signal(dict)

    def __init__(self, db_manager: DatabaseManager, vehicle_id: str, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.vehicle_id = str(vehicle_id)
        self.vehicle_data: Dict[Any, Any] = {}
        self.service_history: List[Dict[str, Any]] = []
        self.unit_spend: Dict[str, Any] = {}

        self.load_data()
        self.init_ui()

    def load_data(self) -> None:
        """Fetches vehicle record, recent service logs, and combined Shop + Parts spend."""
        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            stripped = strip_provider_prefix(self.vehicle_id)["unit_id"] or self.vehicle_id
            clean_num = stripped.lstrip("0") or stripped
            lookup_keys = build_lookup_keys(vehicle_id=self.vehicle_id, include_bare_unit=True)
            placeholders = ", ".join("?" for _ in lookup_keys)

            row = cursor.execute(
                "SELECT * FROM master_vehicles WHERE LOWER(vehicle_id) = LOWER(?)",
                (self.vehicle_id,),
            ).fetchone()
            if not row and lookup_keys:
                row = cursor.execute(
                    f"SELECT * FROM master_vehicles WHERE LOWER(vehicle_id) IN ({placeholders}) OR LOWER(unit_id) = LOWER(?) LIMIT 1",
                    (*lookup_keys, stripped),
                ).fetchone()
            if not row and clean_num:
                row = cursor.execute(
                    "SELECT * FROM master_vehicles WHERE vehicle_id LIKE ? LIMIT 1",
                    (f"%_{clean_num}",),
                ).fetchone()

            if row:
                self.vehicle_data = dict(row)
            else:
                df = self.db.get_all_vehicles()
                match = df.iloc[0:0]
                if not df.empty:
                    match = df[
                        (df["vehicle_id"].astype(str) == self.vehicle_id) |
                        (df["vehicle_id"].astype(str).str.endswith(f"_{clean_num}"))
                    ]
                if not match.empty:
                    self.vehicle_data = {str(k): v for k, v in match.iloc[0].items()}
                else:
                    self.vehicle_data = {
                        "vehicle_id": self.vehicle_id,
                        "unit_id": clean_num,
                        "provider": "Unknown",
                        "make": "Unknown",
                        "status": "Active",
                    }

            if lookup_keys:
                cursor.execute(
                    f"""
                    SELECT date, service_type, mileage, vendor, cost
                    FROM service_logs
                    WHERE LOWER(vehicle_id) IN ({placeholders})
                    ORDER BY id DESC LIMIT 20
                    """,
                    lookup_keys,
                )
                self.service_history = [dict(r) for r in cursor.fetchall()]
            else:
                self.service_history = []

        self.unit_spend = get_unit_spend_totals(self.db, self.vehicle_id)

    def init_ui(self) -> None:
        """Constructs layout, specifications, compliance cards, spend pills, and tabbed history."""
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(24, 20, 24, 20)
        main_layout.setSpacing(14)

        # --- 1. HEADER BAR & CONTROLS ---
        header_layout = QHBoxLayout()

        btn_back = QPushButton("◀ Back to Fleet")
        btn_back.setFixedHeight(35)
        btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_back.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 6px; padding: 0 16px; font-weight: bold;")
        btn_back.clicked.connect(self.back_requested.emit)
        header_layout.addWidget(btn_back)

        header_layout.addSpacing(14)

        prov = str(self.vehicle_data.get("provider", "Fleet"))
        raw_id_src = str(
            self.vehicle_data.get("unit_number")
            or self.vehicle_data.get("unit_id")
            or self.vehicle_id
        )
        display_num = strip_provider_prefix(raw_id_src, known_provider=prov)["unit_id"] or self.vehicle_id
        lbl_title = QLabel(f"Unit Profile: {display_num}")
        lbl_title.setFont(QFont(get_default_font_family(), 18, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        header_layout.addWidget(lbl_title)

        lbl_tag = QLabel(f"[{prov} • {self.vehicle_data.get('unit_type', 'Fleet')}]")
        lbl_tag.setStyleSheet("color: #89B4FA; font-size: 13px; font-weight: bold; margin-left: 6px;")
        header_layout.addWidget(lbl_tag)

        header_layout.addStretch()

        btn_qr = QPushButton("🖨️ Unit QR")
        btn_qr.setFixedHeight(35)
        btn_qr.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_qr.setStyleSheet("background-color: #313244; color: #89B4FA; border: 1px solid #89B4FA; font-weight: bold; border-radius: 6px; padding: 0 14px;")
        btn_qr.clicked.connect(self.print_single_qr)
        header_layout.addWidget(btn_qr)

        cur_card = str(self.vehicle_data.get("fuel_card_number", "") or "").strip()
        btn_fuel_label = f"⛽ Card: {cur_card}" if cur_card else "⛽ Assign Fuel Card"
        self.btn_fuel = QPushButton(btn_fuel_label)
        self.btn_fuel.setFixedHeight(35)
        self.btn_fuel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_fuel.setStyleSheet(
            "background-color: #313244; color: #F9E2AF; border: 1px solid #F9E2AF; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_fuel.clicked.connect(self.open_fuel_card_dialog)
        header_layout.addWidget(self.btn_fuel)

        pave_url = str(self.vehicle_data.get("pave_insp", "")).strip()
        if pave_url.startswith("http"):
            btn_pave = QPushButton("📄 View PAVE")
            btn_pave.setFixedHeight(35)
            btn_pave.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_pave.setStyleSheet("background-color: #313244; color: #A6E3A1; border: 1px solid #A6E3A1; font-weight: bold; border-radius: 6px; padding: 0 14px;")
            btn_pave.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(pave_url)))
            header_layout.addWidget(btn_pave)

        btn_service = QPushButton("🛠️ Log Service")
        btn_service.setFixedHeight(35)
        btn_service.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_service.setStyleSheet("background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 16px;")
        btn_service.clicked.connect(lambda: self.log_service_requested.emit(self.vehicle_data))
        header_layout.addWidget(btn_service)

        self.btn_retire = QPushButton("🚫 Retire Unit")
        self.btn_retire.setFixedHeight(35)
        self.btn_retire.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_retire.setStyleSheet("""
            QPushButton {
                background-color: #313244;
                color: #F38BA8;
                border: 1px solid #F38BA8;
                font-weight: bold;
                border-radius: 6px;
                padding: 0 16px;
            }
            QPushButton:hover {
                background-color: #F38BA8;
                color: #11111B;
            }
        """)
        self.btn_retire.clicked.connect(self.handle_retire_unit)
        header_layout.addWidget(self.btn_retire)

        main_layout.addLayout(header_layout)

        # --- 2. SPECIFICATIONS & TELEMETRY CARDS ---
        cards_layout = QHBoxLayout()
        cards_layout.setSpacing(16)

        card_specs = build_specs_card(self.vehicle_data)
        card_status = build_telemetry_card(self.vehicle_data, self.db)

        cards_layout.addWidget(card_specs, stretch=1)
        cards_layout.addWidget(card_status, stretch=1)
        main_layout.addLayout(cards_layout)

        # --- 3. UNIT SPEND SUMMARY BAR ---
        spend_row = QHBoxLayout()
        lbl_history = QLabel("Unit History (Double-click any maintenance row to open Report/Slip)")
        lbl_history.setFont(QFont(get_default_font_family(), 12, QFont.Weight.Bold))
        lbl_history.setStyleSheet("color: #89B4FA;")
        spend_row.addWidget(lbl_history)
        spend_row.addStretch()

        self.lbl_shop_spend = QLabel()
        self.lbl_shop_spend.setFont(QFont(get_default_font_family(), 10, QFont.Weight.Bold))
        self.lbl_shop_spend.setStyleSheet("color: #89DCEB; background-color: #1E1E2E; padding: 6px 12px; border-radius: 6px;")

        self.lbl_parts_spend = QLabel()
        self.lbl_parts_spend.setFont(QFont(get_default_font_family(), 10, QFont.Weight.Bold))
        self.lbl_parts_spend.setStyleSheet("color: #FAB387; background-color: #1E1E2E; padding: 6px 12px; border-radius: 6px;")

        self.lbl_total_spend = QLabel()
        self.lbl_total_spend.setFont(QFont(get_default_font_family(), 11, QFont.Weight.Bold))
        self.lbl_total_spend.setStyleSheet("color: #A6E3A1; background-color: #1E1E2E; padding: 6px 14px; border-radius: 6px;")

        spend_row.addWidget(self.lbl_shop_spend)
        spend_row.addWidget(self.lbl_parts_spend)
        spend_row.addWidget(self.lbl_total_spend)
        main_layout.addLayout(spend_row)

        # --- 4. TABBED MAINTENANCE & IN-HOUSE PARTS HISTORY ---
        self.history_tabs = QTabWidget()
        self.history_tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #313244; border-radius: 6px; background-color: #1E1E2E; }
            QTabBar::tab {
                background-color: #181825; color: #A6ADC8; padding: 7px 16px;
                border-top-left-radius: 6px; border-top-right-radius: 6px;
            }
            QTabBar::tab:selected { background-color: #313244; color: #89B4FA; font-weight: bold; }
        """)

        self.history_widget = MaintenanceHistoryWidget(self.db, self.vehicle_id, parent=self)
        self.parts_widget = UnitPartsHistoryWidget(self.db, self.vehicle_id, parent=self)

        self.history_tabs.addTab(self.history_widget, "🔧 Maintenance History")
        self.history_tabs.addTab(self.parts_widget, "📦 In-House Parts Used")
        main_layout.addWidget(self.history_tabs, stretch=1)

        self._apply_spend_labels(self.unit_spend)

    def _apply_spend_labels(self, spend: Dict[str, Any]) -> None:
        self.lbl_shop_spend.setText(f"Shop: ${spend.get('shop_spend', 0.0):,.2f}")
        self.lbl_parts_spend.setText(f"Parts: ${spend.get('parts_spend', 0.0):,.2f}")
        self.lbl_total_spend.setText(f"Total Unit Spend: ${spend.get('total_spend', 0.0):,.2f}")
        self.history_tabs.setTabText(0, f"🔧 Maintenance History ({spend.get('service_count', 0)})")
        self.history_tabs.setTabText(1, f"📦 In-House Parts Used ({spend.get('parts_count', 0)})")

    def refresh_spend(self) -> None:
        """Refreshes maintenance history, parts table, and unit spend pills."""
        self.history_widget.refresh()
        summary = self.parts_widget.refresh()
        self.unit_spend = summary
        self._apply_spend_labels(summary)

    def open_fuel_card_dialog(self) -> None:
        """Opens the Fuel Card assignment/replacement modal and refreshes the button badge."""
        dialog = FuelCardDialog(self.db, self.vehicle_data, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.load_data()
            cur_card = str(self.vehicle_data.get("fuel_card_number", "") or "").strip()
            self.btn_fuel.setText(f"⛽ Card: {cur_card}" if cur_card else "⛽ Assign Fuel Card")

    def print_single_qr(self) -> None:
        """Generates and exports an isolated QR label for this specific vehicle."""
        vin = clean_vin(str(self.vehicle_data.get("vin", "")))
        prov = str(self.vehicle_data.get("provider", ""))
        raw_id_src = str(
            self.vehicle_data.get("unit_number")
            or self.vehicle_data.get("unit_id")
            or self.vehicle_id
        )
        uid = strip_provider_prefix(raw_id_src, known_provider=prov)["unit_id"] or self.vehicle_id
        if not vin:
            QMessageBox.warning(self, "QR Generation", "No valid VIN on record for this unit.")
            return

        filename = f"QR_Label_{uid}.pdf"
        export_grid_to_pdf(
            [{"vehicle_id": uid, "unit_id": uid, "provider": prov, "vin": vin}],
            filename,
            parent_widget=self,
        )

    def handle_retire_unit(self) -> None:
        """Executes the retirement flow and returns to the fleet grid."""
        dialog = RetireUnitDialog(self.vehicle_data, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            unit_id = str(self.vehicle_data.get("vehicle_id") or self.vehicle_id)

            cloud_ok, err = retire_unit_cloud(unit_id, dialog.retire_payload)
            if not cloud_ok:
                print(f"\n[RETIREMENT WARNING] Cloud archive issue for {unit_id}: {err}")
                QMessageBox.critical(
                    self,
                    "Cloud Sync Incomplete",
                    f"⚠️ Google Sheets Sync Warning for Unit {unit_id}:\n\n{err}\n\nLocal record will now be purged.",
                )

            self.db.retire_vehicle(unit_id)

            if cloud_ok:
                QMessageBox.information(
                    self,
                    "Unit Retired",
                    f"✅ Unit {unit_id} has been successfully retired.\nArchived to FPD_Retired_Sheet in Google Drive.",
                )

            self.back_requested.emit()