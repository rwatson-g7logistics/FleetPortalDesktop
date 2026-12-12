"""
utils/audit_viewer.py
---------------------
Login Change Digest modal and full Audit Ledger with Admin-PIN-gated Revert controls.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QLineEdit,
    QComboBox, QCheckBox, QMessageBox, QInputDialog,
    QAbstractItemView, QFrame
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QColor

import config
from cloud_sync import (
    update_cloud_vehicle_field,
    update_cloud_fuel_card,
    sync_fuel_card_log_to_cloud,
)
from utils.admin_auth import hash_pin, is_admin_unlocked, set_admin_unlocked
from utils.audit_logger import get_machine_identity, record_audit_event
from utils.backup_manager import trigger_async_backup
from utils.platform_helper import get_default_font_family

if TYPE_CHECKING:
    from db_manager import DatabaseManager

REVERTABLE_VEHICLE_FIELDS = {
    "status", "restrictions", "location", "camera_status",
    "registration", "insurance", "return_date", "pave_insp",
    "plate", "state", "vin", "size", "unit_type", "mileage"
}


class AuditViewerDialog(QDialog):
    """
    Displays either:
      - mode='login_digest': 100% of audit entries recorded since last_seen_audit_ts
      - mode='full_ledger': Full searchable audit log with Admin-PIN-gated Revert
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        mode: str = "full_ledger",
        since_ts: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.db = db_manager
        self.mode = mode
        self.since_ts = since_ts
        self.current_machine = get_machine_identity()
        self.entries: List[Dict[str, Any]] = []

        if self.mode == "login_digest":
            self.setWindowTitle("🛡️ Fleet Activity Digest — Changes Since Last Session")
        else:
            self.setWindowTitle("🛡️ Fleet Audit Ledger & Admin Revert Console")

        self.resize(1120, 620)
        self.setStyleSheet("background-color: #181825; color: #CDD6F4;")
        self.init_ui()
        self.load_entries()

    def init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # Header Bar
        hdr = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)

        if self.mode == "login_digest":
            lbl_title = QLabel("📋 Changes Recorded Since Your Last Session")
            sub_txt = (
                f"Showing 100% of logged fleet mutations since {self.since_ts or 'initial sync'}. "
                f"Current machine: {self.current_machine}"
            )
        else:
            lbl_title = QLabel("🛡️ Master Fleet Attribution & Audit Ledger")
            sub_txt = f"Every mutation is stamped with Google Account + Machine ID ({self.current_machine})."

        lbl_title.setFont(QFont(get_default_font_family(), 15, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        title_box.addWidget(lbl_title)

        lbl_sub = QLabel(sub_txt)
        lbl_sub.setStyleSheet("color: #A6ADC8; font-size: 11px;")
        title_box.addWidget(lbl_sub)
        hdr.addLayout(title_box)
        hdr.addStretch()

        # Admin Lock / Unlock Button
        self.btn_admin = QPushButton()
        self.btn_admin.setFixedHeight(34)
        self.btn_admin.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_admin.clicked.connect(self.toggle_admin_mode)
        hdr.addWidget(self.btn_admin)
        layout.addLayout(hdr)

        # Filter Bar
        filter_frame = QFrame()
        filter_frame.setStyleSheet("background-color: #1E1E2E; border-radius: 8px;")
        f_lay = QHBoxLayout(filter_frame)
        f_lay.setContentsMargins(12, 10, 12, 10)
        f_lay.setSpacing(10)

        ctrl_style = "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding: 0 8px;"

        self.txt_search = QLineEdit()
        self.txt_search.setPlaceholderText("🔍 Search Actor, Unit, Field, Old or New Value...")
        self.txt_search.setFixedHeight(32)
        self.txt_search.setStyleSheet(ctrl_style)
        self.txt_search.textChanged.connect(self.render_table)
        f_lay.addWidget(self.txt_search, stretch=2)

        self.cmb_action = QComboBox()
        self.cmb_action.addItems([
            "All Actions", "MILEAGE", "UPDATE", "ADD_UNIT", "RETIRE_UNIT",
            "FUEL_CARD", "SERVICE_LOG", "INVENTORY", "SOP_UPDATE", "REVERT"
        ])
        self.cmb_action.setFixedHeight(32)
        self.cmb_action.setStyleSheet(ctrl_style)
        self.cmb_action.currentIndexChanged.connect(self.render_table)
        f_lay.addWidget(self.cmb_action, stretch=1)

        self.chk_other_only = QCheckBox("Other Machines Only")
        self.chk_other_only.setChecked(False)
        self.chk_other_only.setStyleSheet("color: #CDD6F4; font-weight: bold;")
        self.chk_other_only.stateChanged.connect(self.render_table)
        f_lay.addWidget(self.chk_other_only)

        self.lbl_count = QLabel("0 entries")
        self.lbl_count.setStyleSheet("color: #89B4FA; font-weight: bold; padding-left: 6px;")
        f_lay.addWidget(self.lbl_count)

        layout.addWidget(filter_frame)

        # Audit Table
        self.table = QTableWidget()
        self.table.setColumnCount(8)
        self.table.setHorizontalHeaderLabels([
            "Timestamp", "Actor (User @ Machine)", "Target", "Action",
            "Field", "Old Value", "New Value", "Admin Revert"
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 140)
        self.table.setColumnWidth(1, 210)
        self.table.setColumnWidth(2, 130)
        self.table.setColumnWidth(3, 95)
        self.table.setColumnWidth(4, 115)
        self.table.setColumnWidth(5, 135)
        self.table.setColumnWidth(6, 155)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #1E1E2E; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 8px; }
            QHeaderView::section { background-color: #11111B; color: #89B4FA; padding: 8px; font-weight: bold; border: none; }
        """)
        layout.addWidget(self.table)

        # Bottom Action Bar
        bot = QHBoxLayout()
        lbl_hint = QLabel("💡 Unlock Admin Mode with your PIN to revert field, fuel card, or inventory changes.")
        lbl_hint.setStyleSheet("color: #A6ADC8; font-size: 11px;")
        bot.addWidget(lbl_hint)
        bot.addStretch()

        btn_close_txt = "✅ Acknowledge & Continue" if self.mode == "login_digest" else "Close"
        self.btn_close = QPushButton(btn_close_txt)
        self.btn_close.setFixedHeight(36)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 18px;"
        )
        self.btn_close.clicked.connect(self.accept)
        bot.addWidget(self.btn_close)
        layout.addLayout(bot)

        self._refresh_admin_button_style()

    def _refresh_admin_button_style(self) -> None:
        if is_admin_unlocked():
            self.btn_admin.setText("🔓 Admin Unlocked (Click to Lock)")
            self.btn_admin.setStyleSheet(
                "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 14px;"
            )
        else:
            self.btn_admin.setText("🔒 Admin Locked (Unlock to Revert)")
            self.btn_admin.setStyleSheet(
                "background-color: #313244; color: #F9E2AF; border: 1px solid #F9E2AF; "
                "font-weight: bold; border-radius: 6px; padding: 0 14px;"
            )

    def _get_stored_pin_hash(self) -> str:
        cfg_hash = str(getattr(config, "ADMIN_PIN_HASH", "") or "").strip()
        if cfg_hash:
            return cfg_hash
        return self.db.get_meta("admin_pin_hash", "").strip()

    def toggle_admin_mode(self) -> None:
        if is_admin_unlocked():
            set_admin_unlocked(False)
            self._refresh_admin_button_style()
            self.render_table()
            return

        stored_hash = self._get_stored_pin_hash()
        if not stored_hash:
            pin1, ok1 = QInputDialog.getText(
                self,
                "Set Admin PIN",
                "No Admin PIN is configured on this machine yet.\nCreate a new Admin PIN (4-8 digits):",
                QLineEdit.EchoMode.Password,
            )
            if not ok1 or len(pin1.strip()) < 4:
                if ok1:
                    QMessageBox.warning(self, "Invalid PIN", "Admin PIN must be at least 4 characters.")
                return
            pin2, ok2 = QInputDialog.getText(
                self,
                "Confirm Admin PIN",
                "Re-enter your new Admin PIN to confirm:",
                QLineEdit.EchoMode.Password,
            )
            if not ok2 or pin1.strip() != pin2.strip():
                QMessageBox.warning(self, "PIN Mismatch", "PIN entries did not match.")
                return

            new_hash = hash_pin(pin1)
            self.db.set_meta("admin_pin_hash", new_hash)
            set_admin_unlocked(True)
            self._refresh_admin_button_style()
            self.render_table()
            QMessageBox.information(
                self,
                "Admin PIN Created",
                f"✅ Admin PIN saved locally.\n\n"
                f"To lock this same PIN across all machines via Git, add this line to config.py:\n"
                f'ADMIN_PIN_HASH = "{new_hash}"',
            )
            return

        entered, ok = QInputDialog.getText(
            self,
            "Admin PIN Required",
            "Enter Admin PIN to unlock Revert controls:",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return

        if hash_pin(entered) == stored_hash:
            set_admin_unlocked(True)
            self._refresh_admin_button_style()
            self.render_table()
        else:
            QMessageBox.warning(self, "Access Denied", "❌ Incorrect Admin PIN.")

    def load_entries(self) -> None:
        if self.mode == "login_digest":
            self.entries = self.db.get_audit_logs_since(self.since_ts)
        else:
            self.entries = self.db.get_audit_logs_since("")
        self.render_table()

    def _can_revert_entry(self, entry: Dict[str, Any]) -> bool:
        if int(entry.get("reverted") or 0) == 1:
            return False
        act = str(entry.get("action_type") or "").strip()
        fld = str(entry.get("field_name") or "").strip()
        if act == "REVERT":
            return False
        if fld in REVERTABLE_VEHICLE_FIELDS and entry.get("vehicle_id"):
            return True
        if fld == "fuel_card_number" and entry.get("vehicle_id"):
            return True
        if act == "INVENTORY" and fld == "quantity":
            return True
        return False

    def render_table(self) -> None:
        query = self.txt_search.text().strip().lower()
        act_filter = self.cmb_action.currentText()
        other_only = self.chk_other_only.isChecked()

        filtered = []
        for e in self.entries:
            if other_only and str(e.get("machine_id") or "").strip() == self.current_machine:
                continue
            if act_filter != "All Actions" and str(e.get("action_type") or "").strip() != act_filter:
                continue
            if query:
                blob = " ".join([
                    str(e.get("actor") or ""),
                    str(e.get("target_label") or ""),
                    str(e.get("field_name") or ""),
                    str(e.get("old_value") or ""),
                    str(e.get("new_value") or ""),
                ]).lower()
                if query not in blob:
                    continue
            filtered.append(e)

        self.lbl_count.setText(f"{len(filtered)} change(s)")
        self.table.setRowCount(len(filtered))

        admin_active = is_admin_unlocked()

        for row_idx, entry in enumerate(filtered):
            is_other_machine = str(entry.get("machine_id") or "").strip() != self.current_machine
            is_reverted = int(entry.get("reverted") or 0) == 1

            self.table.setItem(row_idx, 0, QTableWidgetItem(str(entry.get("timestamp") or "")))

            actor_item = QTableWidgetItem(str(entry.get("actor") or ""))
            if is_other_machine:
                actor_item.setForeground(QColor("#89B4FA"))
            self.table.setItem(row_idx, 1, actor_item)

            self.table.setItem(row_idx, 2, QTableWidgetItem(str(entry.get("target_label") or "")))
            self.table.setItem(row_idx, 3, QTableWidgetItem(str(entry.get("action_type") or "")))
            self.table.setItem(row_idx, 4, QTableWidgetItem(str(entry.get("field_name") or "")))

            old_item = QTableWidgetItem(str(entry.get("old_value") or "—"))
            old_item.setForeground(QColor("#F9E2AF"))
            self.table.setItem(row_idx, 5, old_item)

            new_item = QTableWidgetItem(str(entry.get("new_value") or "—"))
            new_item.setForeground(QColor("#A6E3A1") if not is_reverted else QColor("#6C7086"))
            self.table.setItem(row_idx, 6, new_item)

            if is_reverted:
                lbl_rev = QTableWidgetItem("✔ Reverted")
                lbl_rev.setForeground(QColor("#6C7086"))
                self.table.setItem(row_idx, 7, lbl_rev)
            elif self._can_revert_entry(entry):
                btn_rev = QPushButton("↩️ Revert" if admin_active else "🔒 Revert")
                btn_rev.setFixedHeight(25)
                btn_rev.setEnabled(admin_active)
                btn_rev.setCursor(Qt.CursorShape.PointingHandCursor)
                if admin_active:
                    btn_rev.setStyleSheet(
                        "background-color: #F38BA8; color: #11111B; font-weight: bold; "
                        "border-radius: 4px; margin: 2px 6px;"
                    )
                else:
                    btn_rev.setStyleSheet(
                        "background-color: #313244; color: #6C7086; border-radius: 4px; margin: 2px 6px;"
                    )
                btn_rev.clicked.connect(lambda _chk=False, rec=entry: self.revert_entry(rec))
                self.table.setCellWidget(row_idx, 7, btn_rev)
            else:
                lbl_na = QTableWidgetItem("Log Only")
                lbl_na.setForeground(QColor("#6C7086"))
                self.table.setItem(row_idx, 7, lbl_na)

    def revert_entry(self, entry: Dict[str, Any]) -> None:
        if not is_admin_unlocked():
            QMessageBox.warning(self, "Admin Locked", "Unlock Admin Mode first to revert changes.")
            return

        vid = str(entry.get("vehicle_id") or "").strip()
        target = str(entry.get("target_label") or vid).strip()
        fld = str(entry.get("field_name") or "").strip()
        old_val = str(entry.get("old_value") or "").strip()
        new_val = str(entry.get("new_value") or "").strip()
        act = str(entry.get("action_type") or "").strip()

        confirm = QMessageBox.question(
            self,
            "Confirm Admin Revert",
            f"Revert <b>{target}</b> ({fld})?<br><br>"
            f"• Current / Logged Value: <b>{new_val or '—'}</b><br>"
            f"• Restore Back To: <b>{old_val or '(Blank)'}</b><br><br>"
            f"This will update local SQLite, push to Google Sheets, and log an Admin REVERT event.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        trigger_async_backup(self.db.db_path, reason="pre_revert")

        cloud_ok = False
        cloud_err = ""

        if fld in REVERTABLE_VEHICLE_FIELDS and vid:
            restored_val: Any = int(old_val) if (fld == "mileage" and old_val.isdigit()) else old_val
            self.db.update_vehicle_field(vid, fld, restored_val, action_type="REVERT")
            cloud_ok, cloud_err = update_cloud_vehicle_field(vid, fld, restored_val)

        elif fld == "fuel_card_number" and vid:
            restored_card = "" if old_val in ("", "—") else old_val.split("(")[0].strip()
            self.db.assign_or_replace_fuel_card(
                vehicle_id=vid,
                new_card_number=restored_card,
                card_provider="WEX" if restored_card else "",
                action_type="Admin Revert Card" if restored_card else "Deactivate (Admin Revert)",
                notes=f"Admin reverted fuel card from '{new_val}' back to '{restored_card or 'None'}'.",
            )
            cloud_ok, cloud_err = update_cloud_fuel_card(vid, restored_card, "WEX" if restored_card else "")
            sync_fuel_card_log_to_cloud({
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "vehicle_id": vid,
                "action_type": "Admin Revert Card",
                "old_card_number": new_val,
                "fuel_card_number": restored_card,
                "fuel_card_provider": "WEX" if restored_card else "",
                "notes": "Reverted via Admin Audit Console",
            })

        elif act == "INVENTORY" and fld == "quantity":
            item_name = target.replace("Inventory:", "").strip()
            restored_qty = int(old_val) if old_val.isdigit() else 0
            self.db.update_item_quantity(item_name, restored_qty)
            record_audit_event(
                self.db, "", target, "quantity", new_val, restored_qty, action_type="REVERT"
            )
            cloud_ok = True

        if entry.get("id"):
            self.db.mark_audit_reverted(int(entry["id"]))

        self.load_entries()
        status_note = "Synced to Google Sheets." if cloud_ok else f"Local updated; cloud note: {cloud_err}"
        QMessageBox.information(self, "Revert Complete", f"✅ Restored {target} ({fld}) to '{old_val}'.\n{status_note}")

    def accept(self) -> None:
        self._acknowledge_seen()
        super().accept()

    def reject(self) -> None:
        self._acknowledge_seen()
        super().reject()

    def _acknowledge_seen(self) -> None:
        """Advances last_seen_audit_ts on this machine so acknowledged entries don't re-popup."""
        if self.entries:
            newest_ts = max(str(e.get("timestamp") or "") for e in self.entries)
            if newest_ts:
                prev_seen = self.db.get_meta("last_seen_audit_ts", "")
                if newest_ts > prev_seen:
                    self.db.set_meta("last_seen_audit_ts", newest_ts)