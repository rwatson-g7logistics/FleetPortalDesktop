"""
views/unit_parts_table.py
-------------------------
Reusable per-unit spend rollup helper and read-only In-House Parts Used table.
Shared by VehicleProfileView and UnitServiceView with zero circular imports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QLabel, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from utils.platform_helper import get_default_font_family
from utils.unit_id_helper import build_lookup_keys

if TYPE_CHECKING:
    from db_manager import DatabaseManager


def _safe_float(val: Any) -> float:
    try:
        return float(val) if val not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _vehicle_id_keys(vehicle_id: str, unit_id: str = "", provider: str = "") -> tuple:
    """
    Returns deduplicated lowercase lookup keys covering legacy, hyphenated,
    spaced, and provider-aliased IDs (e.g., 'amzn_101', 'amazon_101', 'amzn-101', '101').
    """
    if not str(vehicle_id or "").strip() and not str(unit_id or "").strip():
        return ()
    return build_lookup_keys(
        vehicle_id=str(vehicle_id or "").strip(),
        unit_id=str(unit_id or "").strip(),
        provider=str(provider or "").strip(),
        include_bare_unit=True,
    )


def get_unit_spend_totals(db_manager: DatabaseManager, vehicle_id: str) -> Dict[str, Any]:
    """Computes combined Shop (service_logs) + In-House Parts (inventory_usage_logs) spend for one unit."""
    keys = _vehicle_id_keys(vehicle_id)
    placeholders = ", ".join("?" for _ in keys)

    shop_spend = 0.0
    service_count = 0
    parts_spend = 0.0
    parts_rows: List[Dict[str, Any]] = []

    if not keys:
        return {
            "shop_spend": 0.0,
            "parts_spend": 0.0,
            "total_spend": 0.0,
            "service_count": 0,
            "parts_count": 0,
            "parts_rows": [],
        }

    with db_manager.get_connection() as conn:
        svc_rows = conn.execute(
            f"SELECT cost FROM service_logs WHERE LOWER(vehicle_id) IN ({placeholders})",
            keys,
        ).fetchall()
        service_count = len(svc_rows)
        shop_spend = sum(_safe_float(r["cost"]) for r in svc_rows)

        p_rows = conn.execute(
            f"""
            SELECT date, item_name, qty_used, unit_cost, total_cost,
                   source_type, invoice_num, notes
            FROM inventory_usage_logs
            WHERE LOWER(vehicle_id) IN ({placeholders})
            ORDER BY date DESC, id DESC
            """,
            keys,
        ).fetchall()
        parts_rows = [dict(r) for r in p_rows]
        parts_spend = sum(_safe_float(r.get("total_cost")) for r in parts_rows)

    return {
        "shop_spend": round(shop_spend, 2),
        "parts_spend": round(parts_spend, 2),
        "total_spend": round(shop_spend + parts_spend, 2),
        "service_count": service_count,
        "parts_count": len(parts_rows),
        "parts_rows": parts_rows,
    }


class UnitPartsHistoryWidget(QWidget):
    """Read-only table listing every in-house part/tire deducted or issued to a unit."""

    def __init__(self, db_manager: DatabaseManager, vehicle_id: str, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.vehicle_id = str(vehicle_id)
        self.init_ui()
        self.refresh()

    def init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(6)

        self.table = QTableWidget()
        self.table.setColumnCount(8)
        self.table.setHorizontalHeaderLabels([
            "Date", "Part / SKU", "Qty", "Unit Cost",
            "Total Cost", "Source", "Invoice #", "Notes",
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 95)
        self.table.setColumnWidth(1, 200)
        self.table.setColumnWidth(2, 55)
        self.table.setColumnWidth(3, 85)
        self.table.setColumnWidth(4, 90)
        self.table.setColumnWidth(5, 130)
        self.table.setColumnWidth(6, 95)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setStyleSheet("""
            QTableWidget {
                background-color: #1E1E2E;
                color: #CDD6F4;
                gridline-color: #313244;
                border: none;
                border-radius: 6px;
            }
            QHeaderView::section {
                background-color: #181825;
                color: #FAB387;
                padding: 7px;
                font-weight: bold;
                border: none;
            }
        """)
        layout.addWidget(self.table)

        self.lbl_summary = QLabel("No in-house parts recorded for this unit yet.")
        self.lbl_summary.setFont(QFont(get_default_font_family(), 10))
        self.lbl_summary.setStyleSheet("color: #A6ADC8; padding: 2px 4px;")
        layout.addWidget(self.lbl_summary)

    def refresh(self) -> Dict[str, Any]:
        """Reloads parts consumption rows from SQLite and returns the unit spend summary."""
        summary = get_unit_spend_totals(self.db, self.vehicle_id)
        rows = summary["parts_rows"]
        self.table.setRowCount(len(rows))

        for r_idx, row in enumerate(rows):
            qty = int(row.get("qty_used") or 0)
            u_cost = _safe_float(row.get("unit_cost"))
            t_cost = _safe_float(row.get("total_cost"))

            self.table.setItem(r_idx, 0, QTableWidgetItem(str(row.get("date") or "")))
            self.table.setItem(r_idx, 1, QTableWidgetItem(str(row.get("item_name") or "")))

            qty_item = QTableWidgetItem(str(qty))
            qty_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(r_idx, 2, qty_item)

            u_item = QTableWidgetItem(f"${u_cost:,.2f}")
            u_item.setForeground(QColor("#89B4FA"))
            self.table.setItem(r_idx, 3, u_item)

            t_item = QTableWidgetItem(f"${t_cost:,.2f}")
            t_item.setForeground(QColor("#FAB387"))
            self.table.setItem(r_idx, 4, t_item)

            self.table.setItem(r_idx, 5, QTableWidgetItem(str(row.get("source_type") or "")))
            self.table.setItem(r_idx, 6, QTableWidgetItem(str(row.get("invoice_num") or "—")))
            self.table.setItem(r_idx, 7, QTableWidgetItem(str(row.get("notes") or "")))

        if rows:
            self.lbl_summary.setText(
                f"{summary['parts_count']} part entry/entries — In-House Parts Total: "
                f"${summary['parts_spend']:,.2f}"
            )
            self.lbl_summary.setStyleSheet("color: #FAB387; font-weight: bold; padding: 2px 4px;")
        else:
            self.lbl_summary.setText("No in-house parts recorded for this unit yet.")
            self.lbl_summary.setStyleSheet("color: #A6ADC8; padding: 2px 4px;")

        return summary