"""
utils/fuel_card_manager.py
--------------------------
Modular Fuel Card Assignment, Replacement, & Timestamped Audit Trail for G7 Fleet Portal.
"""

from typing import Optional
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QComboBox, QFormLayout, QMessageBox, QFrame,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QColor

from db_manager import DatabaseManager
from utils.platform_helper import get_default_font_family
from utils.spell_checker import SpellCheckTextEdit
from cloud_sync import update_cloud_fuel_card

class FuelCardDialog(QDialog):
    """Modal dialog to assign, replace (damaged/lost), or audit fuel cards on a unit."""

    ACTION_REASONS = [
        "Initial Assignment",
        "Replaced — Damaged Card",
        "Replaced — Lost Card",
        "Replaced — Stolen Card",
        "Replaced — Expired / Routine Swap",
        "Deactivate / Remove Card"
    ]

    CARD_PROVIDERS = [
        "WEX",
        "Comdata",
        "Voyager",
        "Shell Fleet",
        "AMZN Fuel",
        "Other"
    ]

    def __init__(self, db_manager: DatabaseManager, vehicle_data: dict, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.v_data = vehicle_data
        self.vehicle_id = str(vehicle_data.get('vehicle_id', ''))
        self.unit_id = str(vehicle_data.get('unit_id') or self.vehicle_id.split('_')[-1])

        self.current_card = str(vehicle_data.get('fuel_card_number', '') or '').strip()
        self.current_prov = str(vehicle_data.get('fuel_card_provider', '') or '').strip()

        self.setWindowTitle(f"⛽ Fuel Card Manager — Unit {self.unit_id}")
        self.setFixedSize(640, 620)
        self.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")
        self.init_ui()
        self.load_history()

    def init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        # 1. Active Card Status Banner
        status_frame = QFrame()
        status_frame.setStyleSheet("background-color: #181825; border: 1px solid #313244; border-radius: 8px;")
        status_lay = QHBoxLayout(status_frame)
        status_lay.setContentsMargins(14, 10, 14, 10)

        if self.current_card:
            badge_html = (
                f"⛽ <b>Unit {self.unit_id} Active Fuel Card:</b> "
                f"<span style='color: #A6E3A1; font-size: 14px; font-weight: bold;'>{self.current_card}</span> "
                f"<span style='color: #89B4FA;'>({self.current_prov or 'Fleet'})</span>"
            )
        else:
            badge_html = (
                f"⛽ <b>Unit {self.unit_id} Active Fuel Card:</b> "
                f"<span style='color: #F9E2AF; font-weight: bold;'>Unassigned</span>"
            )

        lbl_status = QLabel(badge_html)
        lbl_status.setFont(QFont(get_default_font_family(), 11))
        lbl_status.setStyleSheet("border: none;")
        status_lay.addWidget(lbl_status)
        layout.addWidget(status_frame)

        # 2. Assignment / Replacement Form
        form_frame = QFrame()
        form_frame.setStyleSheet("background-color: #181825; border: 1px solid #313244; border-radius: 8px;")
        form = QFormLayout(form_frame)
        form.setContentsMargins(14, 14, 14, 14)
        form.setVerticalSpacing(10)

        input_style = (
            "background-color: #313244; color: #CDD6F4; border: 1px solid #45475A; "
            "border-radius: 5px; padding: 4px 10px; min-height: 30px; font-size: 13px;"
        )

        self.cmb_action = QComboBox()
        self.cmb_action.addItems(self.ACTION_REASONS)
        if self.current_card:
            self.cmb_action.setCurrentText("Replaced — Damaged Card")
        self.cmb_action.setStyleSheet(input_style)
        self.cmb_action.currentTextChanged.connect(self.on_action_changed)

        self.cmb_provider = QComboBox()
        self.cmb_provider.addItems(self.CARD_PROVIDERS)
        if self.current_prov in self.CARD_PROVIDERS:
            self.cmb_provider.setCurrentText(self.current_prov)
        self.cmb_provider.setStyleSheet(input_style)

        self.txt_card_num = QLineEdit()
        self.txt_card_num.setPlaceholderText("Enter Card # or Last 4+ Digits (e.g. WEX-4829)")
        self.txt_card_num.setStyleSheet(input_style)
        self.txt_card_num.textChanged.connect(
            lambda t: self.txt_card_num.setText(t.upper()) if t != t.upper() else None
        )

        self.txt_notes = SpellCheckTextEdit()
        self.txt_notes.setFixedHeight(68)
        self.txt_notes.setPlaceholderText(
            "Reason details (e.g. 'Stripe worn/cracked on route', 'Driver reported card missing after shift')..."
        )
        self.txt_notes.setStyleSheet(
            "background-color: #313244; color: #CDD6F4; border: 1px solid #45475A; border-radius: 5px; padding: 4px;"
        )

        form.addRow("Action / Reason*:", self.cmb_action)
        form.addRow("Card Network:", self.cmb_provider)
        form.addRow("New Card #*:", self.txt_card_num)
        form.addRow("Timestamped Notes*:", self.txt_notes)
        layout.addWidget(form_frame)

        # 3. Action Buttons
        btn_row = QHBoxLayout()
        btn_cancel = QPushButton("Close")
        btn_cancel.setFixedHeight(35)
        btn_cancel.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 6px; padding: 0 16px;")
        btn_cancel.clicked.connect(self.reject)

        self.btn_save = QPushButton("💾 Commit Fuel Card Update")
        self.btn_save.setFixedHeight(35)
        self.btn_save.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 18px;"
        )
        self.btn_save.clicked.connect(self.save_card_change)

        btn_row.addWidget(btn_cancel)
        btn_row.addStretch()
        btn_row.addWidget(self.btn_save)
        layout.addLayout(btn_row)

        # 4. Timestamped Audit Ledger Header + Re-Add Button
        hist_hdr_row = QHBoxLayout()
        lbl_hist = QLabel("📜 Timestamped Card Assignment & Incident History")
        lbl_hist.setFont(QFont(get_default_font_family(), 11, QFont.Weight.Bold))
        lbl_hist.setStyleSheet("color: #89B4FA;")
        hist_hdr_row.addWidget(lbl_hist)
        hist_hdr_row.addStretch()

        self.btn_readd = QPushButton("♻️ Re-Add Selected Card")
        self.btn_readd.setFixedHeight(28)
        self.btn_readd.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_readd.setStyleSheet(
            "background-color: #313244; color: #89B4FA; border: 1px solid #89B4FA; "
            "font-weight: bold; border-radius: 5px; padding: 0 12px; font-size: 11px;"
        )
        self.btn_readd.clicked.connect(self.re_add_selected_card)
        hist_hdr_row.addWidget(self.btn_readd)
        layout.addLayout(hist_hdr_row)

        self.hist_table = QTableWidget()
        self.hist_table.setColumnCount(5)
        self.hist_table.setHorizontalHeaderLabels(["Timestamp", "Action / Reason", "Old Card", "New Card", "Notes"])
        self.hist_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.hist_table.horizontalHeader().setStretchLastSection(True)
        self.hist_table.setColumnWidth(0, 135)
        self.hist_table.setColumnWidth(1, 155)
        self.hist_table.setColumnWidth(2, 95)
        self.hist_table.setColumnWidth(3, 95)
        self.hist_table.verticalHeader().setVisible(False)
        self.hist_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.hist_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.hist_table.setStyleSheet("""
            QTableWidget { background-color: #181825; color: #CDD6F4; gridline-color: #313244; border: 1px solid #313244; border-radius: 6px; font-size: 11px; }
            QHeaderView::section { background-color: #11111B; color: #89B4FA; padding: 6px; font-weight: bold; border: none; border-right: 1px solid #313244; }
        """)
        layout.addWidget(self.hist_table, stretch=1)

    def on_action_changed(self, action_text: str) -> None:
        is_deactivating = action_text.startswith("Deactivate")
        self.txt_card_num.setEnabled(not is_deactivating)
        self.cmb_provider.setEnabled(not is_deactivating)
        if is_deactivating:
            self.txt_card_num.clear()

    def load_history(self) -> None:
        records = self.db.get_fuel_card_history(self.vehicle_id)
        self.hist_table.setRowCount(len(records))

        for r_idx, rec in enumerate(records):
            act = str(rec.get('action_type', ''))
            item_ts = QTableWidgetItem(str(rec.get('timestamp', '')))
            item_ts.setData(Qt.ItemDataRole.UserRole, str(rec.get('card_provider', '') or 'WEX'))
            item_act = QTableWidgetItem(act)

            if "Lost" in act or "Stolen" in act:
                item_act.setForeground(QColor("#F38BA8"))
            elif "Damaged" in act:
                item_act.setForeground(QColor("#F9E2AF"))
            else:
                item_act.setForeground(QColor("#A6E3A1"))

            old_c = str(rec.get('old_card_number', '') or '—')
            new_c = str(rec.get('new_card_number', '') or '—')

            self.hist_table.setItem(r_idx, 0, item_ts)
            self.hist_table.setItem(r_idx, 1, item_act)
            self.hist_table.setItem(r_idx, 2, QTableWidgetItem(old_c))
            self.hist_table.setItem(r_idx, 3, QTableWidgetItem(new_c))
            self.hist_table.setItem(r_idx, 4, QTableWidgetItem(str(rec.get('notes', ''))))

    def re_add_selected_card(self) -> None:
        """Re-assigns a previously logged fuel card from history after prompting for a recovery note."""
        selected_rows = self.hist_table.selectionModel().selectedRows()
        if not selected_rows:
            QMessageBox.information(
                self,
                "Select a Historical Card",
                "Click a row in the Timestamped Card History table below to select the card you want to re-add."
            )
            return

        row_idx = selected_rows[0].row()
        ts_item = self.hist_table.item(row_idx, 0)
        old_item = self.hist_table.item(row_idx, 2)
        new_item = self.hist_table.item(row_idx, 3)

        old_card = (old_item.text() if old_item else "").strip()
        new_card = (new_item.text() if new_item else "").strip()
        target_card = new_card if new_card and new_card != "—" else old_card
        target_prov = str(ts_item.data(Qt.ItemDataRole.UserRole) or "WEX") if ts_item else "WEX"

        if not target_card or target_card == "—":
            QMessageBox.warning(self, "No Card Found", "The selected history row does not contain a valid card number.")
            return

        if target_card == self.current_card:
            QMessageBox.information(self, "Already Active", f"Card {target_card} is already active on Unit {self.unit_id}.")
            return

        # Pop up note dialog for recovery details
        note_dlg = QDialog(self)
        note_dlg.setWindowTitle(f"♻️ Re-Add Card {target_card} — Unit {self.unit_id}")
        note_dlg.setFixedSize(420, 210)
        note_dlg.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")
        n_lay = QVBoxLayout(note_dlg)
        n_lay.setContentsMargins(16, 14, 16, 14)
        n_lay.setSpacing(10)

        lbl_prompt = QLabel(
            f"Re-assigning <b>{target_card}</b> ({target_prov}) to <b>Unit {self.unit_id}</b>.<br>"
            f"Enter recovery note (required):"
        )
        lbl_prompt.setStyleSheet("color: #CDD6F4; font-size: 12px;")
        n_lay.addWidget(lbl_prompt)

        txt_recovery = SpellCheckTextEdit()
        txt_recovery.setFixedHeight(75)
        txt_recovery.setPlaceholderText("e.g. Found card in center console / recovered from driver...")
        txt_recovery.setStyleSheet(
            "background-color: #313244; color: #CDD6F4; border: 1px solid #45475A; border-radius: 5px; padding: 4px;"
        )
        n_lay.addWidget(txt_recovery)

        btn_box = QHBoxLayout()
        btn_no = QPushButton("Cancel")
        btn_no.setFixedHeight(32)
        btn_no.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 5px; padding: 0 14px;")
        btn_no.clicked.connect(note_dlg.reject)

        btn_yes = QPushButton("♻️ Confirm Re-Add")
        btn_yes.setFixedHeight(32)
        btn_yes.setStyleSheet("background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 5px; padding: 0 14px;")
        btn_yes.clicked.connect(note_dlg.accept)

        btn_box.addWidget(btn_no)
        btn_box.addStretch()
        btn_box.addWidget(btn_yes)
        n_lay.addLayout(btn_box)

        if note_dlg.exec() != QDialog.DialogCode.Accepted:
            return

        recovery_note = txt_recovery.toPlainText().strip()
        if not recovery_note:
            QMessageBox.warning(self, "Note Required", "Please enter a note explaining why the card is being re-added.")
            return

        # Check if another unit grabbed this card in the meantime
        reassigned_from: Optional[str] = None
        all_df = self.db.get_all_vehicles()
        if not all_df.empty and 'fuel_card_number' in all_df.columns:
            conflict = all_df[
                (all_df['fuel_card_number'].astype(str).str.upper() == target_card) &
                (all_df['vehicle_id'].astype(str) != self.vehicle_id)
            ]
            if not conflict.empty:
                other_vid = str(conflict.iloc[0].get('vehicle_id', ''))
                other_uid = str(conflict.iloc[0].get('unit_id') or other_vid.split('_')[-1])
                reply = QMessageBox.question(
                    self,
                    "Card Assigned to Another Unit",
                    f"⚠️ Card <b>{target_card}</b> is currently assigned to <b>Unit {other_uid}</b>.\n"
                    f"Transfer it back to Unit {self.unit_id}?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
                reassigned_from = other_vid

        ts = self.db.assign_or_replace_fuel_card(
            vehicle_id=self.vehicle_id,
            new_card_number=target_card,
            card_provider=target_prov,
            action_type="Re-Added / Recovered Card",
            notes=recovery_note,
            reassigned_from_vid=reassigned_from
        )

        if reassigned_from:
            update_cloud_fuel_card(reassigned_from, "", "")

        cloud_ok, cloud_err = update_cloud_fuel_card(
            vehicle_id=self.vehicle_id,
            fuel_card_number=target_card,
            fuel_card_provider=target_prov,
        )

        sync_note = (
            "• Google Sheets: Synced"
            if cloud_ok
            else f"⚠️ Google Sheets Deferred (queued for next sync): {cloud_err}"
        )

        QMessageBox.information(
            self,
            "Fuel Card Re-Added",
            f"✅ Card {target_card} re-assigned to Unit {self.unit_id}\n"
            f"• Timestamp: {ts}\n"
            f"{sync_note}"
        )
        self.accept()

    def save_card_change(self) -> None:
        action = self.cmb_action.currentText()
        is_deactivating = action.startswith("Deactivate")
        new_card = self.txt_card_num.text().strip().upper()
        provider = self.cmb_provider.currentText()
        notes = self.txt_notes.toPlainText().strip()

        if not is_deactivating and not new_card:
            QMessageBox.warning(self, "Card Number Required", "Enter the new fuel card number or last 4+ digits.")
            self.txt_card_num.setFocus()
            return

        if not is_deactivating and new_card == self.current_card:
            QMessageBox.warning(self, "Duplicate Entry", f"Card {new_card} is already the active card on Unit {self.unit_id}.")
            return

        if ("Damaged" in action or "Lost" in action or "Stolen" in action or is_deactivating) and not notes:
            QMessageBox.warning(
                self,
                "Notes Required",
                "Please enter incident details in the notes box when logging a damaged, lost, stolen, or removed card."
            )
            self.txt_notes.setFocus()
            return

        # Check if this card is currently assigned to another active unit
        reassigned_from: Optional[str] = None
        if not is_deactivating:
            all_df = self.db.get_all_vehicles()
            if not all_df.empty and 'fuel_card_number' in all_df.columns:
                conflict = all_df[
                    (all_df['fuel_card_number'].astype(str).str.upper() == new_card) &
                    (all_df['vehicle_id'].astype(str) != self.vehicle_id)
                ]
                if not conflict.empty:
                    other_row = conflict.iloc[0]
                    other_vid = str(other_row.get('vehicle_id', ''))
                    other_uid = str(other_row.get('unit_id') or other_vid.split('_')[-1])
                    reply = QMessageBox.question(
                        self,
                        "Card Assigned to Another Unit",
                        f"⚠️ Fuel card <b>{new_card}</b> is currently assigned to <b>Unit {other_uid}</b> ({other_vid}).\n\n"
                        f"Do you want to transfer it off Unit {other_uid} and assign it to Unit {self.unit_id}?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                    )
                    if reply != QMessageBox.StandardButton.Yes:
                        return
                    reassigned_from = other_vid

        ts = self.db.assign_or_replace_fuel_card(
            vehicle_id=self.vehicle_id,
            new_card_number=new_card,
            card_provider=provider,
            action_type=action,
            notes=notes,
            reassigned_from_vid=reassigned_from
        )

        QMessageBox.information(
            self,
            "Fuel Card Updated",
            f"✅ Fuel card log recorded for Unit {self.unit_id}\n"
            f"• Action: {action}\n"
            f"• Card: {new_card if not is_deactivating else 'Removed'}\n"
            f"• Timestamp: {ts}"
        )
        self.accept()