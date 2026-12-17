"""
views/inventory_view.py
------------------------
Parts & Tire Inventory Management View for G7 Fleet Portal Desktop.
Provides live stock monitoring, unit costing, total stock value KPI,
low-stock badges, manual Issue-to-Unit checkout (logged into Cost Center),
batch quantity controls, reorder links, and add/edit forms.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any, Dict

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from utils.date_picker import DatePickerEdit
from utils.platform_helper import get_default_font_family

if TYPE_CHECKING:
    from db_manager import DatabaseManager


class ItemEditDialog(QDialog):
    """Modal dialog to create, edit, or delete an inventory SKU."""

    def __init__(self, db_manager: DatabaseManager, item_data: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.item = item_data or {}
        self.is_new = not bool(self.item.get("id"))
        self.init_ui()

    def init_ui(self) -> None:
        title = "Add New Inventory Item" if self.is_new else f"Edit Inventory Item — {self.item.get('item_name', '')}"
        self.setWindowTitle(title)
        self.setFixedSize(420, 360)
        self.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")

        layout = QVBoxLayout(self)
        form_layout = QFormLayout()

        self.txt_name = QLineEdit(str(self.item.get("item_name", "")))
        self.cmb_cat = QComboBox()
        self.cmb_cat.addItems(["Tires", "Fluids", "Parts", "Tools", "General"])
        self.cmb_cat.setCurrentText(str(self.item.get("category", "General")))

        self.spin_qty = QSpinBox()
        self.spin_qty.setRange(0, 10000)
        self.spin_qty.setValue(int(self.item.get("quantity", 0) or 0))

        self.spin_cost = QDoubleSpinBox()
        self.spin_cost.setRange(0.0, 99999.99)
        self.spin_cost.setDecimals(2)
        self.spin_cost.setPrefix("$ ")
        self.spin_cost.setValue(float(self.item.get("unit_cost", 0.0) or 0.0))

        self.spin_threshold = QSpinBox()
        self.spin_threshold.setRange(1, 1000)
        self.spin_threshold.setValue(int(self.item.get("min_threshold", 2) or 2))

        self.txt_link = QLineEdit(str(self.item.get("reorder_link", "")))
        self.txt_notes = QLineEdit(str(self.item.get("notes", "")))

        for widget in (
            self.txt_name, self.cmb_cat, self.spin_qty, self.spin_cost,
            self.spin_threshold, self.txt_link, self.txt_notes,
        ):
            widget.setStyleSheet("background-color: #313244; color: #CDD6F4; border-radius: 4px; padding: 5px;")

        form_layout.addRow("Item Name:", self.txt_name)
        form_layout.addRow("Category:", self.cmb_cat)
        form_layout.addRow("Quantity:", self.spin_qty)
        form_layout.addRow("Unit Cost ($):", self.spin_cost)
        form_layout.addRow("Min Threshold:", self.spin_threshold)
        form_layout.addRow("Reorder URL:", self.txt_link)
        form_layout.addRow("Notes:", self.txt_notes)
        layout.addLayout(form_layout)

        btn_box = QHBoxLayout()
        if not self.is_new:
            btn_delete = QPushButton("🗑️ Delete")
            btn_delete.setStyleSheet("background-color: #F38BA8; color: #11111B; font-weight: bold; padding: 8px;")
            btn_delete.clicked.connect(self.delete_item)
            btn_box.addWidget(btn_delete)

        btn_save = QPushButton("➕ Add Item" if self.is_new else "💾 Update Item")
        btn_save.setStyleSheet("background-color: #89B4FA; color: #11111B; font-weight: bold; padding: 8px;")
        btn_save.clicked.connect(self.save_changes)
        btn_box.addWidget(btn_save)
        layout.addLayout(btn_box)

    def save_changes(self) -> None:
        name = self.txt_name.text().strip()
        if not name:
            QMessageBox.warning(self, "Validation Error", "Item Name is required.")
            return

        payload = {
            "item_name": name,
            "category": self.cmb_cat.currentText(),
            "quantity": self.spin_qty.value(),
            "unit_cost": self.spin_cost.value(),
            "min_threshold": self.spin_threshold.value(),
            "reorder_link": self.txt_link.text().strip(),
            "notes": self.txt_notes.text().strip(),
        }

        if self.is_new:
            try:
                self.db.add_inventory_item(payload)
            except sqlite3.IntegrityError:
                QMessageBox.warning(self, "Duplicate Item", f"An inventory item named '{name}' already exists.")
                return
        else:
            payload["id"] = self.item["id"]
            self.db.update_inventory_item(payload)

        self.accept()

    def delete_item(self) -> None:
        reply = QMessageBox.question(
            self,
            "Confirm Delete",
            f"Are you sure you want to permanently remove '{self.item.get('item_name')}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.db.delete_inventory_item(self.item["id"])
            self.accept()


class IssuePartDialog(QDialog):
    """Checks out an in-house part directly to a vehicle and logs its cost in Cost Center."""

    def __init__(self, db_manager: DatabaseManager, item_data: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.item = item_data
        self.unit_cost = float(item_data.get("unit_cost", 0.0) or 0.0)
        self.max_qty = max(0, int(item_data.get("quantity", 0) or 0))
        self.init_ui()

    def init_ui(self) -> None:
        name = str(self.item.get("item_name", "Part"))
        self.setWindowTitle(f"Issue Part to Unit — {name}")
        self.setFixedSize(410, 290)
        self.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")

        layout = QVBoxLayout(self)
        form = QFormLayout()

        ctrl_style = "background-color: #313244; color: #CDD6F4; border-radius: 4px; padding: 5px;"

        self.cmb_unit = QComboBox()
        self.cmb_unit.setStyleSheet(ctrl_style)
        df = self.db.get_all_vehicles()
        if not df.empty:
            for _, row in df.iterrows():
                vid = str(row.get("vehicle_id", "")).strip()
                prov = str(row.get("provider", "")).strip()
                uid = str(row.get("unit_id") or vid.split("_")[-1]).strip()
                label = f"{prov} #{uid} ({vid})" if prov else vid
                self.cmb_unit.addItem(label, vid)
        self.cmb_unit.addItem("General Shop / Unassigned", "")

        self.txt_date = DatePickerEdit(placeholder="YYYY-MM-DD", date_format="yyyy-MM-dd", default_today=True)
        self.txt_date.setStyleSheet(ctrl_style)

        self.spin_qty = QSpinBox()
        self.spin_qty.setRange(1, max(1, self.max_qty))
        self.spin_qty.setValue(1)
        self.spin_qty.setStyleSheet(ctrl_style)
        self.spin_qty.valueChanged.connect(self._update_total_preview)

        self.txt_notes = QLineEdit()
        self.txt_notes.setPlaceholderText("Reason / repair note (e.g., driver front wiper)")
        self.txt_notes.setStyleSheet(ctrl_style)

        self.lbl_total = QLabel()
        self.lbl_total.setStyleSheet("color: #A6E3A1; font-weight: bold;")
        self._update_total_preview()

        form.addRow("Vehicle / Target:", self.cmb_unit)
        form.addRow("Date Used:", self.txt_date)
        form.addRow(f"Qty (Avail: {self.max_qty}):", self.spin_qty)
        form.addRow("Charged Cost:", self.lbl_total)
        form.addRow("Notes:", self.txt_notes)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.setStyleSheet("background-color: #45475A; color: #CDD6F4; padding: 8px;")
        btn_cancel.clicked.connect(self.reject)

        btn_issue = QPushButton("📤 Issue & Log Cost")
        btn_issue.setStyleSheet("background-color: #FAB387; color: #11111B; font-weight: bold; padding: 8px;")
        btn_issue.clicked.connect(self._confirm_issue)

        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_issue)
        layout.addLayout(btn_row)

    def _update_total_preview(self) -> None:
        total = self.spin_qty.value() * self.unit_cost
        self.lbl_total.setText(f"${total:,.2f}  (${self.unit_cost:,.2f} ea)")

    def _confirm_issue(self) -> None:
        vid = str(self.cmb_unit.currentData() or "")
        qty = self.spin_qty.value()
        notes = self.txt_notes.text().strip()
        usage_date = self.txt_date.text().strip()

        payload = self.db.issue_inventory_to_unit(
            item_id=int(self.item["id"]),
            vehicle_id=vid,
            qty_used=qty,
            notes=notes,
            usage_date=usage_date,
        )
        if not payload:
            QMessageBox.warning(self, "Out of Stock", "Insufficient stock to issue this part.")
            return
        self.accept()


class InventoryView(QWidget):
    """Main inventory tracking view for managing tires, parts, costs, and unit checkouts."""

    inventory_updated = Signal()

    def __init__(self, db_manager: DatabaseManager, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.init_ui()
        self.refresh_data()

    def init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(15)

        # --- 1. HEADER ---
        header_layout = QHBoxLayout()
        lbl_title = QLabel("📦 Bulk Tires & Parts Inventory Tracker")
        lbl_title.setFont(QFont(get_default_font_family(), 18, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        header_layout.addWidget(lbl_title)
        header_layout.addStretch()

        self.lbl_stock_value = QLabel("Stock Value: $0.00")
        self.lbl_stock_value.setFont(QFont(get_default_font_family(), 12, QFont.Weight.Bold))
        self.lbl_stock_value.setStyleSheet(
            "color: #A6E3A1; background-color: #1E1E2E; padding: 8px 14px; border-radius: 6px;"
        )
        header_layout.addWidget(self.lbl_stock_value)

        btn_add = QPushButton("➕ Add New Item")
        btn_add.setFixedHeight(35)
        btn_add.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 15px;"
        )
        btn_add.clicked.connect(self.open_add_item_dialog)
        header_layout.addWidget(btn_add)

        main_layout.addLayout(header_layout)

        # --- 2. INVENTORY TABLE (9 Columns) ---
        self.table = QTableWidget()
        self.table.setColumnCount(9)
        self.table.setHorizontalHeaderLabels([
            "Item Name", "Category", "On Hand", "Unit Cost", "Stock Value",
            "Min Qty", "Status", "Batch Step", "Actions",
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 210)
        self.table.setColumnWidth(1, 90)
        self.table.setColumnWidth(2, 75)
        self.table.setColumnWidth(3, 95)
        self.table.setColumnWidth(4, 105)
        self.table.setColumnWidth(5, 70)
        self.table.setColumnWidth(6, 110)
        self.table.setColumnWidth(7, 85)
        self.table.verticalHeader().setVisible(False)
        self.table.setStyleSheet("""
            QTableWidget {
                background-color: #1E1E2E;
                color: #CDD6F4;
                gridline-color: #313244;
                border: none;
                border-radius: 8px;
            }
            QHeaderView::section {
                background-color: #181825;
                color: #89B4FA;
                padding: 8px;
                font-weight: bold;
                border: none;
            }
        """)
        main_layout.addWidget(self.table)

    def refresh_data(self) -> None:
        self.inventory_df = self.db.get_inventory()
        self.render_table()

    def render_table(self) -> None:
        if self.inventory_df.empty:
            self.table.setRowCount(0)
            self.lbl_stock_value.setText("Stock Value: $0.00")
            return

        self.table.setRowCount(len(self.inventory_df))
        grand_total_val = 0.0

        for row_idx, (_, item) in enumerate(self.inventory_df.iterrows()):
            item_name = str(item.get("item_name", ""))
            category = str(item.get("category", "General"))
            quantity = int(item.get("quantity", 0) or 0)
            raw_cost = item.get("unit_cost", 0.0)
            try:
                unit_cost = float(raw_cost) if raw_cost not in (None, "") else 0.0
            except (TypeError, ValueError):
                unit_cost = 0.0
            stock_val = quantity * unit_cost
            grand_total_val += stock_val

            min_threshold = int(item.get("min_threshold", 2) or 2)
            reorder_link = str(item.get("reorder_link", "") or "")

            is_low = quantity <= min_threshold
            status_text = "🔴 LOW STOCK" if is_low else "🟢 OK"

            self.table.setItem(row_idx, 0, QTableWidgetItem(item_name))
            self.table.setItem(row_idx, 1, QTableWidgetItem(category))

            qty_item = QTableWidgetItem(str(quantity))
            if is_low:
                qty_item.setForeground(QColor("#F38BA8"))
                qty_item.setFont(QFont(get_default_font_family(), 10, QFont.Weight.Bold))
            self.table.setItem(row_idx, 2, qty_item)

            cost_item = QTableWidgetItem(f"${unit_cost:,.2f}")
            cost_item.setForeground(QColor("#89B4FA"))
            self.table.setItem(row_idx, 3, cost_item)

            val_item = QTableWidgetItem(f"${stock_val:,.2f}")
            val_item.setForeground(QColor("#A6E3A1"))
            self.table.setItem(row_idx, 4, val_item)

            self.table.setItem(row_idx, 5, QTableWidgetItem(str(min_threshold)))
            self.table.setItem(row_idx, 6, QTableWidgetItem(status_text))

            spin_step = QSpinBox()
            spin_step.setRange(1, 100)
            spin_step.setValue(1)
            spin_step.setFixedWidth(60)
            spin_step.setStyleSheet("background-color: #313244; color: #CDD6F4; border-radius: 4px;")
            self.table.setCellWidget(row_idx, 7, spin_step)

            action_widget = QWidget()
            action_layout = QHBoxLayout(action_widget)
            action_layout.setContentsMargins(2, 2, 2, 2)
            action_layout.setSpacing(4)

            btn_inc = QPushButton("➕")
            btn_inc.setFixedWidth(28)
            btn_inc.setToolTip("Restock / Add Qty")
            btn_inc.setStyleSheet("background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 4px;")
            btn_inc.clicked.connect(lambda _, i=item_name, q=quantity, s=spin_step: self.adjust_quantity(i, q, s.value()))

            btn_dec = QPushButton("➖")
            btn_dec.setFixedWidth(28)
            btn_dec.setToolTip("Adjust / Subtract Qty")
            btn_dec.setStyleSheet("background-color: #F38BA8; color: #11111B; font-weight: bold; border-radius: 4px;")
            btn_dec.clicked.connect(lambda _, i=item_name, q=quantity, s=spin_step: self.adjust_quantity(i, q, -s.value()))

            btn_issue = QPushButton("📤")
            btn_issue.setFixedWidth(28)
            btn_issue.setToolTip("Issue Part to Vehicle (Logs to Cost Center)")
            btn_issue.setEnabled(quantity > 0)
            btn_issue.setStyleSheet(
                "background-color: #FAB387; color: #11111B; font-weight: bold; border-radius: 4px;"
            )
            btn_issue.clicked.connect(lambda _, d=item.to_dict(): self.open_issue_dialog(d))

            action_layout.addWidget(btn_inc)
            action_layout.addWidget(btn_dec)
            action_layout.addWidget(btn_issue)

            if reorder_link and reorder_link.startswith("http"):
                btn_buy = QPushButton("🛒")
                btn_buy.setFixedWidth(28)
                btn_buy.setToolTip("Open Reorder URL")
                btn_buy.setStyleSheet("background-color: #89B4FA; color: #11111B; border-radius: 4px;")
                btn_buy.clicked.connect(lambda _, url=reorder_link: QDesktopServices.openUrl(QUrl(url)))
                action_layout.addWidget(btn_buy)

            btn_edit = QPushButton("✏️")
            btn_edit.setFixedWidth(28)
            btn_edit.setToolTip("Edit Item & Unit Cost")
            btn_edit.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 4px;")
            btn_edit.clicked.connect(lambda _, d=item.to_dict(): self.open_edit_item_dialog(d))
            action_layout.addWidget(btn_edit)

            self.table.setCellWidget(row_idx, 8, action_widget)

        self.lbl_stock_value.setText(f"Stock Value: ${grand_total_val:,.2f}")

    def adjust_quantity(self, item_name: str, current_qty: int, delta: int) -> None:
        new_qty = max(0, current_qty + delta)
        self.db.update_item_quantity(item_name, new_qty)
        self.refresh_data()
        self.inventory_updated.emit()

    def open_issue_dialog(self, item_dict: Dict[str, Any]) -> None:
        dialog = IssuePartDialog(self.db, item_dict, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh_data()
            self.inventory_updated.emit()

    def open_add_item_dialog(self) -> None:
        dialog = ItemEditDialog(
            self.db,
            {"item_name": "", "category": "Tires", "quantity": 4, "min_threshold": 2, "unit_cost": 0.0},
            self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh_data()
            self.inventory_updated.emit()

    def open_edit_item_dialog(self, item_dict: Dict[str, Any]) -> None:
        dialog = ItemEditDialog(self.db, item_dict, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh_data()
            self.inventory_updated.emit()