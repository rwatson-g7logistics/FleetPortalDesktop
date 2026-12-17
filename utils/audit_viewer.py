"""
utils/audit_viewer.py
---------------------
30-day Audit Ledger & Login Change Digest with multi-select checkboxes,
Select All toggle, and Admin-PIN-gated full-scope batch/single Revert.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Set, Tuple

import pandas as pd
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
    delete_unit_from_fpd_sheet,
    delete_service_log_from_cloud,
    restore_unit_from_retirement,
    sync_unit_to_fpd_sheet,
)
from utils.admin_auth import hash_pin, is_admin_unlocked, set_admin_unlocked
from utils.audit_logger import get_machine_identity, record_audit_event
from utils.backup_manager import (
    trigger_async_backup,
    find_vehicle_in_local_snapshots,
    trigger_async_approval_promotion,
)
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
      - mode='full_ledger': Rolling 30-day audit log with Select All & Admin Revert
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
        self.visible_entries: List[Dict[str, Any]] = []
        self.selected_ids: Set[int] = set()
        self._rendering_table = False

        if self.mode == "login_digest":
            self.setWindowTitle("🛡️ Fleet Activity Digest — Changes Since Last Session")
        else:
            self.setWindowTitle("🛡️ 30-Day Fleet Audit Ledger & Admin Revert Console")

        self.resize(1180, 650)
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
            lbl_title = QLabel("🛡️ 30-Day Fleet Attribution & Full Revert Console")
            sub_txt = (
                f"Full 30-day history stamped with Google Account + Machine ID ({self.current_machine}). "
                f"Select individual rows or Select All to revert."
            )

        lbl_title.setFont(QFont(get_default_font_family(), 15, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        title_box.addWidget(lbl_title)

        lbl_sub = QLabel(sub_txt)
        lbl_sub.setStyleSheet("color: #A6ADC8; font-size: 11px;")
        title_box.addWidget(lbl_sub)
        hdr.addLayout(title_box)
        hdr.addStretch()

        self.btn_approve_day = QPushButton("✅ Approve Daily Archive")
        self.btn_approve_day.setFixedHeight(34)
        self.btn_approve_day.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_approve_day.setStyleSheet(
            "background-color: #313244; color: #A6E3A1; border: 1px solid #A6E3A1; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_approve_day.clicked.connect(self.approve_daily_archive)
        hdr.addWidget(self.btn_approve_day)

        self.btn_admin = QPushButton()
        self.btn_admin.setFixedHeight(34)
        self.btn_admin.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_admin.clicked.connect(self.toggle_admin_mode)
        hdr.addWidget(self.btn_admin)
        layout.addLayout(hdr)

        # Filter & Selection Bar
        filter_frame = QFrame()
        filter_frame.setStyleSheet("background-color: #1E1E2E; border-radius: 8px;")
        f_lay = QHBoxLayout(filter_frame)
        f_lay.setContentsMargins(12, 10, 12, 10)
        f_lay.setSpacing(10)

        ctrl_style = "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding: 0 8px;"

        self.chk_select_all = QCheckBox("Select All")
        self.chk_select_all.setStyleSheet("color: #A6E3A1; font-weight: bold;")
        self.chk_select_all.stateChanged.connect(self._on_select_all_toggled)
        f_lay.addWidget(self.chk_select_all)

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

        # Audit Table (9 Columns: Select + 8 Data/Action Columns)
        self.table = QTableWidget()
        self.table.setColumnCount(9)
        self.table.setHorizontalHeaderLabels([
            "Select", "Timestamp", "Actor (User @ Machine)", "Target", "Action",
            "Field", "Old Value", "New Value", "Quick Revert"
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 58)
        self.table.setColumnWidth(1, 138)
        self.table.setColumnWidth(2, 205)
        self.table.setColumnWidth(3, 125)
        self.table.setColumnWidth(4, 95)
        self.table.setColumnWidth(5, 110)
        self.table.setColumnWidth(6, 135)
        self.table.setColumnWidth(7, 155)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemChanged.connect(self._on_table_item_changed)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #1E1E2E; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 8px; }
            QHeaderView::section { background-color: #11111B; color: #89B4FA; padding: 8px; font-weight: bold; border: none; }
        """)
        layout.addWidget(self.table)

        # Bottom Action Bar
        bot = QHBoxLayout()
        lbl_hint = QLabel("💡 Unlock Admin Mode with your PIN, check rows (or Select All), and click Revert Selected.")
        lbl_hint.setStyleSheet("color: #A6ADC8; font-size: 11px;")
        bot.addWidget(lbl_hint)
        bot.addStretch()

        self.btn_revert_selected = QPushButton("↩️ Revert Selected (0)")
        self.btn_revert_selected.setFixedHeight(36)
        self.btn_revert_selected.setEnabled(False)
        self.btn_revert_selected.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_revert_selected.clicked.connect(self.revert_selected_entries)
        bot.addWidget(self.btn_revert_selected)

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
        self._update_batch_button_state()

    def _update_batch_button_state(self) -> None:
        admin_active = is_admin_unlocked()
        count = len(self.selected_ids)
        self.chk_select_all.setEnabled(admin_active)
        self.btn_revert_selected.setText(f"↩️ Revert Selected ({count})")
        self.btn_revert_selected.setEnabled(admin_active and count > 0)
        if admin_active and count > 0:
            self.btn_revert_selected.setStyleSheet(
                "background-color: #F38BA8; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 16px;"
            )
        else:
            self.btn_revert_selected.setStyleSheet(
                "background-color: #313244; color: #6C7086; font-weight: bold; border-radius: 6px; padding: 0 16px;"
            )

    def _get_stored_pin_hash(self) -> str:
        cfg_hash = str(getattr(config, "ADMIN_PIN_HASH", "") or "").strip()
        if cfg_hash:
            return cfg_hash
        return self.db.get_meta("admin_pin_hash", "").strip()

    def toggle_admin_mode(self) -> None:
        if is_admin_unlocked():
            set_admin_unlocked(False)
            self.selected_ids.clear()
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
            self.entries = self.db.get_audit_logs_since("", days=30)

        valid_ids = {int(e["id"]) for e in self.entries if int(e.get("reverted") or 0) == 0 and e.get("id")}
        self.selected_ids.intersection_update(valid_ids)
        self.render_table()

    def _can_revert_entry(self, entry: Dict[str, Any]) -> bool:
        if int(entry.get("reverted") or 0) == 1:
            return False
        act = str(entry.get("action_type") or "").strip()
        fld = str(entry.get("field_name") or "").strip()
        vid = str(entry.get("vehicle_id") or "").strip()

        if fld in REVERTABLE_VEHICLE_FIELDS and vid:
            return True
        if fld == "fuel_card_number" and vid:
            return True
        if act in ("ADD_UNIT", "RETIRE_UNIT", "RESTORE_UNIT") and vid:
            return True
        if act == "SERVICE_LOG" and vid:
            return True
        if act == "INVENTORY" and fld in ("quantity", "inventory_item"):
            return True
        if act == "SOP_UPDATE" and fld == "sop_thresholds":
            return True
        if act == "REVERT" and (fld in REVERTABLE_VEHICLE_FIELDS or fld in ("fuel_card_number", "quantity", "sop_thresholds")):
            return True
        return False

    def _on_select_all_toggled(self, state: int) -> None:
        if self._rendering_table or not is_admin_unlocked():
            return
        checked = state == Qt.CheckState.Checked.value
        for entry in self.visible_entries:
            eid = int(entry.get("id") or 0)
            if eid and self._can_revert_entry(entry):
                if checked:
                    self.selected_ids.add(eid)
                else:
                    self.selected_ids.discard(eid)
        self.render_table()

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._rendering_table or item.column() != 0:
            return
        eid = int(item.data(Qt.ItemDataRole.UserRole) or 0)
        if not eid:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self.selected_ids.add(eid)
        else:
            self.selected_ids.discard(eid)
        self._sync_select_all_checkbox()
        self._update_batch_button_state()

    def _sync_select_all_checkbox(self) -> None:
        revertible_visible = [
            int(e["id"]) for e in self.visible_entries if e.get("id") and self._can_revert_entry(e)
        ]
        self.chk_select_all.blockSignals(True)
        if revertible_visible and all(eid in self.selected_ids for eid in revertible_visible):
            self.chk_select_all.setChecked(True)
        else:
            self.chk_select_all.setChecked(False)
        self.chk_select_all.blockSignals(False)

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

        self.visible_entries = filtered
        self.lbl_count.setText(f"{len(filtered)} change(s)")

        self._rendering_table = True
        self.table.setRowCount(len(filtered))
        admin_active = is_admin_unlocked()

        for row_idx, entry in enumerate(filtered):
            eid = int(entry.get("id") or 0)
            is_other_machine = str(entry.get("machine_id") or "").strip() != self.current_machine
            is_reverted = int(entry.get("reverted") or 0) == 1
            can_revert = self._can_revert_entry(entry)

            # Col 0: Selection Checkbox
            chk_item = QTableWidgetItem()
            chk_item.setData(Qt.ItemDataRole.UserRole, eid)
            chk_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if can_revert and admin_active:
                chk_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
                chk_item.setCheckState(Qt.CheckState.Checked if eid in self.selected_ids else Qt.CheckState.Unchecked)
            else:
                chk_item.setFlags(Qt.ItemFlag.ItemIsSelectable)
                chk_item.setCheckState(Qt.CheckState.Unchecked)
            self.table.setItem(row_idx, 0, chk_item)

            # Col 1..7: Attribution & Diff Data
            self.table.setItem(row_idx, 1, QTableWidgetItem(str(entry.get("timestamp") or "")))

            actor_item = QTableWidgetItem(str(entry.get("actor") or ""))
            if is_other_machine:
                actor_item.setForeground(QColor("#89B4FA"))
            self.table.setItem(row_idx, 2, actor_item)

            self.table.setItem(row_idx, 3, QTableWidgetItem(str(entry.get("target_label") or "")))
            self.table.setItem(row_idx, 4, QTableWidgetItem(str(entry.get("action_type") or "")))
            self.table.setItem(row_idx, 5, QTableWidgetItem(str(entry.get("field_name") or "")))

            old_item = QTableWidgetItem(str(entry.get("old_value") or "—"))
            old_item.setForeground(QColor("#F9E2AF"))
            self.table.setItem(row_idx, 6, old_item)

            new_item = QTableWidgetItem(str(entry.get("new_value") or "—"))
            new_item.setForeground(QColor("#A6E3A1") if not is_reverted else QColor("#6C7086"))
            self.table.setItem(row_idx, 7, new_item)

            # Col 8: Quick Single-Row Revert Button
            if is_reverted:
                lbl_rev = QTableWidgetItem("✔ Reverted")
                lbl_rev.setForeground(QColor("#6C7086"))
                self.table.setItem(row_idx, 8, lbl_rev)
            elif can_revert:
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
                self.table.setCellWidget(row_idx, 8, btn_rev)
            else:
                lbl_na = QTableWidgetItem("System Note")
                lbl_na.setForeground(QColor("#6C7086"))
                self.table.setItem(row_idx, 8, lbl_na)

        self._rendering_table = False
        self._sync_select_all_checkbox()
        self._update_batch_button_state()

    def _execute_single_revert(self, entry: Dict[str, Any]) -> Tuple[bool, str]:
        """Performs local SQLite + Google Sheets rollback for a single audit entry."""
        vid = str(entry.get("vehicle_id") or "").strip()
        target = str(entry.get("target_label") or vid).strip()
        fld = str(entry.get("field_name") or "").strip()
        old_val = str(entry.get("old_value") or "").strip()
        new_val = str(entry.get("new_value") or "").strip()
        act = str(entry.get("action_type") or "").strip()

        cloud_ok = False
        cloud_err = ""

        # 1. Vehicle Scalar Fields (Mileage, Status, Compliance, Camera, etc.)
        if fld in REVERTABLE_VEHICLE_FIELDS and vid:
            restored_val: Any = int(old_val) if (fld == "mileage" and old_val.isdigit()) else old_val
            self.db.update_vehicle_field(vid, fld, restored_val, action_type="REVERT")
            cloud_ok, cloud_err = update_cloud_vehicle_field(vid, fld, restored_val)

        # 2. Fuel Card Assignments / Swaps / Deactivations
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

        # 3. Revert Unit Addition -> Purge Unit Locally & in MasterSheet
        elif act == "ADD_UNIT" and vid:
            with self.db.get_connection() as conn:
                conn.execute("DELETE FROM master_vehicles WHERE vehicle_id = ?", (vid,))
                conn.commit()
            record_audit_event(self.db, vid, target, "unit_lifecycle", new_val, "Removed (Reverted ADD_UNIT)", action_type="REVERT")
            cloud_ok, cloud_err = delete_unit_from_fpd_sheet(vid)

        # 4. Revert Unit Retirement -> Restore from FPD_Retired_Sheet or Local Backup Snapshot
        elif act == "RETIRE_UNIT" and vid:
            ok_ret, restored_dict, ret_err = restore_unit_from_retirement(vid, new_return_date="", doc_link="")
            if ok_ret and restored_dict:
                self.db.save_vehicles_bulk(pd.DataFrame([restored_dict]))
                cloud_ok = True
            else:
                snap_row = find_vehicle_in_local_snapshots(self.db.db_path, vid)
                if snap_row:
                    self.db.save_vehicles_bulk(pd.DataFrame([snap_row]))
                    cloud_ok, _, cloud_err = sync_unit_to_fpd_sheet(snap_row)
                else:
                    return False, f"Unit {vid} not found in FPD_Retired_Sheet or local snapshots ({ret_err})."
            record_audit_event(self.db, vid, target, "unit_lifecycle", "Retired", old_val or "Active", action_type="REVERT")

        # 5. Revert Service Log Entry -> Delete from SQLite & FPD_Service_Log
        elif act == "SERVICE_LOG" and vid:
            self.db.delete_service_record_by_summary(vid, new_val)
            record_audit_event(self.db, vid, target, "service_log", new_val, "Deleted (Reverted)", action_type="REVERT")
            cloud_ok, cloud_err = delete_service_log_from_cloud(vid, new_val)

        # 6. Revert Inventory Quantity, Item Edit, or Item Deletion
        elif act == "INVENTORY":
            item_name = target.replace("Inventory:", "").strip()
            if fld == "quantity":
                restored_qty = int(old_val) if old_val.isdigit() else 0
                self.db.update_item_quantity(item_name, restored_qty)
                record_audit_event(self.db, "", target, "quantity", new_val, restored_qty, action_type="REVERT")
                cloud_ok = True
            elif fld == "inventory_item" and old_val:
                m = re.match(r"^(.*?)\s*\(Qty:\s*(\d+)(?:,\s*Min:\s*(\d+))?(?:,\s*Cost:\s*\$?([\d.]+))?\)$", old_val)
                if m:
                    orig_name = m.group(1).strip()
                    orig_qty = int(m.group(2))
                    orig_min = int(m.group(3)) if m.group(3) else 2
                    orig_cost = float(m.group(4)) if m.group(4) else 0.0
                    self.db.restore_inventory_item(orig_name, orig_qty, min_threshold=orig_min, unit_cost=orig_cost)
                    record_audit_event(self.db, "", target, "inventory_item", new_val, old_val, action_type="REVERT")
                    cloud_ok = True
                else:
                    return False, f"Could not parse prior inventory format: '{old_val}'"

        # 7. Revert Vendor SOP Threshold Update
        elif act == "SOP_UPDATE" and fld == "sop_thresholds" and old_val:
            prov_name = target.replace("SOP:", "").strip()
            if self.db.restore_sop_from_summary(prov_name, old_val):
                record_audit_event(self.db, "", target, "sop_thresholds", new_val, old_val, action_type="REVERT")
                cloud_ok = True
            else:
                return False, f"Provider SOP '{prov_name}' not found."

        else:
            return False, f"Unsupported revert target ({act}:{fld})."

        if entry.get("id"):
            self.db.mark_audit_reverted(int(entry["id"]))
            self.selected_ids.discard(int(entry["id"]))

        note = "Synced to Google Sheets." if cloud_ok else f"Local updated; cloud note: {cloud_err}"
        return True, note

    def revert_entry(self, entry: Dict[str, Any]) -> None:
        if not is_admin_unlocked():
            QMessageBox.warning(self, "Admin Locked", "Unlock Admin Mode first to revert changes.")
            return

        target = str(entry.get("target_label") or entry.get("vehicle_id") or "").strip()
        fld = str(entry.get("field_name") or "").strip()
        old_val = str(entry.get("old_value") or "").strip()
        new_val = str(entry.get("new_value") or "").strip()

        confirm = QMessageBox.question(
            self,
            "Confirm Admin Revert",
            f"Revert <b>{target}</b> ({fld})?<br><br>"
            f"• Logged Value: <b>{new_val or '—'}</b><br>"
            f"• Restore Back To: <b>{old_val or '(Prior State)'}</b><br><br>"
            f"This creates a safety snapshot, updates SQLite & Google Sheets, and logs a REVERT event.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        trigger_async_backup(self.db.db_path, reason="pre_revert")
        ok, note = self._execute_single_revert(entry)
        self.load_entries()
        if ok:
            QMessageBox.information(self, "Revert Complete", f"✅ Restored {target} ({fld}).\n{note}")
        else:
            QMessageBox.warning(self, "Revert Warning", f"⚠️ {note}")

    def revert_selected_entries(self) -> None:
        if not is_admin_unlocked():
            QMessageBox.warning(self, "Admin Locked", "Unlock Admin Mode first to revert changes.")
            return

        chosen = [e for e in self.entries if int(e.get("id") or 0) in self.selected_ids and self._can_revert_entry(e)]
        if not chosen:
            return

        # Sort newest-first so chained edits on the same unit unwind in exact reverse order
        chosen.sort(key=lambda e: (str(e.get("timestamp") or ""), int(e.get("id") or 0)), reverse=True)

        confirm = QMessageBox.question(
            self,
            "Confirm Batch Admin Revert",
            f"Revert <b>{len(chosen)}</b> selected audit change(s) in reverse chronological order?<br><br>"
            f"A pre-revert snapshot will be saved automatically before applying rollbacks to SQLite and Google Sheets.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        trigger_async_backup(self.db.db_path, reason="pre_batch_revert")

        succeeded = 0
        warnings: List[str] = []
        for entry in chosen:
            ok, note = self._execute_single_revert(entry)
            if ok:
                succeeded += 1
            else:
                warnings.append(f"• {entry.get('target_label')} ({entry.get('field_name')}): {note}")

        self.load_entries()
        summary = f"✅ Successfully reverted {succeeded} of {len(chosen)} selected change(s)."
        if warnings:
            summary += "\n\nNotes:\n" + "\n".join(warnings[:8])
        QMessageBox.information(self, "Batch Revert Complete", summary)

    def accept(self) -> None:
        self._acknowledge_seen()
        super().accept()

    def reject(self) -> None:
        self._acknowledge_seen()
        super().reject()

    def approve_daily_archive(self) -> None:
        """Marks all entries seen and promotes today's staging snapshot to a 30-day approved archive."""
        self._acknowledge_seen(promote_snapshot=True)
        QMessageBox.information(
            self,
            "Daily Archive Approved",
            "✅ Changes acknowledged and today's snapshot has been queued for 30-day approved retention on Google Drive.",
        )

    def _acknowledge_seen(self, promote_snapshot: bool = False) -> None:
        """Advances last_seen_audit_ts and promotes today's staging snapshot when approved."""
        had_unseen = False
        if self.entries:
            newest_ts = max(str(e.get("timestamp") or "") for e in self.entries)
            if newest_ts:
                prev_seen = self.db.get_meta("last_seen_audit_ts", "")
                if newest_ts > prev_seen:
                    self.db.set_meta("last_seen_audit_ts", newest_ts)
                    had_unseen = True

        if promote_snapshot or (self.mode == "login_digest" and had_unseen):
            trigger_async_approval_promotion(self.db.db_path)