"""
utils/backup_manager.py
-----------------------
Daily staging SQLite snapshots (updated in-place across same-day launches),
approval promotion to locked daily archives with 30-day rolling retention,
and Admin-PIN-gated Cross-Machine Snapshot Inspector.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QTabWidget, QMessageBox, QInputDialog, QLineEdit,
    QAbstractItemView, QFrame
)
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QFont

from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

import config
from config import FPD_ROOT_FOLDER_ID
from cloud_sync import get_gcp_credentials, ensure_subfolder
from utils.admin_auth import hash_pin, is_admin_unlocked, set_admin_unlocked
from utils.audit_logger import get_machine_identity
from utils.platform_helper import get_default_font_family

if TYPE_CHECKING:
    from db_manager import DatabaseManager

_ACTIVE_BACKUP_WORKERS: List[QThread] = []
DEFAULT_RETENTION_DAYS = 30
_DAILY_STAGING_REASONS = {"startup", "sync", "daily"}


def sanitize_machine_folder_name(raw_machine_id: str) -> str:
    """Strips quotes and unsafe characters so Drive API queries do not fail on apostrophes."""
    cleaned = raw_machine_id.replace("'", "").replace("\u2019", "").replace('"', "")
    cleaned = re.sub(r"[^A-Za-z0-9@._-]+", "_", cleaned).strip("_")
    return cleaned or "Unknown-Workstation"


def _prune_stale_local_snapshots(backups_dir: Path, retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
    """Removes local snapshot .db files older than retention_days."""
    cutoff_ts = (datetime.now() - timedelta(days=retention_days)).timestamp()
    for path in backups_dir.glob("fpd_*.db"):
        try:
            if path.stat().st_mtime < cutoff_ts:
                path.unlink()
        except Exception:
            pass


def _auto_promote_prior_day_staging(backups_dir: Path, safe_machine: str, today_str: str) -> None:
    """Promotes any unapproved staging snapshot from an earlier calendar date into an approved daily archive."""
    prefix = f"fpd_staging_{safe_machine}_"
    for path in backups_dir.glob(f"{prefix}*.db"):
        date_part = path.stem[len(prefix):]
        if date_part and date_part != today_str:
            approved_target = backups_dir / f"fpd_approved_{safe_machine}_{date_part}.db"
            try:
                if not approved_target.exists():
                    os.replace(str(path), str(approved_target))
                else:
                    path.unlink()
            except Exception as err:
                print(f"[BACKUP WARNING] Prior-day staging promotion skipped for {path.name}: {err}")


def create_atomic_local_snapshot(
    source_db_path: Path,
    reason: str = "startup",
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> Optional[Path]:
    """
    Creates an atomic SQLite backup in <data_dir>/backups:
      - Daily reasons ('startup', 'sync', 'daily') update today's single staging file in-place.
      - 'approved' writes/updates today's locked daily archive (fpd_approved_<Machine>_YYYY-MM-DD.db).
      - Safety reasons ('pre_revert', 'pre_restore', 'manual') write timestamped checkpoints.
    """
    if not source_db_path or not Path(source_db_path).exists():
        return None

    backups_dir = Path(source_db_path).parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)

    safe_machine = sanitize_machine_folder_name(get_machine_identity())
    safe_reason = re.sub(r"[^A-Za-z0-9_-]+", "_", reason).strip("_").lower() or "startup"
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")

    _auto_promote_prior_day_staging(backups_dir, safe_machine, today_str)

    if safe_reason in _DAILY_STAGING_REASONS:
        dest_path = backups_dir / f"fpd_staging_{safe_machine}_{today_str}.db"
    elif safe_reason == "approved":
        dest_path = backups_dir / f"fpd_approved_{safe_machine}_{today_str}.db"
    else:
        ts = now.strftime("%Y%m%d_%H%M%S")
        dest_path = backups_dir / f"fpd_safety_{safe_machine}_{ts}_{safe_reason}.db"

    tmp_path = backups_dir / f".tmp_{dest_path.name}_{os.getpid()}.db"

    try:
        src_conn = sqlite3.connect(str(source_db_path))
        dst_conn = sqlite3.connect(str(tmp_path))
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.close()
        src_conn.close()

        os.replace(str(tmp_path), str(dest_path))
        _prune_stale_local_snapshots(backups_dir, retention_days=retention_days)
        return dest_path
    except Exception as err:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        print(f"[BACKUP WARNING] Local atomic snapshot failed: {err}")
        return None


def find_vehicle_in_local_snapshots(source_db_path: Path, vehicle_id: str) -> Optional[Dict[str, Any]]:
    """Searches newest-to-oldest local snapshots (staging, approved, safety) for a full vehicle record."""
    if not source_db_path:
        return None
    backups_dir = Path(source_db_path).parent / "backups"
    if not backups_dir.exists():
        return None

    snapshots = sorted(backups_dir.glob("fpd_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for snap in snapshots:
        try:
            conn = sqlite3.connect(str(snap))
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM master_vehicles WHERE vehicle_id = ?", (vehicle_id,)).fetchone()
            conn.close()
            if row:
                return dict(row)
        except Exception:
            continue
    return None


def upload_snapshot_to_drive(
    snapshot_path: Path, retention_days: int = DEFAULT_RETENTION_DAYS
) -> Tuple[bool, str]:
    """
    Upserts a local .db snapshot into FPD_ROOT_FOLDER_ID / Backups / <Machine>/
    (updating same-day staging/approved files in-place) and purges files older than retention_days.
    """
    if not snapshot_path or not Path(snapshot_path).exists():
        return False, "Snapshot file missing."

    creds = get_gcp_credentials(interactive=False)
    if not creds or not creds.valid:
        return False, "Google authentication unavailable."

    if not FPD_ROOT_FOLDER_ID:
        return False, "FPD_ROOT_FOLDER_ID not configured."

    try:
        service = build("drive", "v3", credentials=creds)
        backups_root_id = ensure_subfolder(service, "Backups", FPD_ROOT_FOLDER_ID)
        machine_folder_name = sanitize_machine_folder_name(get_machine_identity())
        machine_folder_id = ensure_subfolder(service, machine_folder_name, backups_root_id)

        media = MediaFileUpload(str(snapshot_path), mimetype="application/x-sqlite3", resumable=True)

        # Upsert by filename so daily staging/approved snapshots update in-place without Drive clutter
        q_existing = (
            f"'{machine_folder_id}' in parents and "
            f"name = '{snapshot_path.name}' and "
            f"trashed = false"
        )
        existing_res = service.files().list(q=q_existing, spaces="drive", fields="files(id)").execute()
        existing_files = existing_res.get("files", [])

        if existing_files:
            service.files().update(fileId=existing_files[0]["id"], media_body=media, fields="id").execute()
            action_verb = "Updated"
        else:
            meta = {"name": snapshot_path.name, "parents": [machine_folder_id]}
            service.files().create(body=meta, media_body=media, fields="id").execute()
            action_verb = "Uploaded"

        # Age-based purge: delete snapshots older than retention_days (default 30 days)
        cutoff_utc = datetime.now(timezone.utc) - timedelta(days=retention_days)
        q_all = (
            f"'{machine_folder_id}' in parents and "
            f"mimeType != 'application/vnd.google-apps.folder' and "
            f"trashed = false"
        )
        res = service.files().list(
            q=q_all,
            spaces="drive",
            fields="files(id, name, createdTime, modifiedTime)",
            orderBy="modifiedTime desc",
        ).execute()

        for f in res.get("files", []):
            raw_ts = str(f.get("modifiedTime") or f.get("createdTime") or "").strip()
            if not raw_ts:
                continue
            try:
                dt_file = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt_file < cutoff_utc:
                    service.files().delete(fileId=f["id"]).execute()
            except Exception:
                pass

        return True, f"{action_verb} {snapshot_path.name} in Backups/{machine_folder_name} (30-day retention)"
    except Exception as err:
        return False, str(err)


def run_sync_backup_now(source_db_path: Path, reason: str = "startup") -> Tuple[bool, str]:
    """Synchronous snapshot + Drive upsert helper (safe to call inside existing QThreads)."""
    snap = create_atomic_local_snapshot(source_db_path, reason=reason, retention_days=DEFAULT_RETENTION_DAYS)
    if not snap:
        return False, "Failed to create local SQLite snapshot."
    return upload_snapshot_to_drive(snap, retention_days=DEFAULT_RETENTION_DAYS)


def promote_staging_snapshot_now(source_db_path: Path) -> Tuple[bool, str]:
    """
    Promotes today's daily state into a locked daily archive (fpd_approved_<Machine>_YYYY-MM-DD.db)
    locally and on Google Drive for 30-day retention.
    """
    return run_sync_backup_now(source_db_path, reason="approved")


class BackgroundBackupWorker(QThread):
    """Creates an atomic SQLite snapshot and upserts it to Google Drive in the background."""
    finished_backup = Signal(bool, str)

    def __init__(self, source_db_path: Path, reason: str = "manual"):
        super().__init__()
        self.source_db_path = Path(source_db_path)
        self.reason = reason

    def run(self) -> None:
        ok, msg = run_sync_backup_now(self.source_db_path, reason=self.reason)
        self.finished_backup.emit(ok, msg)


def trigger_async_backup(source_db_path: Path, reason: str = "pre_revert") -> None:
    """Fires a detached background backup without blocking the UI."""
    worker = BackgroundBackupWorker(source_db_path, reason=reason)
    _ACTIVE_BACKUP_WORKERS.append(worker)
    worker.finished.connect(
        lambda w=worker: _ACTIVE_BACKUP_WORKERS.remove(w) if w in _ACTIVE_BACKUP_WORKERS else None
    )
    worker.start()


def trigger_async_approval_promotion(source_db_path: Path) -> None:
    """Promotes today's daily staging snapshot to an approved 30-day archive in the background."""
    trigger_async_backup(source_db_path, reason="approved")


