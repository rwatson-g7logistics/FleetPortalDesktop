"""
views/cost_center.py
--------------------
Financial ledger and expense tracking view for G7 Fleet Portal Desktop.
Aggregates service costs and provides filtering by vendor, payment route, and search query.
"""

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QLineEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QHeaderView, QFrame,
    QAbstractItemView
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QColor

from db_manager import DatabaseManager
from utils.platform_helper import get_default_font_family


class CostCenterView(QWidget):
    def __init__(self, db_manager: DatabaseManager, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.logs = []
        self.init_ui()
        self.refresh_data()

    def init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(15)

        # Header
        header_layout = QHBoxLayout()
        lbl_title = QLabel("💰 Global Cost Center")
        lbl_title.setFont(QFont(get_default_font_family(), 18, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        header_layout.addWidget(lbl_title)
        header_layout.addStretch()

        # Summary Card
        self.lbl_total_cost = QLabel("Total Spend: $0.00")
        self.lbl_total_cost.setFont(QFont(get_default_font_family(), 14, QFont.Weight.Bold))
        self.lbl_total_cost.setStyleSheet(
            "color: #A6E3A1; background-color: #1E1E2E; padding: 10px 14px; border-radius: 8px;"
        )
        header_layout.addWidget(self.lbl_total_cost)
        main_layout.addLayout(header_layout)

        # Filters
        filter_frame = QFrame()
        filter_frame.setStyleSheet("background-color: #1E1E2E; border-radius: 10px;")
        filter_layout = QHBoxLayout(filter_frame)
        filter_layout.setContentsMargins(15, 12, 15, 12)
        filter_layout.setSpacing(10)

        control_style = (
            "background-color: #313244; color: #CDD6F4; border-radius: 6px; padding: 0 10px;"
        )

        self.txt_search = QLineEdit()
        self.txt_search.setPlaceholderText("🔍 Search Unit ID, Vendor, Service, or Invoice #...")
        self.txt_search.setFixedHeight(35)
        self.txt_search.setStyleSheet(control_style)
        self.txt_search.textChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.txt_search, stretch=2)

        self.cmb_vendor = QComboBox()
        self.cmb_vendor.addItem("All Vendors")
        self.cmb_vendor.setFixedHeight(35)
        self.cmb_vendor.setStyleSheet(control_style)
        self.cmb_vendor.currentIndexChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.cmb_vendor, stretch=1)

        self.cmb_route = QComboBox()
        self.cmb_route.addItems([
            "All Payment Routes", "Provider", "Warranty", "Out of Pocket", "Insurance", "Fuel Card"
        ])
        self.cmb_route.setFixedHeight(35)
        self.cmb_route.setStyleSheet(control_style)
        self.cmb_route.currentIndexChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.cmb_route, stretch=1)

        btn_refresh = QPushButton("🔄 Refresh")
        btn_refresh.setFixedHeight(35)
        btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_refresh.setStyleSheet(
            "background-color: #313244; color: #89B4FA; border: 1px solid #89B4FA; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        btn_refresh.clicked.connect(self.refresh_data)
        filter_layout.addWidget(btn_refresh)

        main_layout.addWidget(filter_frame)

        # Ledger Table
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels([
            "Date", "Unit ID", "Vendor", "Service Type", "Invoice #", "Payment Route", "Cost"
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 105)
        self.table.setColumnWidth(1, 130)
        self.table.setColumnWidth(2, 165)
        self.table.setColumnWidth(3, 195)
        self.table.setColumnWidth(4, 120)
        self.table.setColumnWidth(5, 130)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #1E1E2E; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 8px; }
            QHeaderView::section { background-color: #181825; color: #89B4FA; padding: 8px; font-weight: bold; border: none; }
        """)
        main_layout.addWidget(self.table)

    def refresh_data(self) -> None:
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT date, vehicle_id, vendor, service_type, invoice_num, payment_route, cost
                FROM service_logs
                ORDER BY id DESC
            """)
            self.logs = [dict(r) for r in cursor.fetchall()]

        # Preserve current vendor selection while updating unique vendor list
        current_vendor = self.cmb_vendor.currentText()
        vendors = sorted({
            str(log.get('vendor') or '').strip()
            for log in self.logs
            if str(log.get('vendor') or '').strip()
        })

        self.cmb_vendor.blockSignals(True)
        self.cmb_vendor.clear()
        self.cmb_vendor.addItem("All Vendors")
        self.cmb_vendor.addItems(vendors)
        if current_vendor in vendors:
            self.cmb_vendor.setCurrentText(current_vendor)
        self.cmb_vendor.blockSignals(False)

        self.apply_filters()

    def apply_filters(self) -> None:
        route_filter = self.cmb_route.currentText()
        vendor_filter = self.cmb_vendor.currentText()
        query = self.txt_search.text().strip().lower()

        filtered_logs = []
        for log in self.logs:
            route_val = str(log.get('payment_route') or 'Provider').strip()
            vendor_val = str(log.get('vendor') or '').strip()

            if route_filter != "All Payment Routes" and route_val != route_filter:
                continue
            if vendor_filter != "All Vendors" and vendor_val != vendor_filter:
                continue
            if query:
                haystack = " ".join([
                    str(log.get('vehicle_id') or ''),
                    vendor_val,
                    str(log.get('service_type') or ''),
                    str(log.get('invoice_num') or '')
                ]).lower()
                if query not in haystack:
                    continue
            filtered_logs.append(log)

        self.table.setRowCount(len(filtered_logs))
        total_spent = 0.0

        route_colors = {
            "Warranty": "#89DCEB",
            "Out of Pocket": "#F9E2AF",
            "Insurance": "#CBA6F7",
            "Fuel Card": "#FAB387",
            "Provider": "#CDD6F4",
        }

        for row_idx, log in enumerate(filtered_logs):
            route_val = str(log.get('payment_route') or 'Provider').strip()
            inv_val = str(log.get('invoice_num') or '—').strip() or '—'

            self.table.setItem(row_idx, 0, QTableWidgetItem(str(log.get('date') or '')))
            self.table.setItem(row_idx, 1, QTableWidgetItem(str(log.get('vehicle_id') or '')))
            self.table.setItem(row_idx, 2, QTableWidgetItem(str(log.get('vendor') or '')))
            self.table.setItem(row_idx, 3, QTableWidgetItem(str(log.get('service_type') or '')))
            self.table.setItem(row_idx, 4, QTableWidgetItem(inv_val))

            route_item = QTableWidgetItem(route_val)
            route_item.setForeground(QColor(route_colors.get(route_val, "#CDD6F4")))
            self.table.setItem(row_idx, 5, route_item)

            raw_cost = log.get('cost')
            try:
                cost = float(raw_cost) if raw_cost not in (None, "") else 0.0
            except (TypeError, ValueError):
                cost = 0.0

            total_spent += cost
            cost_item = QTableWidgetItem(f"${cost:,.2f}")
            cost_item.setForeground(QColor("#89DCEB" if route_val == "Warranty" else "#A6E3A1"))
            self.table.setItem(row_idx, 6, cost_item)

        self.lbl_total_cost.setText(f"Total Spend: ${total_spent:,.2f}")