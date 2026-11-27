"""
views/document_center.py
------------------------
Document management interface for G7 Fleet Portal Desktop.
Organizes SOPs, lot maps, checklists, and manuals in Google Drive with live upload/open actions.
"""

import os
from pathlib import Path
from typing import List, Dict, Any

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QLineEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QHeaderView, QFrame,
    QFileDialog, QInputDialog, QMessageBox, QAbstractItemView
)
from PySide6.QtCore import Qt, QUrl, QThread, Signal
from PySide6.QtGui import QFont, QDesktopServices

from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from config import FPD_ROOT_FOLDER_ID
from cloud_sync import get_gcp_credentials, ensure_subfolder
from utils.platform_helper import get_default_font_family

DOC_CATEGORIES = ["SOPs", "Lot Maps", "Checklists", "Manuals", "General"]


class _DocListWorker(QThread):
    """Fetches operational documents across category subfolders in FPD_ROOT_FOLDER_ID."""
    loaded = Signal(bool, list, str)

    def run(self) -> None:
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.loaded.emit(False, [], "Connect Google account in sidebar to view Drive documents.")
            return

        if not FPD_ROOT_FOLDER_ID:
            self.loaded.emit(False, [], "FPD_ROOT_FOLDER_ID is not configured in config.py.")
            return

        try:
            service = build('drive', 'v3', credentials=creds)
            ops_root_id = ensure_subfolder(service, "Operational Docs", FPD_ROOT_FOLDER_ID)

            docs: List[Dict[str, Any]] = []
            for cat in DOC_CATEGORIES:
                cat_folder_id = ensure_subfolder(service, cat, ops_root_id)
                q = (
                    f"'{cat_folder_id}' in parents and "
                    f"mimeType != 'application/vnd.google-apps.folder' and "
                    f"trashed = false"
                )
                res = service.files().list(
                    q=q,
                    spaces='drive',
                    fields='files(id, name, modifiedTime, webViewLink)',
                    orderBy='modifiedTime desc'
                ).execute()

                for f in res.get('files', []):
                    mod_raw = str(f.get('modifiedTime', ''))
                    mod_clean = mod_raw.replace('T', ' ')[:16] if mod_raw else '—'
                    docs.append({
                        'id': f.get('id', ''),
                        'name': f.get('name', 'Untitled'),
                        'category': cat,
                        'modified': mod_clean,
                        'link': f.get('webViewLink', '')
                    })

            self.loaded.emit(True, docs, "")
        except Exception as err:
            self.loaded.emit(False, [], str(err))


class _DocUploadWorker(QThread):
    """Uploads a local operational document into Operational Docs/<Category> on Google Drive."""
    finished = Signal(bool, str)

    def __init__(self, local_path: str, category: str):
        super().__init__()
        self.local_path = local_path
        self.category = category

    def run(self) -> None:
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.finished.emit(False, "Authentication missing. Connect Google account in sidebar.")
            return

        try:
            service = build('drive', 'v3', credentials=creds)
            ops_root_id = ensure_subfolder(service, "Operational Docs", FPD_ROOT_FOLDER_ID)
            cat_folder_id = ensure_subfolder(service, self.category, ops_root_id)

            filename = Path(self.local_path).name
            ext = Path(self.local_path).suffix.lower()
            mime_map = {
                '.pdf': 'application/pdf',
                '.csv': 'text/csv',
                '.txt': 'text/plain',
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg',
            }
            mime = mime_map.get(ext, 'application/octet-stream')
            media = MediaFileUpload(self.local_path, mimetype=mime, resumable=True)

            q = f"name = '{filename}' and '{cat_folder_id}' in parents and trashed = false"
            existing = service.files().list(q=q, spaces='drive', fields='files(id)').execute().get('files', [])

            if existing:
                service.files().update(fileId=existing[0]['id'], media_body=media).execute()
            else:
                meta = {'name': filename, 'parents': [cat_folder_id]}
                service.files().create(body=meta, media_body=media, fields='id').execute()

            self.finished.emit(True, f"Uploaded '{filename}' to Operational Docs / {self.category}.")
        except Exception as err:
            self.finished.emit(False, str(err))