class _RemoteCatalogWorker(QThread):
    """Lists all machine backup folders and .db snapshots under FPD_ROOT_FOLDER_ID/Backups."""
    loaded = Signal(bool, dict, str)

    def run(self) -> None:
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.loaded.emit(False, {}, "Connect Google account in sidebar to access remote backups.")
            return

        try:
            service = build("drive", "v3", credentials=creds)
            backups_root_id = ensure_subfolder(service, "Backups", FPD_ROOT_FOLDER_ID)

            q_folders = (
                f"'{backups_root_id}' in parents and "
                f"mimeType = 'application/vnd.google-apps.folder' and "
                f"trashed = false"
            )
            f_res = service.files().list(
                q=q_folders, spaces="drive", fields="files(id, name)", orderBy="name asc"
            ).execute()

            catalog: Dict[str, List[Dict[str, Any]]] = {}
            for folder in f_res.get("files", []):
                m_name = folder["name"]
                m_id = folder["id"]
                q_files = (
                    f"'{m_id}' in parents and "
                    f"mimeType != 'application/vnd.google-apps.folder' and "
                    f"trashed = false"
                )
                files_res = service.files().list(
                    q=q_files,
                    spaces="drive",
                    fields="files(id, name, size, createdTime, modifiedTime)",
                    orderBy="modifiedTime desc",
                ).execute()
                catalog[m_name] = files_res.get("files", [])

            self.loaded.emit(True, catalog, "")
        except Exception as err:
            self.loaded.emit(False, {}, str(err))


