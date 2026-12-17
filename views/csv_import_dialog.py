"""
views/csv_import_dialog.py
--------------------------
Interactive CSV Import & Keyword Learning modal for G7 Fleet Portal Desktop.
Tab 1: Auto-detect legacy CSVs, map headers, split compound Provider+Unit_IDs,
       dry-run preview with duplicate/conflict detection, and safe commit.
Tab 2: Review discovered recurring keywords from CSVs/DB logs, map them to
       service categories or inventory SKU aliases, and add provider prefix rules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout,
    QWidget,
)

from utils.backup_manager import create_atomic_local_snapshot
from utils.csv_import_engine import (
    CSV_FIELD_SPECS,
    KeywordLearner,
    auto_map_headers,
    detect_dataset_type,
    load_csv_file,
    preview_csv_import,
)
from utils.platform_helper import get_default_font_family

if TYPE_CHECKING:
    from db_manager import DatabaseManager


_STATUS_COLORS = {
    "READY": "#A6E3A1",
    "UPDATE": "#89B4FA",
    "SKIP": "#6C7086",
    "WARN": "#F9E2AF",
    "ERROR": "#F38BA8",
}

_MAX_PREVIEW_ROWS = 500


class CSVImportDialog(QDialog):
    """Two-tab dialog for clean legacy CSV ingestion and keyword rule training."""

    import_completed = Signal(str)

    def __init__(self, db_manager: DatabaseManager, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.learner = KeywordLearner()

        self.csv_path: str = ""
        self.headers: List[str] = []
        self.raw_rows: List[Dict[str, str]] = []
        self.col_map: Dict[str, str] = {}
        self.map_combos: Dict[str, QComboBox] = {}
        self.preview_rows: List[Dict[str, Any]] = []
        self.preview_counts: Dict[str, int] = {}

        self.setWindowTitle("CSV Importer & Keyword Learner")
        self.resize(1120, 740)
        self.setStyleSheet("background-color: #1E1E2E; color: #CDD6F4;")
        self.init_ui()

    def init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        lbl_hdr = QLabel("📥 Legacy CSV Importer & Keyword Learner")
        lbl_hdr.setFont(QFont(get_default_font_family(), 15, QFont.Weight.Bold))
        lbl_hdr.setStyleSheet("color: #89B4FA;")
        root.addWidget(lbl_hdr)

        self.tabs = QTabWidget()
        self.tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #313244; border-radius: 6px; background-color: #1E1E2E; }
            QTabBar::tab {
                background-color: #181825; color: #A6ADC8; padding: 8px 18px;
                border-top-left-radius: 6px; border-top-right-radius: 6px;
            }
            QTabBar::tab:selected { background-color: #313244; color: #89B4FA; font-weight: bold; }
        """)

        self.tab_import = QWidget()
        self._init_import_tab()
        self.tabs.addTab(self.tab_import, "📥 Import & Preview CSV")

        self.tab_learner = QWidget()
        self._init_learner_tab()
        self.tabs.addTab(self.tab_learner, "🧠 Keyword & Alias Learner")

        root.addWidget(self.tabs, stretch=1)

        footer = QHBoxLayout()
        lbl_rules = QLabel(f"Rules file: {self.learner.rules_path}")
        lbl_rules.setStyleSheet("color: #6C7086; font-size: 10px;")
        footer.addWidget(lbl_rules)
        footer.addStretch()

        btn_close = QPushButton("Close")
        btn_close.setFixedHeight(34)
        btn_close.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 6px; padding: 0 18px;")
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        root.addLayout(footer)

    # -----------------------------------------------------------------
    # TAB 1: IMPORT & DRY-RUN PREVIEW
    # -----------------------------------------------------------------

    def _init_import_tab(self) -> None:
        lay = QVBoxLayout(self.tab_import)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        ctrl_style = "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding: 4px 10px;"

        # Top controls bar
        top_bar = QHBoxLayout()
        btn_browse = QPushButton("📂 Select CSV File")
        btn_browse.setFixedHeight(34)
        btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_browse.setStyleSheet("background-color: #89B4FA; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 14px;")
        btn_browse.clicked.connect(self._choose_csv)
        top_bar.addWidget(btn_browse)

        self.lbl_file = QLabel("No CSV loaded.")
        self.lbl_file.setStyleSheet("color: #A6ADC8;")
        top_bar.addWidget(self.lbl_file, stretch=2)

        top_bar.addWidget(QLabel("Dataset:"))
        self.cmb_type = QComboBox()
        self.cmb_type.addItem("Fleet Vehicles", "vehicles")
        self.cmb_type.addItem("Service Logs", "service_logs")
        self.cmb_type.addItem("Inventory / Parts", "inventory")
        self.cmb_type.setFixedHeight(34)
        self.cmb_type.setStyleSheet(ctrl_style)
        self.cmb_type.currentIndexChanged.connect(self._on_dataset_type_changed)
        top_bar.addWidget(self.cmb_type)

        lay.addLayout(top_bar)

        # Options bar
        opt_frame = QFrame()
        opt_frame.setStyleSheet("background-color: #181825; border: 1px solid #313244; border-radius: 6px;")
        opt_lay = QHBoxLayout(opt_frame)
        opt_lay.setContentsMargins(12, 6, 12, 6)

        self.chk_update_existing = QCheckBox("Update existing matching records")
        self.chk_update_existing.setToolTip("When unchecked, existing SKUs/vehicles are skipped safely.")
        self.chk_update_existing.toggled.connect(self._refresh_preview)
        opt_lay.addWidget(self.chk_update_existing)

        self.chk_learn_text = QCheckBox("Learn keywords from imported text")
        self.chk_learn_text.setChecked(True)
        opt_lay.addWidget(self.chk_learn_text)

        self.chk_include_warns = QCheckBox("Import WARN rows (unmatched units / short VINs)")
        self.chk_include_warns.setChecked(False)
        self.chk_include_warns.toggled.connect(self._update_commit_button)
        opt_lay.addWidget(self.chk_include_warns)

        self.chk_auto_deduct = QCheckBox("Auto-deduct current stock (off for old logs)")
        self.chk_auto_deduct.setChecked(False)
        self.chk_auto_deduct.setStyleSheet("color: #F9E2AF;")
        self.chk_auto_deduct.setToolTip("Leave unchecked when importing historical logs so shelf counts aren't wiped.")
        opt_lay.addWidget(self.chk_auto_deduct)

        opt_lay.addStretch()
        lay.addWidget(opt_frame)

        # Column mapping table
        lbl_map = QLabel("Column Mapping (overrides save automatically for future CSVs):")
        lbl_map.setStyleSheet("color: #89B4FA; font-weight: bold; font-size: 11px;")
        lay.addWidget(lbl_map)

        self.tbl_map = QTableWidget()
        self.tbl_map.setColumnCount(3)
        self.tbl_map.setHorizontalHeaderLabels(["CSV Column", "Sample Value", "Maps To Portal Field"])
        self.tbl_map.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_map.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tbl_map.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_map.verticalHeader().setVisible(False)
        self.tbl_map.setFixedHeight(175)
        self.tbl_map.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_map.setStyleSheet("""
            QTableWidget { background-color: #181825; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 6px; }
            QHeaderView::section { background-color: #11111B; color: #89B4FA; padding: 6px; font-weight: bold; border: none; }
        """)
        lay.addWidget(self.tbl_map)

        # Dry-run preview table
        self.lbl_preview_hdr = QLabel("Dry-Run Preview:")
        self.lbl_preview_hdr.setStyleSheet("color: #A6E3A1; font-weight: bold; font-size: 11px;")
        lay.addWidget(self.lbl_preview_hdr)

        self.tbl_preview = QTableWidget()
        self.tbl_preview.setColumnCount(7)
        self.tbl_preview.verticalHeader().setVisible(False)
        self.tbl_preview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_preview.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tbl_preview.horizontalHeader().setStretchLastSection(True)
        self.tbl_preview.setStyleSheet("""
            QTableWidget { background-color: #181825; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 6px; }
            QHeaderView::section { background-color: #11111B; color: #89B4FA; padding: 6px; font-weight: bold; border: none; }
        """)
        lay.addWidget(self.tbl_preview, stretch=1)

        # Commit bar
        commit_bar = QHBoxLayout()
        self.lbl_summary = QLabel("Load a CSV to run dry-run validation.")
        self.lbl_summary.setStyleSheet("color: #CDD6F4; font-weight: bold;")
        commit_bar.addWidget(self.lbl_summary, stretch=1)

        self.btn_commit = QPushButton("💾 Commit Clean Rows")
        self.btn_commit.setFixedHeight(38)
        self.btn_commit.setEnabled(False)
        self.btn_commit.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_commit.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 18px;"
        )
        self.btn_commit.clicked.connect(self._commit_import)
        commit_bar.addWidget(self.btn_commit)
        lay.addLayout(commit_bar)

    def _choose_csv(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Legacy Portal CSV", "", "CSV / TSV Files (*.csv *.tsv *.txt);;All Files (*)"
        )
        if not path:
            return
        try:
            headers, rows, enc = load_csv_file(path)
        except Exception as exc:
            QMessageBox.critical(self, "CSV Read Error", f"Could not read file:\n{exc}")
            return

        if not headers or not rows:
            QMessageBox.warning(self, "Empty CSV", "The selected file contains no data rows.")
            return

        self.csv_path = path
        self.headers = headers
        self.raw_rows = rows
        self.lbl_file.setText(f"{path}  ({len(rows)} rows, {enc})")

        detected = detect_dataset_type(headers)
        idx = self.cmb_type.findData(detected)
        self.cmb_type.blockSignals(True)
        if idx >= 0:
            self.cmb_type.setCurrentIndex(idx)
        self.cmb_type.blockSignals(False)

        self.col_map = auto_map_headers(headers, detected, self.learner)
        self._render_mapping_table()
        self._refresh_preview()

    def _on_dataset_type_changed(self) -> None:
        if not self.headers:
            return
        ds_type = str(self.cmb_type.currentData())
        self.chk_auto_deduct.setEnabled(ds_type == "service_logs")
        if ds_type != "service_logs":
            self.chk_auto_deduct.setChecked(False)
        self.col_map = auto_map_headers(self.headers, ds_type, self.learner)
        self._render_mapping_table()
        self._refresh_preview()

    def _render_mapping_table(self) -> None:
        ds_type = str(self.cmb_type.currentData())
        specs = CSV_FIELD_SPECS.get(ds_type, [])
        self.map_combos.clear()
        self.tbl_map.setRowCount(len(self.headers))

        for r_idx, col_name in enumerate(self.headers):
            sample = next((r.get(col_name, "") for r in self.raw_rows[:10] if r.get(col_name, "")), "")
            self.tbl_map.setItem(r_idx, 0, QTableWidgetItem(col_name))
            self.tbl_map.setItem(r_idx, 1, QTableWidgetItem(sample[:60]))

            cmb = QComboBox()
            cmb.addItem("— Ignore —", "")
            for field_key, label, _ in specs:
                cmb.addItem(f"{label} ({field_key})", field_key)
            current_target = self.col_map.get(col_name, "")
            hit_idx = cmb.findData(current_target)
            if hit_idx >= 0:
                cmb.setCurrentIndex(hit_idx)
            cmb.setStyleSheet("background-color: #313244; color: #CDD6F4; padding: 2px 6px;")
            cmb.currentIndexChanged.connect(lambda _, c=col_name: self._on_mapping_changed(c))
            self.tbl_map.setCellWidget(r_idx, 2, cmb)
            self.map_combos[col_name] = cmb

    def _on_mapping_changed(self, csv_col: str) -> None:
        cmb = self.map_combos.get(csv_col)
        if not cmb:
            return
        target = str(cmb.currentData() or "")
        if target:
            self.col_map[csv_col] = target
            self.learner.learn_header_alias(target, csv_col)
        else:
            self.col_map.pop(csv_col, None)
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        if not self.raw_rows:
            return
        ds_type = str(self.cmb_type.currentData())
        self.chk_auto_deduct.setEnabled(ds_type == "service_logs")
        self.preview_rows, self.preview_counts = preview_csv_import(
            dataset_type=ds_type,
            rows=self.raw_rows,
            col_map=self.col_map,
            db=self.db,
            learner=self.learner,
            update_existing=self.chk_update_existing.isChecked(),
        )

        if ds_type == "inventory":
            self.tbl_preview.setHorizontalHeaderLabels([
                "Row", "Status", "Item Name", "Category", "Qty", "Unit Cost", "Diagnostics / Keywords"
            ])
        else:
            self.tbl_preview.setHorizontalHeaderLabels([
                "Row", "Status", "Raw Unit_ID", "Split Provider", "Split Unit #", "Canonical Key", "Diagnostics / Keywords"
            ])

        shown = self.preview_rows[:_MAX_PREVIEW_ROWS]
        self.tbl_preview.setRowCount(len(shown))

        for r_idx, item in enumerate(shown):
            status = item["status"]
            self.tbl_preview.setItem(r_idx, 0, QTableWidgetItem(str(item["row_num"])))

            st_item = QTableWidgetItem(status)
            st_item.setForeground(QColor(_STATUS_COLORS.get(status, "#CDD6F4")))
            st_item.setFont(QFont(get_default_font_family(), 9, QFont.Weight.Bold))
            self.tbl_preview.setItem(r_idx, 1, st_item)

            self.tbl_preview.setItem(r_idx, 2, QTableWidgetItem(str(item["raw_unit"])))
            self.tbl_preview.setItem(r_idx, 3, QTableWidgetItem(str(item["provider"])))
            self.tbl_preview.setItem(r_idx, 4, QTableWidgetItem(str(item["unit_id"])))
            self.tbl_preview.setItem(r_idx, 5, QTableWidgetItem(str(item["vehicle_id"])))

            detail_parts = list(item["messages"])
            if item["keywords"] and ds_type == "service_logs":
                detail_parts.append("kw: " + ", ".join(item["keywords"][:5]))
            self.tbl_preview.setItem(r_idx, 6, QTableWidgetItem(" | ".join(detail_parts)))

        self.tbl_preview.resizeColumnsToContents()
        self.tbl_preview.horizontalHeader().setStretchLastSection(True)

        total = len(self.preview_rows)
        cap_note = f" (showing first {_MAX_PREVIEW_ROWS} of {total})" if total > _MAX_PREVIEW_ROWS else f" ({total} rows)"
        self.lbl_preview_hdr.setText(f"Dry-Run Preview{cap_note}:")

        c = self.preview_counts
        self.lbl_summary.setText(
            f"READY: {c.get('READY', 0)}  |  UPDATE: {c.get('UPDATE', 0)}  |  "
            f"SKIP: {c.get('SKIP', 0)}  |  WARN: {c.get('WARN', 0)}  |  ERROR: {c.get('ERROR', 0)}"
        )
        self._update_commit_button()

    def _eligible_rows(self) -> List[Dict[str, Any]]:
        allowed = {"READY"}
        if self.chk_update_existing.isChecked():
            allowed.add("UPDATE")
        if self.chk_include_warns.isChecked():
            allowed.add("WARN")
        return [r for r in self.preview_rows if r["status"] in allowed]

    def _update_commit_button(self) -> None:
        eligible = len(self._eligible_rows())
        self.btn_commit.setEnabled(eligible > 0)
        self.btn_commit.setText(f"💾 Commit {eligible} Row(s)" if eligible else "💾 Commit Clean Rows")

    def _commit_import(self) -> None:
        eligible = self._eligible_rows()
        if not eligible:
            return
        ds_type = str(self.cmb_type.currentData())

        reply = QMessageBox.question(
            self,
            "Confirm CSV Import",
            f"Import {len(eligible)} row(s) into '{ds_type}'?\n\n"
            f"• An automatic local snapshot (pre_csv_import) will be created first.\n"
            f"• Keyword learning: {'ON' if self.chk_learn_text.isChecked() else 'OFF'}\n"
            f"• Stock auto-deduct: {'ON' if self.chk_auto_deduct.isChecked() else 'OFF'}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # Safety snapshot before batch write
        try:
            create_atomic_local_snapshot(self.db.db_path, reason="pre_csv_import")
        except Exception as exc:
            cont = QMessageBox.warning(
                self,
                "Backup Snapshot Warning",
                f"Could not create pre-import backup snapshot:\n{exc}\n\nProceed anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if cont != QMessageBox.StandardButton.Yes:
                return

        imported = 0
        failed: List[str] = []
        learn_pairs: List[tuple] = []

        for item in eligible:
            rec = item["parsed"]
            try:
                if ds_type == "vehicles":
                    self.db.save_single_vehicle(rec)
                elif ds_type == "service_logs":
                    self.db.save_service_record(rec)
                    if self.chk_auto_deduct.isChecked():
                        self.db.auto_deduct_inventory(
                            service_types=rec["service_type"],
                            repair_text=rec["notes"],
                            tire_count=rec["tire_count"],
                            vehicle_make="",
                            vehicle_id=rec["vehicle_id"],
                            service_date=rec["date"],
                            invoice_num=rec["invoice_num"],
                        )
                else:  # inventory
                    if item["status"] == "UPDATE" and rec.get("id"):
                        self.db.update_inventory_item(rec)
                    else:
                        self.db.add_inventory_item(rec)

                imported += 1
                if item.get("text_for_learning"):
                    learn_pairs.append((item["text_for_learning"], item.get("category_for_learning", "")))
            except Exception as exc:
                failed.append(f"Row {item['row_num']}: {exc}")

        learned_hits = 0
        if self.chk_learn_text.isChecked() and learn_pairs:
            learned_hits = self.learner.learn_from_texts(learn_pairs)
            self._refresh_discoveries()

        msg = (
            f"Committed {imported} row(s) into {ds_type}.\n"
            f"Learned/updated {learned_hits} keyword occurrence(s)."
        )
        if failed:
            msg += "\n\nFailed rows:\n" + "\n".join(failed[:10])
        QMessageBox.information(self, "CSV Import Complete", msg)

        self._refresh_preview()
        self.import_completed.emit(ds_type)

    # -----------------------------------------------------------------
    # TAB 2: KEYWORD & ALIAS LEARNER
    # -----------------------------------------------------------------

    def _init_learner_tab(self) -> None:
        lay = QVBoxLayout(self.tab_learner)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        ctrl_style = "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding: 4px 10px;"

        top_bar = QHBoxLayout()
        btn_scan_db = QPushButton("🔎 Scan Existing DB Logs")
        btn_scan_db.setFixedHeight(32)
        btn_scan_db.setStyleSheet("background-color: #89B4FA; color: #11111B; font-weight: bold; border-radius: 5px; padding: 0 12px;")
        btn_scan_db.clicked.connect(self._scan_existing_db)
        top_bar.addWidget(btn_scan_db)

        self.txt_kw_filter = QLineEdit()
        self.txt_kw_filter.setPlaceholderText("Filter discovered keywords...")
        self.txt_kw_filter.setFixedHeight(32)
        self.txt_kw_filter.setStyleSheet(ctrl_style)
        self.txt_kw_filter.textChanged.connect(self._refresh_discoveries)
        top_bar.addWidget(self.txt_kw_filter, stretch=1)
        lay.addLayout(top_bar)

        self.tbl_kw = QTableWidget()
        self.tbl_kw.setColumnCount(4)
        self.tbl_kw.setHorizontalHeaderLabels(["Keyword / Phrase", "Count", "Top Category Seen", "Last Seen"])
        self.tbl_kw.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tbl_kw.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_kw.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_kw.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_kw.verticalHeader().setVisible(False)
        self.tbl_kw.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_kw.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_kw.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_kw.setStyleSheet("""
            QTableWidget { background-color: #181825; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 6px; }
            QHeaderView::section { background-color: #11111B; color: #FAB387; padding: 6px; font-weight: bold; border: none; }
        """)
        lay.addWidget(self.tbl_kw, stretch=1)

        # Assign keyword actions
        assign_bar = QHBoxLayout()
        assign_bar.addWidget(QLabel("Assign selected phrase to:"))

        self.cmb_assign_cat = QComboBox()
        self.cmb_assign_cat.addItems(["A Service", "B Service", "Tires", "Brakes", "Diagnostics", "Repair / Other"])
        self.cmb_assign_cat.setStyleSheet(ctrl_style)
        assign_bar.addWidget(self.cmb_assign_cat)

        btn_assign_cat = QPushButton("Tag Category")
        btn_assign_cat.setStyleSheet("background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 5px; padding: 6px 10px;")
        btn_assign_cat.clicked.connect(self._tag_selected_category)
        assign_bar.addWidget(btn_assign_cat)

        self.cmb_assign_sku = QComboBox()
        self.cmb_assign_sku.setStyleSheet(ctrl_style)
        assign_bar.addWidget(self.cmb_assign_sku)

        btn_assign_sku = QPushButton("Link SKU Alias")
        btn_assign_sku.setStyleSheet("background-color: #FAB387; color: #11111B; font-weight: bold; border-radius: 5px; padding: 6px 10px;")
        btn_assign_sku.clicked.connect(self._tag_selected_sku)
        assign_bar.addWidget(btn_assign_sku)

        btn_ignore_kw = QPushButton("Ignore")
        btn_ignore_kw.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 5px; padding: 6px 10px;")
        btn_ignore_kw.clicked.connect(self._ignore_selected_kw)
        assign_bar.addWidget(btn_ignore_kw)
        lay.addLayout(assign_bar)

        # Custom Provider Prefix Alias bar
        prov_frame = QFrame()
        prov_frame.setStyleSheet("background-color: #181825; border: 1px solid #313244; border-radius: 6px;")
        prov_lay = QHBoxLayout(prov_frame)
        prov_lay.setContentsMargins(10, 8, 10, 8)
        prov_lay.addWidget(QLabel("Add Provider Prefix Alias:"))

        self.txt_prefix = QLineEdit()
        self.txt_prefix.setPlaceholderText("Prefix (e.g. MK)")
        self.txt_prefix.setStyleSheet(ctrl_style)
        prov_lay.addWidget(self.txt_prefix)

        self.txt_canon_prov = QLineEdit()
        self.txt_canon_prov.setPlaceholderText("Canonical Provider (e.g. Merchant)")
        self.txt_canon_prov.setStyleSheet(ctrl_style)
        prov_lay.addWidget(self.txt_canon_prov)

        btn_save_prov = QPushButton("Save Prefix Rule")
        btn_save_prov.setStyleSheet("background-color: #89B4FA; color: #11111B; font-weight: bold; border-radius: 5px; padding: 6px 12px;")
        btn_save_prov.clicked.connect(self._save_provider_alias)
        prov_lay.addWidget(btn_save_prov)
        lay.addWidget(prov_frame)

        self._refresh_sku_dropdown()
        self._refresh_discoveries()

    def _refresh_sku_dropdown(self) -> None:
        self.cmb_assign_sku.clear()
        df = self.db.get_inventory()
        if df.empty:
            self.cmb_assign_sku.addItem("(No SKUs yet)")
            return
        for _, row in df.iterrows():
            name = str(row.get("item_name", "")).strip()
            if name:
                self.cmb_assign_sku.addItem(name)

    def _refresh_discoveries(self) -> None:
        flt = self.txt_kw_filter.text().strip().lower()
        items = self.learner.get_discoveries(min_count=1, limit=250)
        if flt:
            items = [i for i in items if flt in i["phrase"].lower()]

        self.tbl_kw.setRowCount(len(items))
        for r_idx, item in enumerate(items):
            self.tbl_kw.setItem(r_idx, 0, QTableWidgetItem(item["phrase"]))
            self.tbl_kw.setItem(r_idx, 1, QTableWidgetItem(str(item["count"])))
            self.tbl_kw.setItem(r_idx, 2, QTableWidgetItem(item["top_category"]))
            self.tbl_kw.setItem(r_idx, 3, QTableWidgetItem(item["last_seen"]))

    def _selected_phrase(self) -> str:
        row = self.tbl_kw.currentRow()
        if row < 0:
            return ""
        item = self.tbl_kw.item(row, 0)
        return item.text().strip() if item else ""

    def _scan_existing_db(self) -> None:
        pairs: List[tuple] = []
        with self.db.get_connection() as conn:
            for r in conn.execute("SELECT service_type, notes FROM service_logs").fetchall():
                txt = f"{r['service_type'] or ''} {r['notes'] or ''}".strip()
                if txt:
                    pairs.append((txt, str(r["service_type"] or "")))
            for r in conn.execute("SELECT item_name, category, notes FROM inventory").fetchall():
                txt = f"{r['item_name'] or ''} {r['notes'] or ''}".strip()
                if txt:
                    pairs.append((txt, str(r["category"] or "")))

        if not pairs:
            QMessageBox.information(self, "Scan Complete", "No existing service logs or inventory notes to scan yet.")
            return
        hits = self.learner.learn_from_texts(pairs)
        self._refresh_discoveries()
        QMessageBox.information(self, "Scan Complete", f"Scanned {len(pairs)} DB record(s); learned/updated {hits} keyword hit(s).")

    def _tag_selected_category(self) -> None:
        phrase = self._selected_phrase()
        if not phrase:
            return
        self.learner.assign_category_keyword(phrase, self.cmb_assign_cat.currentText())
        self._refresh_discoveries()
        if self.raw_rows:
            self._refresh_preview()

    def _tag_selected_sku(self) -> None:
        phrase = self._selected_phrase()
        sku = self.cmb_assign_sku.currentText().strip()
        if not phrase or not sku or sku == "(No SKUs yet)":
            return
        self.learner.assign_part_alias(phrase, sku)
        self._refresh_discoveries()
        if self.raw_rows:
            self._refresh_preview()

    def _ignore_selected_kw(self) -> None:
        phrase = self._selected_phrase()
        if not phrase:
            return
        self.learner.ignore_keyword(phrase)
        self._refresh_discoveries()

    def _save_provider_alias(self) -> None:
        pref = self.txt_prefix.text().strip()
        canon = self.txt_canon_prov.text().strip()
        if not pref or not canon:
            QMessageBox.warning(self, "Validation Error", "Enter both a prefix and a canonical provider name.")
            return
        self.learner.learn_provider_alias(pref, canon)
        self.txt_prefix.clear()
        self.txt_canon_prov.clear()
        if self.raw_rows:
            self._refresh_preview()
        QMessageBox.information(self, "Rule Saved", f"Saved prefix rule: '{pref}' -> '{canon}'")