class DocumentCenterView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.documents: List[Dict[str, Any]] = []
        self._list_worker = None
        self._upload_worker = None
        self.init_ui()
        self.refresh_documents()

    def init_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(15)

        # Header
        header_layout = QHBoxLayout()
        lbl_title = QLabel("📁 Operational Document Center")
        lbl_title.setFont(QFont(get_default_font_family(), 18, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        header_layout.addWidget(lbl_title)

        header_layout.addStretch()

        self.btn_refresh = QPushButton("🔄 Sync Drive")
        self.btn_refresh.setFixedHeight(35)
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.setStyleSheet(
            "background-color: #313244; color: #89B4FA; border: 1px solid #89B4FA; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_refresh.clicked.connect(self.refresh_documents)
        header_layout.addWidget(self.btn_refresh)

        self.btn_upload = QPushButton("☁️ Upload New Document")
        self.btn_upload.setFixedHeight(35)
        self.btn_upload.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_upload.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 15px;"
        )
        self.btn_upload.clicked.connect(self.upload_document)
        header_layout.addWidget(self.btn_upload)
        main_layout.addLayout(header_layout)

        # Filters
        filter_frame = QFrame()
        filter_frame.setStyleSheet("background-color: #1E1E2E; border-radius: 10px;")
        filter_layout = QHBoxLayout(filter_frame)
        filter_layout.setContentsMargins(15, 12, 15, 12)
        filter_layout.setSpacing(10)

        control_style = "background-color: #313244; color: #CDD6F4; border-radius: 6px; padding: 0 10px;"

        self.txt_search = QLineEdit()
        self.txt_search.setPlaceholderText("🔍 Filter documents by filename...")
        self.txt_search.setFixedHeight(35)
        self.txt_search.setStyleSheet(control_style)
        self.txt_search.textChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.txt_search, stretch=2)

        self.cmb_category = QComboBox()
        self.cmb_category.addItems(["All Categories"] + DOC_CATEGORIES)
        self.cmb_category.setFixedHeight(35)
        self.cmb_category.setStyleSheet(control_style)
        self.cmb_category.currentIndexChanged.connect(self.apply_filters)
        filter_layout.addWidget(self.cmb_category, stretch=1)

        main_layout.addWidget(filter_frame)

        # Document Table
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Document Name", "Category", "Last Modified", "Action"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(1, 130)
        self.table.setColumnWidth(2, 155)
        self.table.setColumnWidth(3, 120)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setStyleSheet("""
            QTableWidget { background-color: #1E1E2E; color: #CDD6F4; gridline-color: #313244; border: none; border-radius: 8px; }
            QHeaderView::section { background-color: #181825; color: #89B4FA; padding: 8px; font-weight: bold; border: none; }
        """)
        main_layout.addWidget(self.table)

    def refresh_documents(self) -> None:
        self.btn_refresh.setEnabled(False)
        self.table.setRowCount(1)
        self.table.setItem(0, 0, QTableWidgetItem("Syncing Operational Docs from Google Drive..."))

        self._list_worker = _DocListWorker()
        self._list_worker.loaded.connect(self._on_docs_loaded)
        self._list_worker.start()

    def _on_docs_loaded(self, success: bool, docs: list, err_msg: str) -> None:
        self.btn_refresh.setEnabled(True)
        if not success:
            self.documents = []
            self.table.setRowCount(1)
            self.table.setItem(0, 0, QTableWidgetItem(err_msg or "Unable to load documents."))
            self.table.setItem(0, 1, QTableWidgetItem("—"))
            self.table.setItem(0, 2, QTableWidgetItem("—"))
            self.table.setCellWidget(0, 3, None)
            return

        self.documents = docs
        self.apply_filters()

    def apply_filters(self) -> None:
        cat_filter = self.cmb_category.currentText()
        query = self.txt_search.text().strip().lower()

        filtered = [
            d for d in self.documents
            if (cat_filter == "All Categories" or d.get('category') == cat_filter)
            and (not query or query in str(d.get('name', '')).lower())
        ]

        if not filtered:
            self.table.setRowCount(1)
            self.table.setItem(0, 0, QTableWidgetItem("No operational documents found in selected category."))
            self.table.setItem(0, 1, QTableWidgetItem("—"))
            self.table.setItem(0, 2, QTableWidgetItem("—"))
            self.table.setCellWidget(0, 3, None)
            return

        self.table.setRowCount(len(filtered))
        for row_idx, doc in enumerate(filtered):
            self.table.setItem(row_idx, 0, QTableWidgetItem(str(doc.get('name', ''))))
            self.table.setItem(row_idx, 1, QTableWidgetItem(str(doc.get('category', ''))))
            self.table.setItem(row_idx, 2, QTableWidgetItem(str(doc.get('modified', ''))))

            link = str(doc.get('link', '')).strip()
            btn_open = QPushButton("🔗 Open")
            btn_open.setFixedHeight(26)
            btn_open.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_open.setEnabled(bool(link))
            btn_open.setStyleSheet(
                "background-color: #313244; color: #A6E3A1; border: 1px solid #A6E3A1; "
                "border-radius: 4px; font-weight: bold; margin: 2px 6px;"
            )
            if link:
                btn_open.clicked.connect(lambda _checked=False, url=link: QDesktopServices.openUrl(QUrl(url)))
            self.table.setCellWidget(row_idx, 3, btn_open)

    def upload_document(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Operational Document",
            "",
            "Documents (*.pdf *.docx *.xlsx *.csv *.txt *.png *.jpg *.jpeg);;All Files (*)"
        )
        if not file_path or not os.path.exists(file_path):
            return

        default_idx = 0
        current_cat = self.cmb_category.currentText()
        if current_cat in DOC_CATEGORIES:
            default_idx = DOC_CATEGORIES.index(current_cat)

        category, ok = QInputDialog.getItem(
            self,
            "Select Document Category",
            "Destination Drive Folder (Operational Docs):",
            DOC_CATEGORIES,
            default_idx,
            False
        )
        if not ok or not category:
            return

        self.btn_upload.setEnabled(False)
        self.btn_upload.setText("⏳ Uploading...")

        self._upload_worker = _DocUploadWorker(file_path, category)
        self._upload_worker.finished.connect(self._on_upload_finished)
        self._upload_worker.start()

    def _on_upload_finished(self, success: bool, message: str) -> None:
        self.btn_upload.setEnabled(True)
        self.btn_upload.setText("☁️ Upload New Document")

        if success:
            QMessageBox.information(self, "Upload Complete", f"✅ {message}")
            self.refresh_documents()
        else:
            QMessageBox.warning(self, "Upload Failed", f"⚠️ {message}")