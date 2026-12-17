"""
views/cost_center.py
--------------------
Unified Financial Ledger for G7 Fleet Portal Desktop.
Aggregates commercial/external service invoices (FPD_Service_Log) alongside
consumed in-house inventory parts (FPD_Parts_Usage_Log) with filtering by
source, vendor, payment route, and search query.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Dict, List

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from cloud_sync import (
    get_gcp_credentials,
    pull_fpd_parts_usage_log,
    pull_fpd_service_log,
    sync_parts_usage_to_cloud,
    sync_service_log_to_cloud,
)
from utils.platform_helper import get_default_font_family

if TYPE_CHECKING:
    from db_manager import DatabaseManager


class _CostCenterSyncWorker(QThread):
    """Flushes pending service & parts usage logs upstream and hydrates both sheets."""
    sync_finished = Signal(bool, str)

    def __init__(self, db_manager: DatabaseManager):
        super().__init__()
        self.db = db_manager

    def run(self) -> None:
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.sync_finished.emit(False, "Offline (Local Cache)")
            return

        try:
            # 1. Flush queued LOG_SERVICE and LOG_PARTS_USAGE mutations upstream
            for m in self.db.get_pending_mutations():
                a_type = m.get("action_type")
                if a_type == "LOG_SERVICE":
                    payload = json.loads(m["payload_json"])
                    ok, _ = sync_service_log_to_cloud(payload)
                    if ok:
                        self.db.mark_mutation_synced(m["id"])
                elif a_type == "LOG_PARTS_USAGE":
                    payload = json.loads(m["payload_json"])
                    ok, _ = sync_parts_usage_to_cloud(payload)
                    if ok:
                        self.db.mark_mutation_synced(m["id"])

            # 2. Pull authoritative FPD_Service_Log
            ok_svc, svc_records, svc_err = pull_fpd_service_log()
            if not ok_svc:
                self.sync_finished.emit(False, f"Cloud Pull Warning: {svc_err}")
                return

            if not svc_records:
                with self.db.get_connection() as conn:
                    local_svc = [dict(r) for r in conn.execute("SELECT * FROM service_logs ORDER BY id ASC").fetchall()]
                if local_svc:
                    for row in local_svc:
                        sync_service_log_to_cloud(row)
                    _, svc_records, _ = pull_fpd_service_log()

            added_svc = self.db.hydrate_service_logs_from_cloud(svc_records)

            # 3. Pull authoritative FPD_Parts_Usage_Log
            ok_parts, parts_records, _ = pull_fpd_parts_usage_log()
            added_parts = 0
            if ok_parts:
                if not parts_records:
                    local_parts = self.db.get_parts_usage_logs()
                    if local_parts:
                        for row in reversed(local_parts):
                            sync_parts_usage_to_cloud(row)
                        _, parts_records, _ = pull_fpd_parts_usage_log()
                added_parts = self.db.hydrate_parts_usage_logs_from_cloud(parts_records)

            added_total = added_svc + added_parts
            msg = (
                f"☁️ Synced ({len(svc_records)} svc, {len(parts_records)} parts"
                + (f", +{added_total} new)" if added_total else ")")
            )
            self.sync_finished.emit(True, msg)

        except Exception as exc:
            self.sync_finished.emit(False, f"Sync Error: {exc}")


class CostCenterView(QWidget):
    def __init__(self, db_manager: DatabaseManager, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.logs: List[Dict[str, Any]] = []
        self._sync_worker = None
        self.init_ui()
        self.refresh_data()

    def init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(15)

        # Header & KPI Pills
        header_layout = QHBoxLayout()
        lbl_title = QLabel("💰 Global Cost Center")
        lbl_title.setFont(QFont(get_default_font_family(), 18, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        header_layout.addWidget(lbl_title)
        header_layout.addStretch()

        self.lbl_sync_status = QLabel("⏳ Checking Cloud...")
        self.lbl_sync_status.setFont(QFont(get_default_font_family(), 10, QFont.Weight.Bold))
        self.lbl_sync_status.setStyleSheet(
            "color: #89B4FA; background-color: #1E1E2E; padding: 9px 12px; border-radius: 8px;"
        )
        header_layout.addWidget(self.lbl_sync_status)

        self.lbl_shop_cost = QLabel("Shop: $0.00")
        self.lbl_shop_cost.setFont(QFont(get_default_font_family(), 11, QFont.Weight.Bold))
        self.lbl_shop_cost.setStyleSheet(
            "color: #89DCEB; background-color: #1E1E2E; padding: 9px 12px; border-radius: 8px;"
        )
        header_layout.addWidget(self.lbl_shop_cost)

        self.lbl_parts_cost = QLabel("Parts: $0.00")
        self.lbl_parts_cost.setFont(QFont(get_default_font_family(), 11, QFont.Weight.Bold))
        self.lbl_parts_cost.setStyleSheet(
            "color: #FAB387; background-color: #1E1E2E; padding: 9px 12px; border-radius: 8px;"
        )
        header_layout.addWidget(self.lbl_parts_cost)

        self.lbl_total_cost = QLabel("Total: $0.00")
        self.lbl_total_cost.setFont(QFont(get_default_font_family(), 13, QFont.Weight.Bold))
        self.lbl_total_cost.setStyleSheet(
            "color: #A6E3A1; background-color: #1E1E2E; padding: 9px 14px; border-radius: 8px;"
        )
        header_layout.addWidget(self.lbl_total_cost)
        main_layout.addLayout(header_layout)

        # Filters
        filter_frame = QFrame()
        filter_frame.setStyleSheet("background-color: #1E1E2E; border-radius: 10px;")
        filter_layout = QHBoxLayout(filter_frame)
        filter_layout.setContentsMargins(15, 12, 15, 12)
        filter_layout.setSpacing(10)

        control_style = "background-color: #313244; color: #CDD6F4; border-radius: 6px; padding: 0 10px;"

        self.txt_search = QLineEdit()
        self.txt_search.setPlaceholderText("🔍 Search Unit ID, Vendor, Service, Part, or Invoice #...")
        self.txt_search.setFixedHeight(35)
        self.txt_search.setStyleSheet(control_style)
        self.txt_search.textChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.txt_search, stretch=2)

        self.cmb_source = QComboBox()
        self.cmb_source.addItems(["All Sources", "Shop / Service", "In-House Parts"])
        self.cmb_source.setFixedHeight(35)
        self.cmb_source.setStyleSheet(control_style)
        self.cmb_source.currentIndexChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.cmb_source, stretch=1)

        self.cmb_vendor = QComboBox()
        self.cmb_vendor.addItem("All Vendors")
        self.cmb_vendor.setFixedHeight(35)
        self.cmb_vendor.setStyleSheet(control_style)
        self.cmb_vendor.currentIndexChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.cmb_vendor, stretch=1)

        self.cmb_route = QComboBox()
        self.cmb_route.addItems([
            "All Payment Routes", "Provider", "Warranty", "Out of Pocket",
            "Insurance", "Fuel Card", "In-House Stock",
        ])
        self.cmb_route.setFixedHeight(35)
        self.cmb_route.setStyleSheet(control_style)
        self.cmb_route.currentIndexChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.cmb_route, stretch=1)

        self.btn_refresh = QPushButton("🔄 Sync Cloud")
        self.btn_refresh.setFixedHeight(35)
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.setStyleSheet(
            "background-color: #313244; color: #89B4FA; border: 1px solid #89B4FA; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_refresh.clicked.connect(self.refresh_data)
        filter_layout.addWidget(self.btn_refresh)

        main_layout.addWidget(filter_frame)

        # Unified Ledger Table (8 Columns)
        self.table = QTableWidget()
        self.table.setColumnCount(8)
        self.table.setHorizontalHeaderLabels([
            "Date", "Source", "Unit ID", "Vendor / Origin",
            "Service / Part", "Invoice #", "Payment Route", "Cost",
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 100)
        self.table.setColumnWidth(1, 118)
        self.table.setColumnWidth(2, 125)
        self.table.setColumnWidth(3, 155)
        self.table.setColumnWidth(4, 215)
        self.table.setColumnWidth(5, 110)
        self.table.setColumnWidth(6, 125)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #1E1E2E; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 8px; }
            QHeaderView::section { background-color: #181825; color: #89B4FA; padding: 8px; font-weight: bold; border: none; }
        """)
        main_layout.addWidget(self.table)

    def _load_local_cache(self) -> None:
        """Loads and merges service_logs and inventory_usage_logs into one sorted ledger."""
        combined: List[Dict[str, Any]] = []

        with self.db.get_connection() as conn:
            svc_rows = conn.execute("""
                SELECT id, date, vehicle_id, vendor, service_type, invoice_num, payment_route, cost
                FROM service_logs
                ORDER BY id DESC
            """).fetchall()
            for r in svc_rows:
                combined.append({
                    "date": str(r["date"] or ""),
                    "sort_id": int(r["id"] or 0),
                    "source": "Shop / Service",
                    "vehicle_id": str(r["vehicle_id"] or ""),
                    "vendor": str(r["vendor"] or ""),
                    "service_type": str(r["service_type"] or ""),
                    "invoice_num": str(r["invoice_num"] or "—").strip() or "—",
                    "payment_route": str(r["payment_route"] or "Provider").strip(),
                    "cost": r["cost"],
                })

        for p in self.db.get_parts_usage_logs():
            qty_u = int(p.get("qty_used") or 0)
            u_cost = float(p.get("unit_cost") or 0.0)
            combined.append({
                "date": str(p.get("date") or ""),
                "sort_id": int(p.get("id") or 0),
                "source": "In-House Parts",
                "vehicle_id": str(p.get("vehicle_id") or "Shop"),
                "vendor": "In-House Stock",
                "service_type": f"Part: {p.get('item_name', '')} (×{qty_u} @ ${u_cost:,.2f})",
                "invoice_num": str(p.get("invoice_num") or "STOCK").strip() or "STOCK",
                "payment_route": "In-House Stock",
                "cost": p.get("total_cost", 0.0),
            })

        combined.sort(key=lambda x: (str(x.get("date") or ""), int(x.get("sort_id") or 0)), reverse=True)
        self.logs = combined

        current_vendor = self.cmb_vendor.currentText()
        vendors = sorted({
            str(log.get("vendor") or "").strip()
            for log in self.logs
            if str(log.get("vendor") or "").strip()
        })

        self.cmb_vendor.blockSignals(True)
        self.cmb_vendor.clear()
        self.cmb_vendor.addItem("All Vendors")
        self.cmb_vendor.addItems(vendors)
        if current_vendor in vendors:
            self.cmb_vendor.setCurrentText(current_vendor)
        self.cmb_vendor.blockSignals(False)

        self.apply_filters()

    def refresh_data(self) -> None:
        self._load_local_cache()

        if self._sync_worker and self._sync_worker.isRunning():
            return

        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText("⏳ Syncing...")
        self.lbl_sync_status.setText("⏳ Syncing Cost Ledgers...")
        self.lbl_sync_status.setStyleSheet(
            "color: #89B4FA; background-color: #1E1E2E; padding: 9px 12px; border-radius: 8px;"
        )

        self._sync_worker = _CostCenterSyncWorker(self.db)
        self._sync_worker.sync_finished.connect(self._on_cloud_sync_finished)
        self._sync_worker.start()

    def _on_cloud_sync_finished(self, success: bool, status_msg: str) -> None:
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("🔄 Sync Cloud")

        color = "#A6E3A1" if success else "#F9E2AF"
        self.lbl_sync_status.setText(status_msg)
        self.lbl_sync_status.setStyleSheet(
            f"color: {color}; background-color: #1E1E2E; padding: 9px 12px; border-radius: 8px;"
        )
        self._load_local_cache()

    def apply_filters(self) -> None:
        source_filter = self.cmb_source.currentText()
        route_filter = self.cmb_route.currentText()
        vendor_filter = self.cmb_vendor.currentText()
        query = self.txt_search.text().strip().lower()

        filtered_logs = []
        for log in self.logs:
            src_val = str(log.get("source") or "Shop / Service")
            route_val = str(log.get("payment_route") or "Provider").strip()
            vendor_val = str(log.get("vendor") or "").strip()

            if source_filter != "All Sources" and src_val != source_filter:
                continue
            if route_filter != "All Payment Routes" and route_val != route_filter:
                continue
            if vendor_filter != "All Vendors" and vendor_val != vendor_filter:
                continue
            if query:
                haystack = " ".join([
                    src_val,
                    str(log.get("vehicle_id") or ""),
                    vendor_val,
                    str(log.get("service_type") or ""),
                    str(log.get("invoice_num") or ""),
                ]).lower()
                if query not in haystack:
                    continue
            filtered_logs.append(log)

        self.table.setRowCount(len(filtered_logs))
        shop_total = 0.0
        parts_total = 0.0

        route_colors = {
            "Warranty": "#89DCEB",
            "Out of Pocket": "#F9E2AF",
            "Insurance": "#CBA6F7",
            "Fuel Card": "#FAB387",
            "In-House Stock": "#FAB387",
            "Provider": "#CDD6F4",
        }

        for row_idx, log in enumerate(filtered_logs):
            src_val = str(log.get("source") or "Shop / Service")
            route_val = str(log.get("payment_route") or "Provider").strip()

            self.table.setItem(row_idx, 0, QTableWidgetItem(str(log.get("date") or "")))

            src_item = QTableWidgetItem(src_val)
            src_item.setForeground(QColor("#FAB387" if src_val == "In-House Parts" else "#89B4FA"))
            self.table.setItem(row_idx, 1, src_item)

            self.table.setItem(row_idx, 2, QTableWidgetItem(str(log.get("vehicle_id") or "")))
            self.table.setItem(row_idx, 3, QTableWidgetItem(str(log.get("vendor") or "")))
            self.table.setItem(row_idx, 4, QTableWidgetItem(str(log.get("service_type") or "")))
            self.table.setItem(row_idx, 5, QTableWidgetItem(str(log.get("invoice_num") or "—")))

            route_item = QTableWidgetItem(route_val)
            route_item.setForeground(QColor(route_colors.get(route_val, "#CDD6F4")))
            self.table.setItem(row_idx, 6, route_item)

            raw_cost = log.get("cost")
            try:
                cost = float(raw_cost) if raw_cost not in (None, "") else 0.0
            except (TypeError, ValueError):
                cost = 0.0

            if src_val == "In-House Parts":
                parts_total += cost
            else:
                shop_total += cost

            cost_item = QTableWidgetItem(f"${cost:,.2f}")
            cost_item.setForeground(
                QColor("#FAB387" if src_val == "In-House Parts" else ("#89DCEB" if route_val == "Warranty" else "#A6E3A1"))
            )
            self.table.setItem(row_idx, 7, cost_item)

        self.lbl_shop_cost.setText(f"Shop: ${shop_total:,.2f}")
        self.lbl_parts_cost.setText(f"Parts: ${parts_total:,.2f}")
        self.lbl_total_cost.setText(f"Total: ${shop_total + parts_total:,.2f}")