class _DownloadSnapshotWorker(QThread):
    """Downloads a remote .db snapshot from Google Drive to a temporary local path."""
    downloaded = Signal(bool, str, str)

    def __init__(self, file_id: str, file_name: str):
        super().__init__()
        self.file_id = file_id
        self.file_name = file_name

    def run(self) -> None:
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.downloaded.emit(False, "", "Google authentication unavailable.")
            return

        try:
            service = build("drive", "v3", credentials=creds)
            request = service.files().get_media(fileId=self.file_id)
            tmp_dir = Path(tempfile.gettempdir()) / "fpd_snapshot_inspector"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            dest = tmp_dir / self.file_name

            with open(dest, "wb") as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk()

            self.downloaded.emit(True, str(dest), "")
        except Exception as err:
            self.downloaded.emit(False, "", str(err))


class BackupInspectorDialog(QDialog):
    """
    Admin-PIN-gated viewer for inspecting remote SQLite snapshots across all machines
    (MacBook, Windows Workstation, Shop Laptops) without touching live data.
    """

    def __init__(self, db_manager: DatabaseManager, parent=None):
        super().__init__(parent)
        self.db = db_manager
        self.catalog: Dict[str, List[Dict[str, Any]]] = {}
        self.active_snapshot_path: Optional[str] = None
        self._cat_worker: Optional[_RemoteCatalogWorker] = None
        self._dl_worker: Optional[_DownloadSnapshotWorker] = None
        self._bak_worker: Optional[BackgroundBackupWorker] = None

        self.setWindowTitle("🗄️ Admin Cloud Backup & Cross-Machine Snapshot Inspector")
        self.resize(1120, 650)
        self.setStyleSheet("background-color: #181825; color: #CDD6F4;")
        self.init_ui()
        self._enforce_admin_gate()

    def init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # Header
        hdr = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)

        lbl_title = QLabel("🗄️ Remote Cloud Backups & 30-Day Cross-Machine Inspector")
        lbl_title.setFont(QFont(get_default_font_family(), 15, QFont.Weight.Bold))
        lbl_title.setStyleSheet("color: #CDD6F4;")
        title_col.addWidget(lbl_title)

        lbl_sub = QLabel(
            "Daily staging snapshots update in-place; approved snapshots lock for 30 days under Backups/<Machine>/."
        )
        lbl_sub.setStyleSheet("color: #A6ADC8; font-size: 11px;")
        title_col.addWidget(lbl_sub)
        hdr.addLayout(title_col)
        hdr.addStretch()

        self.btn_approve_now = QPushButton("✅ Approve Daily Archive")
        self.btn_approve_now.setFixedHeight(34)
        self.btn_approve_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_approve_now.setStyleSheet(
            "background-color: #313244; color: #A6E3A1; border: 1px solid #A6E3A1; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_approve_now.clicked.connect(self.approve_daily_now)
        hdr.addWidget(self.btn_approve_now)

        self.btn_backup_now = QPushButton("☁️ Safety Checkpoint")
        self.btn_backup_now.setFixedHeight(34)
        self.btn_backup_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_backup_now.setStyleSheet(
            "background-color: #313244; color: #89B4FA; border: 1px solid #89B4FA; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_backup_now.clicked.connect(self.backup_now)
        hdr.addWidget(self.btn_backup_now)

        self.btn_admin = QPushButton()
        self.btn_admin.setFixedHeight(34)
        self.btn_admin.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_admin.clicked.connect(self.unlock_admin)
        hdr.addWidget(self.btn_admin)
        layout.addLayout(hdr)

        # Selector Bar
        sel_frame = QFrame()
        sel_frame.setStyleSheet("background-color: #1E1E2E; border-radius: 8px;")
        s_lay = QHBoxLayout(sel_frame)
        s_lay.setContentsMargins(12, 10, 12, 10)
        s_lay.setSpacing(10)

        ctrl_style = "background-color: #313244; color: #CDD6F4; border-radius: 5px; padding: 0 8px;"

        lbl_m = QLabel("Workstation:")
        lbl_m.setStyleSheet("color: #89B4FA; font-weight: bold;")
        s_lay.addWidget(lbl_m)

        self.cmb_machine = QComboBox()
        self.cmb_machine.setFixedHeight(32)
        self.cmb_machine.setMinimumWidth(220)
        self.cmb_machine.setStyleSheet(ctrl_style)
        self.cmb_machine.currentTextChanged.connect(self._on_machine_changed)
        s_lay.addWidget(self.cmb_machine)

        lbl_s = QLabel("Snapshot:")
        lbl_s.setStyleSheet("color: #89B4FA; font-weight: bold;")
        s_lay.addWidget(lbl_s)

        self.cmb_snapshot = QComboBox()
        self.cmb_snapshot.setFixedHeight(32)
        self.cmb_snapshot.setStyleSheet(ctrl_style)
        s_lay.addWidget(self.cmb_snapshot, stretch=2)

        self.btn_load_snap = QPushButton("🔍 Inspect Snapshot")
        self.btn_load_snap.setFixedHeight(32)
        self.btn_load_snap.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_load_snap.setStyleSheet(
            "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 5px; padding: 0 14px;"
        )
        self.btn_load_snap.clicked.connect(self.download_and_inspect)
        s_lay.addWidget(self.btn_load_snap)

        self.btn_refresh_cat = QPushButton("🔄")
        self.btn_refresh_cat.setFixedSize(32, 32)
        self.btn_refresh_cat.setToolTip("Refresh Remote Backup List")
        self.btn_refresh_cat.setStyleSheet("background-color: #313244; color: #CDD6F4; border-radius: 5px;")
        self.btn_refresh_cat.clicked.connect(self.load_remote_catalog)
        s_lay.addWidget(self.btn_refresh_cat)

        layout.addWidget(sel_frame)

        # Status Banner
        self.lbl_status = QLabel("🔒 Admin PIN required to view cross-machine backups.")
        self.lbl_status.setStyleSheet("color: #F9E2AF; font-size: 12px; font-weight: bold;")
        layout.addWidget(self.lbl_status)

        # Read-Only Snapshot Tables (4 Tabs)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #313244; border-radius: 6px; background-color: #1E1E2E; }
            QTabBar::tab { background-color: #181825; color: #A6ADC8; padding: 8px 16px; border-top-left-radius: 6px; border-top-right-radius: 6px; }
            QTabBar::tab:selected { background-color: #313244; color: #89B4FA; font-weight: bold; }
        """)

        self.tbl_vehicles = self._make_table()
        self.tbl_services = self._make_table()
        self.tbl_cards = self._make_table()
        self.tbl_audit = self._make_table()

        self.tabs.addTab(self.tbl_vehicles, "🚐 Vehicles (0)")
        self.tabs.addTab(self.tbl_services, "🔧 Service Logs (0)")
        self.tabs.addTab(self.tbl_cards, "⛽ Fuel Card History (0)")
        self.tabs.addTab(self.tbl_audit, "🛡️ Audit Log (0)")
        layout.addWidget(self.tabs)

        # Bottom Actions
        bot = QHBoxLayout()
        self.btn_restore = QPushButton("⚠️ Restore Snapshot to This Machine's Local Cache")
        self.btn_restore.setFixedHeight(34)
        self.btn_restore.setEnabled(False)
        self.btn_restore.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_restore.setStyleSheet(
            "background-color: #313244; color: #F38BA8; border: 1px solid #F38BA8; "
            "font-weight: bold; border-radius: 6px; padding: 0 14px;"
        )
        self.btn_restore.clicked.connect(self.restore_snapshot_locally)
        bot.addWidget(self.btn_restore)
        bot.addStretch()

        btn_close = QPushButton("Close")
        btn_close.setFixedHeight(34)
        btn_close.setStyleSheet("background-color: #45475A; color: #CDD6F4; border-radius: 6px; padding: 0 18px;")
        btn_close.clicked.connect(self.accept)
        bot.addWidget(btn_close)
        layout.addLayout(bot)

    def _make_table(self) -> QTableWidget:
        tbl = QTableWidget()
        tbl.verticalHeader().setVisible(False)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        tbl.horizontalHeader().setStretchLastSection(True)
        tbl.setStyleSheet("""
            QTableWidget { background-color: #1E1E2E; color: #CDD6F4; gridline-color: #313244; border: none; }
            QHeaderView::section { background-color: #11111B; color: #89B4FA; padding: 7px; font-weight: bold; border: none; }
        """)
        return tbl

    def _get_stored_pin_hash(self) -> str:
        cfg_hash = str(getattr(config, "ADMIN_PIN_HASH", "") or "").strip()
        if cfg_hash:
            return cfg_hash
        return self.db.get_meta("admin_pin_hash", "").strip()

    def _enforce_admin_gate(self) -> None:
        unlocked = is_admin_unlocked()
        self.cmb_machine.setEnabled(unlocked)
        self.cmb_snapshot.setEnabled(unlocked)
        self.btn_load_snap.setEnabled(unlocked)
        self.btn_refresh_cat.setEnabled(unlocked)

        if unlocked:
            self.btn_admin.setText("🔓 Admin Unlocked")
            self.btn_admin.setStyleSheet(
                "background-color: #A6E3A1; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 14px;"
            )
            self.load_remote_catalog()
        else:
            self.btn_admin.setText("🔒 Unlock Admin Access")
            self.btn_admin.setStyleSheet(
                "background-color: #F9E2AF; color: #11111B; font-weight: bold; border-radius: 6px; padding: 0 14px;"
            )

    def unlock_admin(self) -> None:
        if is_admin_unlocked():
            return
        stored_hash = self._get_stored_pin_hash()
        if not stored_hash:
            QMessageBox.information(
                self,
                "Configure Admin PIN",
                "Open 'Audit & Revert' and click 'Admin Locked' once to create your Admin PIN first."
            )
            return

        entered, ok = QInputDialog.getText(
            self, "Admin PIN Required", "Enter Admin PIN to inspect cloud backups:", QLineEdit.EchoMode.Password
        )
        if not ok:
            return

        if hash_pin(entered) == stored_hash:
            set_admin_unlocked(True)
            self._enforce_admin_gate()
        else:
            QMessageBox.warning(self, "Access Denied", "❌ Incorrect Admin PIN.")

    def approve_daily_now(self) -> None:
        self.btn_approve_now.setEnabled(False)
        self.btn_approve_now.setText("⏳ Promoting Daily Archive...")
        self._bak_worker = BackgroundBackupWorker(self.db.db_path, reason="approved")
        self._bak_worker.finished_backup.connect(self._on_approve_done)
        self._bak_worker.start()

    def _on_approve_done(self, ok: bool, msg: str) -> None:
        self.btn_approve_now.setEnabled(True)
        self.btn_approve_now.setText("✅ Approve Daily Archive")
        if ok:
            QMessageBox.information(self, "Daily Archive Approved", f"✅ {msg}")
            if is_admin_unlocked():
                self.load_remote_catalog()
        else:
            QMessageBox.warning(self, "Approval Warning", f"⚠️ {msg}")

    def backup_now(self) -> None:
        self.btn_backup_now.setEnabled(False)
        self.btn_backup_now.setText("⏳ Uploading Checkpoint...")
        self._bak_worker = BackgroundBackupWorker(self.db.db_path, reason="manual")
        self._bak_worker.finished_backup.connect(self._on_backup_now_done)
        self._bak_worker.start()

    def _on_backup_now_done(self, ok: bool, msg: str) -> None:
        self.btn_backup_now.setEnabled(True)
        self.btn_backup_now.setText("☁️ Safety Checkpoint")
        if ok:
            QMessageBox.information(self, "Checkpoint Complete", f"✅ {msg}")
            if is_admin_unlocked():
                self.load_remote_catalog()
        else:
            QMessageBox.warning(self, "Backup Warning", f"⚠️ {msg}")

    def load_remote_catalog(self) -> None:
        if not is_admin_unlocked():
            return
        self.lbl_status.setText("⏳ Scanning Google Drive Backups/<Machine>/ folders...")
        self.lbl_status.setStyleSheet("color: #89B4FA; font-size: 12px; font-weight: bold;")
        self._cat_worker = _RemoteCatalogWorker()
        self._cat_worker.loaded.connect(self._on_catalog_loaded)
        self._cat_worker.start()

    def _on_catalog_loaded(self, ok: bool, catalog: dict, err: str) -> None:
        if not ok:
            self.lbl_status.setText(f"⚠️ {err}")
            self.lbl_status.setStyleSheet("color: #F38BA8; font-size: 12px; font-weight: bold;")
            return

        self.catalog = catalog
        self.cmb_machine.blockSignals(True)
        self.cmb_machine.clear()
        machines = sorted(catalog.keys())
        self.cmb_machine.addItems(machines)
        self.cmb_machine.blockSignals(False)

        if machines:
            self._on_machine_changed(machines[0])
            self.lbl_status.setText(f"✅ Found {len(machines)} workstation backup folder(s) on Google Drive.")
            self.lbl_status.setStyleSheet("color: #A6E3A1; font-size: 12px; font-weight: bold;")
        else:
            self.cmb_snapshot.clear()
            self.lbl_status.setText("No remote snapshots uploaded yet. Click 'Approve Daily Archive' to seed.")
            self.lbl_status.setStyleSheet("color: #F9E2AF; font-size: 12px; font-weight: bold;")

    def _on_machine_changed(self, machine_name: str) -> None:
        self.cmb_snapshot.clear()
        files = self.catalog.get(machine_name, [])
        for f in files:
            name = f["name"]
            if name.startswith("fpd_approved_"):
                tag = "[APPROVED 30d]"
            elif name.startswith("fpd_staging_"):
                tag = "[DAILY STAGING]"
            else:
                tag = "[CHECKPOINT]"
            kb = int(int(f.get("size", 0) or 0) / 1024)
            updated = str(f.get("modifiedTime") or f.get("createdTime") or "").replace("T", " ")[:16]
            label = f"{tag} {name}  ({kb} KB | {updated} UTC)"
            self.cmb_snapshot.addItem(label, f)

    def download_and_inspect(self) -> None:
        meta = self.cmb_snapshot.currentData()
        if not meta:
            return

        self.btn_load_snap.setEnabled(False)
        self.lbl_status.setText(f"⏳ Downloading {meta['name']} for read-only inspection...")
        self.lbl_status.setStyleSheet("color: #89B4FA; font-size: 12px; font-weight: bold;")

        self._dl_worker = _DownloadSnapshotWorker(meta["id"], meta["name"])
        self._dl_worker.downloaded.connect(self._on_snapshot_downloaded)
        self._dl_worker.start()

    def _on_snapshot_downloaded(self, ok: bool, local_tmp_path: str, err: str) -> None:
        self.btn_load_snap.setEnabled(True)
        if not ok:
            self.lbl_status.setText(f"❌ Download failed: {err}")
            self.lbl_status.setStyleSheet("color: #F38BA8; font-size: 12px; font-weight: bold;")
            return

        self.active_snapshot_path = local_tmp_path
        self.btn_restore.setEnabled(True)
        self._populate_tables_from_sqlite(local_tmp_path)
        self.lbl_status.setText(f"👁️ Inspecting Read-Only Snapshot: {Path(local_tmp_path).name}")
        self.lbl_status.setStyleSheet("color: #A6E3A1; font-size: 12px; font-weight: bold;")

    def _populate_tables_from_sqlite(self, db_file: str) -> None:
        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        try:
            v_cols = ["vehicle_id", "provider", "status", "mileage", "fuel_card_number", "return_date", "pave_insp"]
            v_count = self._fill_table(self.tbl_vehicles, conn, "master_vehicles", v_cols, "vehicle_id ASC")
            self.tabs.setTabText(0, f"🚐 Vehicles ({v_count})")

            s_cols = ["date", "vehicle_id", "service_type", "vendor", "payment_route", "cost", "mileage"]
            s_count = self._fill_table(self.tbl_services, conn, "service_logs", s_cols, "id DESC")
            self.tabs.setTabText(1, f"🔧 Service Logs ({s_count})")

            c_cols = ["timestamp", "vehicle_id", "action_type", "old_card_number", "new_card_number", "notes"]
            c_count = self._fill_table(self.tbl_cards, conn, "fuel_card_history", c_cols, "id DESC")
            self.tabs.setTabText(2, f"⛽ Fuel Card History ({c_count})")

            a_cols = ["timestamp", "actor", "target_label", "action_type", "field_name", "old_value", "new_value"]
            a_count = self._fill_table(self.tbl_audit, conn, "audit_log", a_cols, "id DESC")
            self.tabs.setTabText(3, f"🛡️ Audit Log ({a_count})")
        finally:
            conn.close()

    def _fill_table(
        self, table: QTableWidget, conn: sqlite3.Connection, table_name: str, cols: List[str], order_by: str
    ) -> int:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        if not exists:
            table.setRowCount(0)
            return 0

        existing_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
        valid_cols = [c for c in cols if c in existing_cols]
        if not valid_cols:
            table.setRowCount(0)
            return 0

        rows = conn.execute(f"SELECT {', '.join(valid_cols)} FROM {table_name} ORDER BY {order_by} LIMIT 500").fetchall()
        table.setColumnCount(len(valid_cols))
        table.setHorizontalHeaderLabels(valid_cols)
        table.setRowCount(len(rows))

        for r_idx, row in enumerate(rows):
            for c_idx, col in enumerate(valid_cols):
                table.setItem(r_idx, c_idx, QTableWidgetItem(str(row[col] if row[col] is not None else "")))

        return len(rows)

    def restore_snapshot_locally(self) -> None:
        if not is_admin_unlocked() or not self.active_snapshot_path or not os.path.exists(self.active_snapshot_path):
            return

        reply = QMessageBox.question(
            self,
            "Confirm Local Cache Rollback",
            f"Overwrite this machine's local SQLite cache with:\n<b>{Path(self.active_snapshot_path).name}</b>?\n\n"
            f"A safety checkpoint of your current local cache will be created first.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        create_atomic_local_snapshot(self.db.db_path, reason="pre_restore")
        src_conn = sqlite3.connect(self.active_snapshot_path)
        dst_conn = sqlite3.connect(str(self.db.db_path))
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.close()
        src_conn.close()

        QMessageBox.information(
            self,
            "Snapshot Restored",
            "✅ Local SQLite cache restored from selected snapshot.\n"
            "Note: Use Admin Revert in the Audit Console if you also need to push specific field rollbacks to Google Sheets."
        )