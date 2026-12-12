"""
utils/audit_logger.py
---------------------
Resolves actor/machine identity, records immutable Old -> New audit entries in SQLite,
and dispatches non-blocking background pushes to FPD_Audit_Log in Google Sheets.
"""

from __future__ import annotations

import getpass
import platform
import socket
import subprocess
from datetime import datetime
from typing import TYPE_CHECKING, Any, List, Optional, Tuple

from PySide6.QtCore import QThread
from googleapiclient.discovery import build

from cloud_sync import get_gcp_credentials, sync_audit_log_to_cloud

if TYPE_CHECKING:
    from db_manager import DatabaseManager

_CACHED_GOOGLE_EMAIL: Optional[str] = None
_ACTIVE_WORKERS: List[QThread] = []


def get_machine_identity() -> str:
    """Returns a stable '<os_user>@<machine>' label even when macOS DHCP sets an ip-* hostname."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"

    host = ""
    try:
        raw_host = socket.gethostname().split(".")[0]
        if raw_host and not raw_host.startswith("ip-"):
            host = raw_host
    except Exception:
        pass

    if not host and platform.system() == "Darwin":
        try:
            out = subprocess.check_output(
                ["scutil", "--get", "ComputerName"], stderr=subprocess.DEVNULL, timeout=1
            ).decode().strip()
            if out:
                host = out.replace(" ", "-")
        except Exception:
            host = "MacBook"

    if not host:
        host = platform.node().split(".")[0] or "Workstation"

    return f"{user}@{host}"


def get_current_actor() -> Tuple[str, str]:
    """
    Returns (actor_label, machine_id) combining the active Google account email
    and local machine identity, e.g. ('rocky@domain.com (ozii@MacBook)', 'ozii@MacBook').
    """
    global _CACHED_GOOGLE_EMAIL
    machine_id = get_machine_identity()

    if not _CACHED_GOOGLE_EMAIL:
        creds = get_gcp_credentials(interactive=False)
        if creds and creds.valid:
            try:
                service = build("drive", "v3", credentials=creds)
                about = service.about().get(fields="user(emailAddress)").execute()
                email = str(about.get("user", {}).get("emailAddress", "")).strip()
                if email:
                    _CACHED_GOOGLE_EMAIL = email
            except Exception:
                pass

    if _CACHED_GOOGLE_EMAIL:
        return f"{_CACHED_GOOGLE_EMAIL} ({machine_id})", machine_id
    return f"Offline Session ({machine_id})", machine_id


class _AuditPushWorker(QThread):
    """Pushes a single audit payload to FPD_Audit_Log and marks its sync_queue row synced."""

    def __init__(self, db_manager: DatabaseManager, queue_id: int, payload: dict):
        super().__init__()
        self.db = db_manager
        self.queue_id = queue_id
        self.payload = payload

    def run(self) -> None:
        ok, _ = sync_audit_log_to_cloud(self.payload)
        if ok and self.queue_id:
            self.db.mark_mutation_synced(self.queue_id)


def record_audit_event(
    db_manager: DatabaseManager,
    vehicle_id: str,
    target_label: str,
    field_name: str,
    old_value: Any,
    new_value: Any,
    action_type: str = "UPDATE",
    async_push: bool = True,
) -> dict:
    """
    Logs an immutable Old -> New change locally and dispatches an immediate cloud push.
    Skips logging if old_value and new_value normalize to identical strings.
    """
    old_str = "" if old_value is None else str(old_value).strip()
    new_str = "" if new_value is None else str(new_value).strip()

    if old_str == new_str and action_type not in ("ADD_UNIT", "RETIRE_UNIT", "RESTORE_UNIT", "SERVICE_LOG", "REVERT"):
        return {}

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    actor, machine_id = get_current_actor()

    entry = {
        "timestamp": ts,
        "actor": actor,
        "machine_id": machine_id,
        "vehicle_id": str(vehicle_id or "").strip(),
        "target_label": str(target_label or vehicle_id or "").strip(),
        "action_type": action_type,
        "field_name": field_name,
        "old_value": old_str,
        "new_value": new_str,
    }

    queue_id = db_manager.insert_audit_entry(entry)

    if async_push:
        worker = _AuditPushWorker(db_manager, queue_id, entry)
        _ACTIVE_WORKERS.append(worker)
        worker.finished.connect(lambda w=worker: _ACTIVE_WORKERS.remove(w) if w in _ACTIVE_WORKERS else None)
        worker.start()

    return entry