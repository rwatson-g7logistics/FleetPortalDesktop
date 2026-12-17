"""
FleetPortalDesktop/cloud_sync.py
------------
Handles asynchronous background workers and direct Google API integration.
Manages bidirectional sync, interactive OAuth, dynamic Google Drive subfolder
creation, and isolated document uploads.
"""
from __future__ import annotations

import os
import json
import sqlite3
import gspread
import pandas as pd
import urllib.request
from packaging import version
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Tuple, Any, Dict, Callable

# PySide6 is required for GUI dialogs and background threading
from PySide6.QtCore import QThread, Signal

# google-auth and google-api-python-client are required for Google Drive and Sheets integration
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google_auth_oauthlib.flow import InstalledAppFlow

# googleapiclient is required for Google Drive file and folder management
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from config import (
    SCOPES, TOKEN_PATH, CREDENTIALS_PATH,
    FPD_ROOT_FOLDER_ID, STRICT_FOLDER_LOCK, FPD_SHEET_NAME, APP_VERSION, GITHUB_LATEST_RELEASE_URL
)
from utils.platform_helper import get_app_data_directory
from utils.unit_id_helper import (
    build_provider_alias_map,
    clean_id_text,
    normalize_slug,
    resolve_unit_identifiers,
    strip_provider_prefix,
)

if TYPE_CHECKING:
    from db_manager import DatabaseManager

# In-memory folder lookup cache to eliminate redundant Drive API calls
_FOLDER_CACHE: Dict[Tuple[str, str], str] = {}


def get_gcp_credentials(interactive: bool = False) -> Optional[Any]:
    """Authenticates and returns Google OAuth credentials, purging stale tokens on RefreshError."""
    creds = None
    if os.path.exists(TOKEN_PATH):
        try:
            creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
        except Exception as e:
            print(f"[AUTH WARNING] Could not parse token.json: {e}")
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                print("[AUTH] Attempting silent token refresh with Google...")
                creds.refresh(Request())
                with open(TOKEN_PATH, 'w') as token_file:
                    token_file.write(creds.to_json())
                print("[AUTH SUCCESS] Token refreshed silently and written to disk.")
                return creds
            except RefreshError as re:
                print(f"[AUTH REVOKED] Refresh token expired or revoked ({re}). Purging stale token.json.")
                try:
                    if os.path.exists(TOKEN_PATH):
                        os.remove(TOKEN_PATH)
                except OSError:
                    pass
                creds = None
            except Exception as e:
                print(f"[AUTH WARNING] Token refresh error: {e}")
                creds = None

        if not creds and interactive:
            if not os.path.exists(CREDENTIALS_PATH):
                print(f"[AUTH ERROR] credentials.json not found at {CREDENTIALS_PATH}")
                return None

            try:
                print("[AUTH] Spawning browser OAuth flow (prompt=consent)...")
                flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
                creds = flow.run_local_server(
                    port=0,
                    prompt='consent',
                    authorization_prompt_message="Opening browser for Google authentication...",
                    success_message="Google authentication successful! You may close this window and return to FleetPortal."
                )
                with open(TOKEN_PATH, 'w') as token_file:
                    token_file.write(creds.to_json())

                if os.path.exists(TOKEN_PATH) and os.path.getsize(TOKEN_PATH) > 0:
                    print(f"[AUTH SUCCESS] Fresh token.json verified on disk ({os.path.getsize(TOKEN_PATH)} bytes).")
                else:
                    print("[AUTH ERROR] token.json was not created.")
                    return None
            except Exception as e:
                print(f"[AUTH ERROR] Interactive login failed: {e}")
                return None

    return creds


def get_gspread_client() -> Optional[gspread.Client]:
    """Returns an authorized gspread client instance."""
    creds = get_gcp_credentials(interactive=False)
    return gspread.authorize(creds) if creds else None


def parse_vehicle_id(vehicle_id: str) -> Tuple[str, str]:
    """
    Decomposes Vehicle_ID / Unit_ID into (canonical_provider, stripped_unit_id).
    Handles double prefixes, hyphens, spaces, glued prefixes, and multi-word providers.
    """
    resolved = resolve_unit_identifiers(vehicle_id=str(vehicle_id or ""))
    return resolved["provider"] or "Fleet", resolved["unit_id"]


def build_vehicle_id(provider: str, unit_id: str) -> str:
    """Builds canonical compound Vehicle_ID slug with provider stripped from unit_id."""
    resolved = resolve_unit_identifiers(unit_id=str(unit_id or ""), provider=str(provider or ""))
    return resolved["vehicle_id"]


def _unit_identity(raw_unit: str, raw_provider: str = "") -> Tuple[str, str]:
    """Returns normalized (provider_group, stripped_unit_norm) for resilient sheet matching."""
    resolved = resolve_unit_identifiers(unit_id=raw_unit, provider=raw_provider)
    prov = resolved["provider"]
    alias_map = build_provider_alias_map(extra_providers=[prov] if prov else None)
    p_grp = ""
    if prov:
        p_grp = alias_map.get(prov.lower()) or alias_map.get(normalize_slug(prov), normalize_slug(prov))
    uid_norm = resolved["unit_id"].lstrip("0").lower() or resolved["unit_id"].lower()
    return p_grp, uid_norm


def _find_unit_row_index(all_rows: list, vehicle_id: str, provider_hint: str = "") -> Optional[int]:
    """Finds the 1-based MasterSheet row index even if Col A still holds a legacy prefix."""
    target_grp, target_uid = _unit_identity(vehicle_id, provider_hint)
    if not target_uid:
        return None
    raw_target = clean_id_text(vehicle_id).lower()
    fallback_idx = None

    for idx, row in enumerate(all_rows[1:], start=2):
        if not row:
            continue
        row_uid_raw = clean_id_text(row[0])
        row_prov_raw = clean_id_text(row[1]) if len(row) >= 2 else ""
        if row_uid_raw.lower() == raw_target:
            return idx

        row_grp, row_uid = _unit_identity(row_uid_raw, row_prov_raw)
        if row_uid == target_uid:
            if target_grp and row_grp and row_grp == target_grp:
                return idx
            if not target_grp or not row_grp:
                fallback_idx = idx
    return fallback_idx


def _ensure_fuel_card_headers(ws) -> Tuple[int, int]:
    """
    Ensures 'Fuel_Card_Number' and 'Fuel_Card_Provider' exist in Row 1 of FPD_Master_Sheet.
    Appends missing headers to the end of Row 1 and returns their 1-based column indices.
    """
    headers = ws.row_values(1)
    norm_map = {h.strip().lower().replace(" ", "_"): idx + 1 for idx, h in enumerate(headers)}

    num_col = norm_map.get("fuel_card_number")
    prov_col = norm_map.get("fuel_card_provider")

    if not num_col:
        num_col = len(headers) + 1
        ws.update_cell(1, num_col, "Fuel_Card_Number")
        headers.append("Fuel_Card_Number")

    if not prov_col:
        prov_col = len(headers) + 1
        ws.update_cell(1, prov_col, "Fuel_Card_Provider")
        headers.append("Fuel_Card_Provider")

    return num_col, prov_col


def update_cloud_fuel_card(
    vehicle_id: str,
    fuel_card_number: str,
    fuel_card_provider: str = ""
) -> Tuple[bool, str]:
    """
    Updates active Fuel_Card_Number and Fuel_Card_Provider on a vehicle's row in FPD_Master_Sheet.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing. Connect Google account in sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, _ = get_or_create_fpd_sheet(service, client)
        num_col, prov_col = _ensure_fuel_card_headers(worksheet)

        all_rows = worksheet.get_all_values()
        target_row_idx = _find_unit_row_index(all_rows, vehicle_id)

        if not target_row_idx:
            return False, f"Unit '{vehicle_id}' not found in {FPD_SHEET_NAME}."

        worksheet.update_cell(target_row_idx, num_col, str(fuel_card_number or "").strip())
        worksheet.update_cell(target_row_idx, prov_col, str(fuel_card_provider or "").strip())
        return True, ""

    except Exception as err:
        return False, str(err)


def pull_fpd_master_sheet() -> tuple[bool, pd.DataFrame, str]:
    """
    Downstream sync: Pulls all current records from FPD_Fleet_Master Google Sheet.
    Returns (success, dataframe, error_message).
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, pd.DataFrame(), "Authentication missing. Connect Google account in sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        folder_id = FPD_ROOT_FOLDER_ID

        query = (
            f"name = '{FPD_SHEET_NAME}' and "
            f"'{folder_id}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
        files = res.get('files', [])

        if not files:
            return False, pd.DataFrame(), f"'{FPD_SHEET_NAME}' not found in Google Drive."

        sheet_id = files[0]['id']
        spreadsheet = client.open_by_key(sheet_id)
        worksheet = spreadsheet.sheet1

        data = worksheet.get_all_records()
        if not data:
            return True, pd.DataFrame(), ""

        df = pd.DataFrame(data)
        df.columns = [str(c).strip() for c in df.columns]

        column_map = {
            'Unit_ID': 'unit_id',
            'Unit ID': 'unit_id',
            'Vehicle_ID': 'vehicle_id',
            'Vehicle ID': 'vehicle_id',
            'Unit_Number': 'unit_number',
            'Unit Number': 'unit_number',
            'Provider': 'provider',
            'Status': 'status',
            'Restrictions': 'restrictions',
            'Location': 'location',
            'Camera Status': 'camera_status',
            'Make': 'make',
            'Model': 'model',
            'Year': 'year',
            'VIN': 'vin',
            'Plate': 'plate',
            'State': 'state',
            'Mileage': 'mileage',
            'PAVE_Insp': 'pave_insp',
            'Registration': 'registration',
            'Insurance': 'insurance',
            'Return_Date': 'return_date',
            'Return Date': 'return_date',
            'Fuel_Card_Number': 'fuel_card_number',
            'Fuel Card Number': 'fuel_card_number',
            'Fuel_Card_Provider': 'fuel_card_provider',
            'Fuel Card Provider': 'fuel_card_provider',
            'Unit_Type': 'unit_type',
            'Unit Type': 'unit_type',
            'Size': 'size',
        }
        df = df.rename(columns=column_map)

        # Normalize Fuel Card columns unconditionally
        for col in ("fuel_card_number", "fuel_card_provider"):
            if col in df.columns:
                df[col] = (
                    df[col]
                    .fillna("")
                    .astype(str)
                    .str.replace(r"\.0$", "", regex=True)
                    .str.strip()
                )
            else:
                df[col] = ""

        # Strip accidental multi-line browser copy-paste artifacts unconditionally
        single_line_cols = (
            "unit_id", "vehicle_id", "unit_number", "provider", "status",
            "restrictions", "location", "camera_status", "make", "model",
            "year", "vin", "plate", "state", "size",
        )
        for col in single_line_cols:
            if col in df.columns:
                df[col] = (
                    df[col]
                    .fillna("")
                    .astype(str)
                    .apply(lambda v: clean_id_text(next((ln.strip() for ln in v.splitlines() if ln.strip()), "")))
                )
        if "vin" in df.columns:
            df["vin"] = df["vin"].str.replace(r"[^A-HJ-NPR-Z0-9]", "", regex=True).str.upper()
        if "plate" in df.columns:
            df["plate"] = df["plate"].str.replace(r"[^A-Za-z0-9-]", "", regex=True).str.upper()

        # Resolve canonical (provider, unit_id, vehicle_id) on every row
        norm_units = []
        norm_provs = []
        norm_vids = []
        for _, r in df.iterrows():
            res = resolve_unit_identifiers(
                unit_id=str(r.get("unit_id", "") or ""),
                vehicle_id=str(r.get("vehicle_id", "") or ""),
                unit_number=str(r.get("unit_number", "") or ""),
                provider=str(r.get("provider", "") or ""),
                raw_vin=str(r.get("vin", "") or ""),
            )
            norm_units.append(res["unit_id"])
            norm_provs.append(res["provider"])
            norm_vids.append(res["vehicle_id"])

        df["unit_id"] = norm_units
        df["provider"] = norm_provs
        df["vehicle_id"] = norm_vids
        if "unit_number" in df.columns:
            df = df.drop(columns=["unit_number"])
        df = df[df["vehicle_id"].astype(str).str.strip() != ""].reset_index(drop=True)

        return True, df, ""

    except Exception as e:
        return False, pd.DataFrame(), str(e)


def retire_unit_cloud(unit_id: str, retire_data: dict) -> tuple[bool, str]:
    """
    Moves a vehicle row from FPD_Master_Sheet to FPD_Retired_Sheet.
    Saves full vehicle specifications (Make, Model, Year, VIN, Plate, State).
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing. Connect Google account in sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        folder_id = FPD_ROOT_FOLDER_ID

        # 1. Locate row in FPD_Master_Sheet
        query_master = (
            f"name = '{FPD_SHEET_NAME}' and "
            f"'{folder_id}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query_master, spaces='drive', fields='files(id, name)').execute()
        files = res.get('files', [])
        if not files:
            return False, "Master sheet not found."

        master_ss = client.open_by_key(files[0]['id'])
        master_ws = master_ss.sheet1

        prov_hint, raw_uid = parse_vehicle_id(unit_id)
        if retire_data.get('provider'):
            prov_hint = str(retire_data.get('provider')).strip()

        all_rows = master_ws.get_all_values()
        target_row_idx = _find_unit_row_index(all_rows, unit_id, provider_hint=prov_hint)
        if not target_row_idx:
            return False, f"Unit {unit_id} not found in Google Sheet."
        row_values = all_rows[target_row_idx - 1]

        # 2. Open or Create FPD_Retired_Sheet with 14 Standard Headers
        retired_sheet_name = "FPD_Retired_Sheet"
        query_retired = (
            f"name = '{retired_sheet_name}' and "
            f"'{folder_id}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res_ret = service.files().list(q=query_retired, spaces='drive', fields='files(id, name)').execute()
        ret_files = res_ret.get('files', [])

        retired_headers = [
            'Vehicle_ID', 'Make', 'Model', 'Year', 'VIN', 'Plate', 'State',
            'Final_Mileage', 'Retired_Date', 'Reason', 'Notes',
            'Camera_Uninstalled', 'Digital_Signature', 'PAVE_Outtake'
        ]

        if ret_files:
            retired_ss = client.open_by_key(ret_files[0]['id'])
            retired_ws = retired_ss.sheet1
            # Auto-align header row if it is missing columns
            current_headers = retired_ws.row_values(1)
            if current_headers != retired_headers:
                retired_ws.update([retired_headers], 'A1:N1')
        else:
            file_meta = {
                'name': retired_sheet_name,
                'mimeType': 'application/vnd.google-apps.spreadsheet',
                'parents': [folder_id]
            }
            created = service.files().create(body=file_meta, fields='id').execute()
            retired_ss = client.open_by_key(created['id'])
            retired_ws = retired_ss.sheet1
            retired_ws.append_row(retired_headers)

        # 3. Compile Full 14-Column Payload (Strictly 1:1 with retired_headers)
        combined_vid = build_vehicle_id(prov_hint, raw_uid)
        make = str(retire_data.get('make') or (row_values[6] if len(row_values) > 6 else ''))
        model = str(retire_data.get('model') or (row_values[7] if len(row_values) > 7 else ''))
        year = str(retire_data.get('year') or (row_values[8] if len(row_values) > 8 else ''))
        vin = str(retire_data.get('vin') or (row_values[9] if len(row_values) > 9 else ''))
        plate = str(retire_data.get('plate') or (row_values[10] if len(row_values) > 10 else ''))
        state = str(retire_data.get('state') or (row_values[11] if len(row_values) > 11 else ''))

        raw_mil = retire_data.get('mileage', 0)
        final_mil = int(raw_mil) if str(raw_mil).isdigit() else 0
        if final_mil == 0 and len(row_values) > 12:
            cloud_mil = str(row_values[12]).replace(',', '').split('.')[0]
            final_mil = int(cloud_mil) if cloud_mil.isdigit() else 0

        retired_payload = [
            combined_vid,
            make,
            model,
            year,
            vin,
            plate,
            state,
            final_mil,
            str(retire_data.get('retired_date', '')),
            str(retire_data.get('reason', '')),
            str(retire_data.get('notes', '')),
            str(retire_data.get('camera_uninstalled', 'No')),
            str(retire_data.get('signature', '')),
            str(retire_data.get('pave_link', ''))
        ]
        retired_ws.append_row(retired_payload)

        # 4. Remove active record from Master Sheet
        master_ws.delete_rows(target_row_idx)
        return True, ""

    except Exception as e:
        return False, str(e)


def restore_unit_from_retirement(vehicle_id: str, new_return_date: str, doc_link: str = "") -> Tuple[bool, dict, str]:
    """
    Moves an auto-retired unit from FPD_Retired_Sheet back to FPD_Master_Sheet.
    Reverses Vehicle_ID into canonical Provider and Unit_ID and restores Make, Model, Year, Plate, and State.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, {}, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        folder_id = FPD_ROOT_FOLDER_ID

        # 1. Open FPD_Retired_Sheet
        q_ret = f"name = 'FPD_Retired_Sheet' and '{folder_id}' in parents and trashed = false"
        res_ret = service.files().list(q=q_ret, spaces='drive', fields='files(id)').execute()
        r_files = res_ret.get('files', [])
        if not r_files:
            return False, {}, "FPD_Retired_Sheet not found."

        ret_ss = client.open_by_key(r_files[0]['id'])
        ret_ws = ret_ss.sheet1

        cell = ret_ws.find(vehicle_id)
        if not cell:
            stripped_uid = strip_provider_prefix(vehicle_id)["unit_id"] or vehicle_id
            cell = ret_ws.find(stripped_uid)
        if not cell:
            return False, {}, f"Unit {vehicle_id} not found in FPD_Retired_Sheet."

        row_vals = ret_ws.row_values(cell.row)

        # 2. Reverse Vehicle_ID slug into full canonical Provider and Unit ID
        clean_vid = str(row_vals[0])
        prov, unit_num = parse_vehicle_id(clean_vid)

        make = str(row_vals[1] if len(row_vals) > 1 else '')
        model = str(row_vals[2] if len(row_vals) > 2 else '')
        year = str(row_vals[3] if len(row_vals) > 3 else '')
        vin = str(row_vals[4] if len(row_vals) > 4 else '')
        plate = str(row_vals[5] if len(row_vals) > 5 else '')
        state = str(row_vals[6] if len(row_vals) > 6 else '')
        mil = int(row_vals[7]) if len(row_vals) > 7 and str(row_vals[7]).isdigit() else 0

        # 3. Append to FPD_Master_Sheet
        worksheet, _ = get_or_create_fpd_sheet(service, client)
        restored_row = [
            unit_num, prov, 'Active', 'Clear', 'WNC4', 'No',
            make, model, year, vin, plate, state, mil, doc_link, '', '', new_return_date, 'Standard'
        ]
        worksheet.append_row(restored_row)

        # 4. Remove archived record from Retired Sheet
        ret_ws.delete_rows(cell.row)

        restored_dict = {
            'vehicle_id': clean_vid,
            'unit_id': unit_num,
            'provider': prov,
            'make': make,
            'model': model,
            'year': year,
            'vin': vin,
            'plate': plate,
            'state': state,
            'mileage': mil,
            'return_date': new_return_date,
            'unit_type': 'Temp',
            'status': 'Active'
        }
        return True, restored_dict, ""

    except Exception as e:
        return False, {}, str(e)


def _lookup_local_vehicle_fallback(
    vehicle_id: str, raw_uid: str, db_manager: Optional[DatabaseManager] = None
) -> Optional[Dict[str, Any]]:
    """Fetches a single vehicle dict from db_manager or local SQLite cache for self-healing sync."""
    if db_manager is not None:
        df = db_manager.get_all_vehicles()
    else:
        db_file = get_app_data_directory() / "data" / "fleet_portal_cache.db"
        if not db_file.exists():
            return None
        with sqlite3.connect(db_file) as conn:
            df = pd.read_sql_query("SELECT * FROM master_vehicles", conn)

    if df.empty:
        return None
    match = df[(df['vehicle_id'] == vehicle_id) | (df['vehicle_id'].str.endswith(f"_{raw_uid}"))]
    if match.empty:
        return None
    return {str(k): v for k, v in match.iloc[0].items()}


def update_cloud_vehicle_mileage(
    vehicle_id: str, new_mileage: int, db_manager: Optional[DatabaseManager] = None
) -> Tuple[bool, str]:
    """
    Directly updates Column M (Mileage, Column 13) in FPD_Master_Sheet.
    Prevents cache refreshes from rolling back local odometer changes.
    Self-heals if unit was added while offline.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing. Please connect your Google account in the sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, _ = get_or_create_fpd_sheet(service, client)

        _, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = worksheet.get_all_values()
        target_row_idx = _find_unit_row_index(all_rows, vehicle_id)

        # Self-healing: if unit is missing in cloud sheet, insert from local cache
        if not target_row_idx:
            v_data = _lookup_local_vehicle_fallback(vehicle_id, raw_uid, db_manager=db_manager)
            if v_data is not None:
                v_data['mileage'] = int(new_mileage)
                ok, _, err = sync_unit_to_fpd_sheet(v_data)
                if ok:
                    return True, ""
                return False, f"Unit '{vehicle_id}' missing in sheet and auto-sync failed: {err}"
            return False, f"Unit '{vehicle_id}' not found in FPD_Master_Sheet."

        worksheet.update_cell(target_row_idx, 13, int(new_mileage))
        return True, ""
    except Exception as e:
        return False, str(e)


def update_cloud_return_date(vehicle_id: str, new_return_date: str) -> Tuple[bool, str]:
    """Updates the Return_Date cell for an active unit in FPD_Master_Sheet."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, _ = get_or_create_fpd_sheet(service, client)

        target_row_idx = _find_unit_row_index(worksheet.get_all_values(), vehicle_id)
        if not target_row_idx:
            return False, f"Unit {vehicle_id} not found in FPD_Master_Sheet."

        # Return_Date is Column 17 (Column Q)
        worksheet.update_cell(target_row_idx, 17, new_return_date)
        return True, ""
    except Exception as e:
        return False, str(e)


def update_cloud_compliance_docs(
    vehicle_id: str,
    registration: Optional[str] = None,
    insurance: Optional[str] = None,
    return_date: Optional[str] = None,
    db_manager: Optional[DatabaseManager] = None,
) -> Tuple[bool, str]:
    """
    Directly updates Registration (Col 15), Insurance (Col 16), and/or Return Date (Col 17)
    in FPD_Master_Sheet. If the unit is missing from the sheet (e.g. added during an expired auth session),
    it automatically self-heals by inserting the complete vehicle record from local SQLite.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing. Please connect your Google account in the sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, _ = get_or_create_fpd_sheet(service, client)

        _, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = worksheet.get_all_values()
        target_row_idx = _find_unit_row_index(all_rows, vehicle_id)

        # Self-healing: if unit was never written to Google Sheets, insert from local SQLite
        if not target_row_idx:
            v_data = _lookup_local_vehicle_fallback(vehicle_id, raw_uid, db_manager=db_manager)
            if v_data is not None:
                if registration is not None:
                    v_data['registration'] = registration
                if insurance is not None:
                    v_data['insurance'] = insurance
                if return_date is not None:
                    v_data['return_date'] = return_date
                ok, _, err = sync_unit_to_fpd_sheet(v_data)
                if ok:
                    return True, ""
                return False, f"Unit '{vehicle_id}' missing in sheet and auto-sync failed: {err}"
            return False, f"Unit '{vehicle_id}' not found in FPD_Master_Sheet or local cache."

        if registration is not None:
            worksheet.update_cell(target_row_idx, 15, str(registration))
        if insurance is not None:
            worksheet.update_cell(target_row_idx, 16, str(insurance))
        if return_date is not None:
            worksheet.update_cell(target_row_idx, 17, str(return_date))

        return True, ""
    except Exception as e:
        return False, str(e)


def ensure_subfolder(service: Any, folder_name: str, parent_folder_id: str) -> str:
    """
    Checks if a subfolder exists inside parent_folder_id.
    Creates it if missing and caches the returned folder identifier.
    """
    cache_key = (parent_folder_id, folder_name)
    if cache_key in _FOLDER_CACHE:
        return _FOLDER_CACHE[cache_key]

    query = (
        f"'{parent_folder_id}' in parents and "
        f"name = '{folder_name}' and "
        f"mimeType = 'application/vnd.google-apps.folder' and "
        f"trashed = false"
    )
    results = service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
    files = results.get('files', [])

    if files:
        folder_id = files[0]['id']
    else:
        # Auto-create the subfolder
        folder_metadata = {
            'name': folder_name,
            'mimeType': 'application/vnd.google-apps.folder',
            'parents': [parent_folder_id]
        }
        created = service.files().create(body=folder_metadata, fields='id').execute()
        folder_id = created.get('id')

    _FOLDER_CACHE[cache_key] = folder_id
    return folder_id


# =====================================================================
# --- GOOGLE SHEET PROVISIONING & ROW INSERTION FOR FPD ---
# =====================================================================

FLEET_SHEET_HEADERS = [
    "Unit_ID", "Provider", "Status", "Restrictions", "Location",
    "Camera Status", "Make", "Model", "Year", "VIN",
    "Plate", "State", "Mileage", "PAVE_Insp", "Registration",
    "Insurance", "Return_Date", "Size", "Fuel_Card_Number", "Fuel_Card_Provider"
]


def get_or_create_fpd_sheet(service: Any, client: gspread.Client) -> Tuple[gspread.Worksheet, str]:
    """
    Finds the FPD Master Spreadsheet in FPD_ROOT_FOLDER_ID or creates it
    with formatted column headers if it does not yet exist.
    Returns: (gspread.Worksheet, webViewLink)
    """
    cache_key = (FPD_ROOT_FOLDER_ID, "SPREADSHEET_MASTER")
    if cache_key in _FOLDER_CACHE:
        sheet_id = _FOLDER_CACHE[cache_key]
        spreadsheet = client.open_by_key(sheet_id)
        worksheet = spreadsheet.worksheet("MasterSheet")
        return worksheet, spreadsheet.url

    # 1. Search for existing spreadsheet file inside the FPD folder
    query = (
        f"'{FPD_ROOT_FOLDER_ID}' in parents and "
        f"name = '{FPD_SHEET_NAME}' and "
        f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
        f"trashed = false"
    )
    results = service.files().list(q=query, spaces='drive', fields='files(id, name, webViewLink)').execute()
    files = results.get('files', [])

    if files:
        sheet_id = files[0]['id']
        web_link = files[0].get('webViewLink', '')
        spreadsheet = client.open_by_key(sheet_id)
        try:
            worksheet = spreadsheet.worksheet("MasterSheet")
        except gspread.WorksheetNotFound:
            worksheet = spreadsheet.sheet1
            worksheet.update_title("MasterSheet")
        # Auto-purge legacy 'Service_Interval' column from live Google Sheet if present
        try:
            header_row = worksheet.row_values(1)
            if "Service_Interval" in header_row:
                col_to_drop = header_row.index("Service_Interval") + 1
                worksheet.delete_columns(col_to_drop)
                worksheet.update([FLEET_SHEET_HEADERS], f"A1:{chr(ord('A') + len(FLEET_SHEET_HEADERS) - 1)}1")
        except Exception as e:
            print(f"[SHEET CLEANUP NOTICE] Column purge check: {e}")
    else:
        # 2. Create brand-new Google Sheet directly inside the isolated folder
        file_metadata = {
            'name': FPD_SHEET_NAME,
            'mimeType': 'application/vnd.google-apps.spreadsheet',
            'parents': [FPD_ROOT_FOLDER_ID]
        }
        created = service.files().create(body=file_metadata, fields='id, webViewLink').execute()
        sheet_id = created.get('id')
        web_link = created.get('webViewLink', '')

        spreadsheet = client.open_by_key(sheet_id)
        worksheet = spreadsheet.sheet1
        worksheet.update_title("MasterSheet")

        # 3. Populate standard column headers
        worksheet.insert_row(FLEET_SHEET_HEADERS, index=1)

    _FOLDER_CACHE[cache_key] = sheet_id
    return worksheet, web_link


def push_unsynced_vehicles_to_cloud(db_manager) -> Tuple[int, str]:
    """
    Scans local SQLite master_vehicles against FPD_Master_Sheet.
    Automatically appends any units that exist locally but are missing in the cloud sheet.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return 0, "Authentication missing. Connect Google account in sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, _ = get_or_create_fpd_sheet(service, client)

        all_rows = worksheet.get_all_values()
        cloud_keys = set()
        for row in all_rows[1:]:
            if not row:
                continue
            r_uid = clean_id_text(row[0])
            r_prov = clean_id_text(row[1]) if len(row) >= 2 else ""
            if r_uid:
                cloud_keys.add(_unit_identity(r_uid, r_prov))

        local_df = db_manager.get_all_vehicles()
        if local_df.empty:
            return 0, ""

        pushed_count = 0
        for _, row in local_df.iterrows():
            res = resolve_unit_identifiers(
                unit_id=str(row.get('unit_id', '') or ''),
                vehicle_id=str(row.get('vehicle_id', '') or ''),
                provider=str(row.get('provider', '') or ''),
                raw_vin=str(row.get('vin', '') or ''),
            )
            ident = _unit_identity(res["vehicle_id"], res["provider"])
            if not ident[1]:
                continue

            if ident not in cloud_keys:
                unit_data = row.to_dict()
                unit_data['unit_id'] = res["unit_id"]
                unit_data['provider'] = res["provider"]
                unit_data['vehicle_id'] = res["vehicle_id"]
                ok, _, err = sync_unit_to_fpd_sheet(unit_data)
                if ok:
                    pushed_count += 1
                    cloud_keys.add(ident)
                else:
                    print(f"[AUTO-PUSH ERROR] Failed to push {res['vehicle_id']}: {err}")

        return pushed_count, ""
    except Exception as e:
        return 0, str(e)


def sync_unit_to_fpd_sheet(unit_data: Dict[Any, Any]) -> Tuple[bool, str, str]:
    """
    Upserts a unit record in the FPD Master Google Sheet (overwrites existing row
    in place instead of appending duplicates). Creates the sheet and headers if missing.
    Returns: (success: bool, web_sheet_link: str, error_message: str)
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "", "Authentication missing. Please connect your Google account in the sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, sheet_url = get_or_create_fpd_sheet(service, client)
        resolved = resolve_unit_identifiers(
            unit_id=str(unit_data.get('unit_id', '') or ''),
            vehicle_id=str(unit_data.get('vehicle_id', '') or ''),
            unit_number=str(unit_data.get('unit_number', '') or ''),
            provider=str(unit_data.get('provider', '') or ''),
            raw_vin=str(unit_data.get('vin', '') or ''),
        )
        display_unit_id = resolved["unit_id"]
        canonical_prov = resolved["provider"]
        raw_mil = str(unit_data.get('mileage', 0) or 0).replace(',', '').split('.')[0].strip()
        mil_val = int(raw_mil) if raw_mil.isdigit() else 0

        card_num = clean_id_text(unit_data.get('fuel_card_number', ''))
        card_prov = clean_id_text(unit_data.get('fuel_card_provider', ''))

        # Build row aligned with FLEET_SHEET_HEADERS (A:T)
        row = [
            display_unit_id,
            canonical_prov,
            str(unit_data.get('status', 'Active')),
            str(unit_data.get('restrictions', 'Clear')),
            str(unit_data.get('location', 'WNC4')),
            str(unit_data.get('camera_status', 'No')),
            str(unit_data.get('make', '')),
            str(unit_data.get('model', '')),
            str(unit_data.get('year', '')),
            str(unit_data.get('vin', '')),
            str(unit_data.get('plate', '')),
            str(unit_data.get('state', '')),
            mil_val,
            str(unit_data.get('pave_insp', '')),
            str(unit_data.get('registration', '')),
            str(unit_data.get('insurance', '')),
            str(unit_data.get('return_date', '')),
            str(unit_data.get('size', 'L')),
            card_num,
            card_prov,
        ]

        _ensure_fuel_card_headers(worksheet)
        all_rows = worksheet.get_all_values()
        existing_idx = _find_unit_row_index(all_rows, resolved["vehicle_id"], canonical_prov)
        if existing_idx:
            old_row = all_rows[existing_idx - 1]
            if not row[18] and len(old_row) > 18:
                row[18] = old_row[18]
            if not row[19] and len(old_row) > 19:
                row[19] = old_row[19]
            worksheet.batch_update([{"range": f"A{existing_idx}:T{existing_idx}", "values": [row]}])
        else:
            worksheet.append_row(row)
        return True, sheet_url, ""

    except Exception as err:
        return False, "", str(err)


def sync_service_log_to_cloud(service_data: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Appends a commercial or in-house maintenance/inspection record to FPD_Service_Log
    inside FPD_ROOT_FOLDER_ID so service telemetry persists across workstations.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        sheet_name = "FPD_Service_Log"
        query = (
            f"name = '{sheet_name}' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id)').execute()
        files = res.get('files', [])

        headers = [
            "Vehicle_ID", "VIN", "Date", "Service_Type", "Mileage", "Vendor",
            "Location", "Invoice_Num", "Cost", "Payment_Route", "Tire_Count",
            "Tire_Positions", "Tread_DF", "Tread_PF", "Tread_DR", "Tread_PR",
            "Brake_Front_MM", "Brake_Front_Pct", "Brake_Rear_MM", "Brake_Rear_Pct",
            "Rotor_Condition", "Notes"
        ]

        if files:
            ws = client.open_by_key(files[0]['id']).sheet1
            if not ws.row_values(1):
                ws.append_row(headers)
        else:
            meta = {
                'name': sheet_name,
                'mimeType': 'application/vnd.google-apps.spreadsheet',
                'parents': [FPD_ROOT_FOLDER_ID]
            }
            created = service.files().create(body=meta, fields='id').execute()
            ws = client.open_by_key(created['id']).sheet1
            ws.append_row(headers)

        raw_vid = str(service_data.get('vehicle_id', '') or '').strip()
        canon_vid = resolve_unit_identifiers(vehicle_id=raw_vid)["vehicle_id"] or raw_vid

        row = [
            canon_vid,
            str(service_data.get('vin', '')),
            str(service_data.get('date', '')),
            str(service_data.get('service_type', '')),
            int(service_data.get('mileage', 0) or 0),
            str(service_data.get('vendor', '')),
            str(service_data.get('location', 'On Yard')),
            str(service_data.get('invoice_num', '')),
            float(service_data.get('cost', 0.0) or 0.0),
            str(service_data.get('payment_route', 'Provider')),
            int(service_data.get('tire_count', 0) or 0),
            str(service_data.get('tire_positions', '')),
            int(service_data.get('tread_df', 0) or 0),
            int(service_data.get('tread_pf', 0) or 0),
            int(service_data.get('tread_dr', 0) or 0),
            int(service_data.get('tread_pr', 0) or 0),
            int(service_data.get('brake_front_mm', 0) or 0),
            int(service_data.get('brake_front_pct', 0) or 0),
            int(service_data.get('brake_rear_mm', 0) or 0),
            int(service_data.get('brake_rear_pct', 0) or 0),
            str(service_data.get('rotor_condition', 'Good')),
            str(service_data.get('notes', ''))
        ]
        ws.append_row(row)
        return True, ""
    except Exception as err:
        return False, str(err)


def sync_fuel_card_log_to_cloud(log_data: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Appends a timestamped fuel card assignment, damage, loss, or recovery record
    to FPD_Fuel_Card_Log inside FPD_ROOT_FOLDER_ID.
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        sheet_name = "FPD_Fuel_Card_Log"
        query = (
            f"name = '{sheet_name}' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id)').execute()
        files = res.get('files', [])

        headers = [
            "Timestamp", "Vehicle_ID", "Action_Type",
            "Old_Card_Number", "New_Card_Number", "Card_Provider", "Notes"
        ]

        if files:
            ws = client.open_by_key(files[0]['id']).sheet1
            if not ws.row_values(1):
                ws.append_row(headers)
        else:
            meta = {
                'name': sheet_name,
                'mimeType': 'application/vnd.google-apps.spreadsheet',
                'parents': [FPD_ROOT_FOLDER_ID]
            }
            created = service.files().create(body=meta, fields='id').execute()
            ws = client.open_by_key(created['id']).sheet1
            ws.append_row(headers)

        row = [
            str(log_data.get('timestamp', '')),
            str(log_data.get('vehicle_id', '')),
            str(log_data.get('action_type', '')),
            str(log_data.get('old_card_number', '')),
            str(log_data.get('fuel_card_number', '')),
            str(log_data.get('fuel_card_provider', '')),
            str(log_data.get('notes', ''))
        ]
        ws.append_row(row)
        return True, ""
    except Exception as err:
        return False, str(err)


def _pull_sheet_records_by_name(sheet_name: str) -> Tuple[bool, list, str]:
    """Fetches all row dictionaries from a named Google Sheet inside FPD_ROOT_FOLDER_ID."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, [], "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        query = (
            f"name = '{sheet_name}' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id)').execute()
        files = res.get('files', [])
        if not files:
            return True, [], ""

        ws = client.open_by_key(files[0]['id']).sheet1
        records = ws.get_all_records()
        return True, records, ""
    except Exception as err:
        return False, [], str(err)


def pull_fpd_service_log() -> Tuple[bool, list, str]:
    """Downstream sync: Pulls all service and inspection records from FPD_Service_Log."""
    return _pull_sheet_records_by_name("FPD_Service_Log")


def pull_fpd_fuel_card_log() -> Tuple[bool, list, str]:
    """Downstream sync: Pulls all fuel card incident/assignment records from FPD_Fuel_Card_Log."""
    return _pull_sheet_records_by_name("FPD_Fuel_Card_Log")


def sync_audit_log_to_cloud(audit_data: Dict[str, Any]) -> Tuple[bool, str]:
    """Appends an immutable Old -> New audit record to FPD_Audit_Log in FPD_ROOT_FOLDER_ID."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        sheet_name = "FPD_Audit_Log"
        query = (
            f"name = '{sheet_name}' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id)').execute()
        files = res.get('files', [])

        headers = [
            "Timestamp", "Actor", "Machine_ID", "Vehicle_ID", "Target_Label",
            "Action_Type", "Field_Name", "Old_Value", "New_Value"
        ]

        if files:
            ws = client.open_by_key(files[0]['id']).sheet1
            if not ws.row_values(1):
                ws.append_row(headers)
        else:
            meta = {
                'name': sheet_name,
                'mimeType': 'application/vnd.google-apps.spreadsheet',
                'parents': [FPD_ROOT_FOLDER_ID]
            }
            created = service.files().create(body=meta, fields='id').execute()
            ws = client.open_by_key(created['id']).sheet1
            ws.append_row(headers)

        row = [
            str(audit_data.get('timestamp', '')),
            str(audit_data.get('actor', '')),
            str(audit_data.get('machine_id', '')),
            str(audit_data.get('vehicle_id', '')),
            str(audit_data.get('target_label', '')),
            str(audit_data.get('action_type', 'UPDATE')),
            str(audit_data.get('field_name', '')),
            str(audit_data.get('old_value', '')),
            str(audit_data.get('new_value', ''))
        ]
        ws.append_row(row)
        return True, ""
    except Exception as err:
        return False, str(err)


def pull_fpd_audit_log() -> Tuple[bool, list, str]:
    """Downstream sync: Pulls all audit log rows from FPD_Audit_Log."""
    return _pull_sheet_records_by_name("FPD_Audit_Log")


def sync_parts_usage_to_cloud(usage_data: Dict[str, Any]) -> Tuple[bool, str]:
    """Appends an internal inventory deduction record to FPD_Parts_Usage_Log in FPD_ROOT_FOLDER_ID."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        sheet_name = "FPD_Parts_Usage_Log"
        query = (
            f"name = '{sheet_name}' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id)').execute()
        files = res.get('files', [])

        headers = [
            "Timestamp", "Date", "Vehicle_ID", "Item_Name", "Qty_Used",
            "Unit_Cost", "Total_Cost", "Source_Type", "Invoice_Num", "Notes"
        ]

        if files:
            ws = client.open_by_key(files[0]['id']).sheet1
            if not ws.row_values(1):
                ws.append_row(headers)
        else:
            meta = {
                'name': sheet_name,
                'mimeType': 'application/vnd.google-apps.spreadsheet',
                'parents': [FPD_ROOT_FOLDER_ID]
            }
            created = service.files().create(body=meta, fields='id').execute()
            ws = client.open_by_key(created['id']).sheet1
            ws.append_row(headers)

        raw_vid = str(usage_data.get('vehicle_id', '') or '').strip()
        canon_vid = (resolve_unit_identifiers(vehicle_id=raw_vid)["vehicle_id"] or raw_vid) if raw_vid else ""

        row = [
            str(usage_data.get('timestamp', '')),
            str(usage_data.get('date', '')),
            canon_vid,
            str(usage_data.get('item_name', '')),
            int(usage_data.get('qty_used', 0) or 0),
            float(usage_data.get('unit_cost', 0.0) or 0.0),
            float(usage_data.get('total_cost', 0.0) or 0.0),
            str(usage_data.get('source_type', 'Service Deduction')),
            str(usage_data.get('invoice_num', '')),
            str(usage_data.get('notes', '')),
        ]
        ws.append_row(row)
        return True, ""
    except Exception as err:
        return False, str(err)


def pull_fpd_parts_usage_log() -> Tuple[bool, list, str]:
    """Downstream sync: Pulls all parts consumption rows from FPD_Parts_Usage_Log."""
    return _pull_sheet_records_by_name("FPD_Parts_Usage_Log")


def _clean_sheet_str(val: Any) -> str:
    if val is None or (isinstance(val, float) and val != val):
        return ""
    s = str(val).strip()
    return "" if s.lower() == "nan" else s


def sync_inventory_item_to_cloud(item_data: Dict[str, Any]) -> Tuple[bool, str]:
    """Upserts a single inventory SKU row in FPD_Inventory inside FPD_ROOT_FOLDER_ID."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    item_name = _clean_sheet_str(item_data.get("item_name"))
    old_name = _clean_sheet_str(item_data.get("old_item_name"))
    if not item_name:
        return False, "Item name missing."

    try:
        service = build("drive", "v3", credentials=creds)
        sheet_name = "FPD_Inventory"
        query = (
            f"name = '{sheet_name}' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces="drive", fields="files(id)").execute()
        files = res.get("files", [])

        headers = [
            "Item_Name", "Category", "Quantity", "Unit_Cost",
            "Min_Threshold", "Reorder_Link", "Notes", "Updated_At"
        ]

        if files:
            ws = client.open_by_key(files[0]["id"]).sheet1
            if not ws.row_values(1):
                ws.append_row(headers)
        else:
            meta = {
                "name": sheet_name,
                "mimeType": "application/vnd.google-apps.spreadsheet",
                "parents": [FPD_ROOT_FOLDER_ID],
            }
            created = service.files().create(body=meta, fields="id").execute()
            ws = client.open_by_key(created["id"]).sheet1
            ws.append_row(headers)

        row_vals = [
            item_name,
            _clean_sheet_str(item_data.get("category")) or "General",
            int(float(item_data.get("quantity", 0) or 0)),
            round(float(item_data.get("unit_cost", 0.0) or 0.0), 2),
            int(float(item_data.get("min_threshold", 2) or 2)),
            _clean_sheet_str(item_data.get("reorder_link")),
            _clean_sheet_str(item_data.get("notes")),
            _clean_sheet_str(item_data.get("updated_at")),
        ]

        all_rows = ws.get_all_values()
        targets = [t.lower() for t in (old_name, item_name) if t]
        for r_idx in range(2, len(all_rows) + 1):
            row = all_rows[r_idx - 1]
            if row and str(row[0]).strip().lower() in targets:
                ws.batch_update([{"range": f"A{r_idx}:H{r_idx}", "values": [row_vals]}])
                return True, ""

        ws.append_row(row_vals)
        return True, ""
    except Exception as err:
        return False, str(err)


def delete_inventory_item_from_cloud(item_name: str) -> Tuple[bool, str]:
    """Deletes matching SKU row(s) from FPD_Inventory inside FPD_ROOT_FOLDER_ID."""
    clean_target = _clean_sheet_str(item_name).lower()
    if not clean_target:
        return True, ""

    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build("drive", "v3", credentials=creds)
        query = (
            f"name = 'FPD_Inventory' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces="drive", fields="files(id)").execute()
        files = res.get("files", [])
        if not files:
            return True, ""

        ws = client.open_by_key(files[0]["id"]).sheet1
        all_rows = ws.get_all_values()
        for r_idx in range(len(all_rows), 1, -1):
            row = all_rows[r_idx - 1]
            if row and str(row[0]).strip().lower() == clean_target:
                ws.delete_rows(r_idx)
        return True, ""
    except Exception as err:
        return False, str(err)


def pull_fpd_inventory() -> Tuple[bool, list, str]:
    """Downstream sync: Pulls authoritative SKU rows from FPD_Inventory."""
    return _pull_sheet_records_by_name("FPD_Inventory")


def update_cloud_vehicle_field(vehicle_id: str, field_name: str, new_value: Any) -> Tuple[bool, str]:
    """Updates a single field cell for vehicle_id in MasterSheet (used by Admin Revert)."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        ws, _ = get_or_create_fpd_sheet(service, client)
        headers = ws.row_values(1)
        if not headers:
            return False, f"{FPD_SHEET_NAME} has no header row."

        norm_headers = [h.strip().lower().replace(" ", "_") for h in headers]
        target_norm = field_name.strip().lower().replace(" ", "_")
        if target_norm not in norm_headers:
            return False, f"Column '{field_name}' not found in {FPD_SHEET_NAME}."

        target_col = norm_headers.index(target_norm) + 1
        all_rows = ws.get_all_values()
        r_idx = _find_unit_row_index(all_rows, vehicle_id)
        if r_idx:
            ws.update_cell(r_idx, target_col, "" if new_value is None else str(new_value))
            return True, ""

        return False, f"Vehicle '{vehicle_id}' not found in {FPD_SHEET_NAME}."
    except Exception as err:
        return False, str(err)


def delete_unit_from_fpd_sheet(vehicle_id: str) -> Tuple[bool, str]:
    """Deletes a mistakenly added unit row from MasterSheet (used when reverting ADD_UNIT)."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    try:
        service = build('drive', 'v3', credentials=creds)
        ws, _ = get_or_create_fpd_sheet(service, client)
        all_rows = ws.get_all_values()
        r_idx = _find_unit_row_index(all_rows, vehicle_id)
        if r_idx:
            ws.delete_rows(r_idx)
            return True, ""

        return False, f"Vehicle '{vehicle_id}' not found in {FPD_SHEET_NAME}."
    except Exception as err:
        return False, str(err)


def delete_service_log_from_cloud(vehicle_id: str, svc_summary: str) -> Tuple[bool, str]:
    """Deletes the matching row from FPD_Service_Log in Drive (used when reverting SERVICE_LOG)."""
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "Authentication missing."

    parts = [p.strip() for p in svc_summary.split("|")]
    svc_type = parts[0] if len(parts) >= 1 else ""
    vendor_val = parts[2] if len(parts) >= 3 else ""

    try:
        service = build('drive', 'v3', credentials=creds)
        query = (
            f"name = 'FPD_Service_Log' and "
            f"'{FPD_ROOT_FOLDER_ID}' in parents and "
            f"mimeType = 'application/vnd.google-apps.spreadsheet' and "
            f"trashed = false"
        )
        res = service.files().list(q=query, spaces='drive', fields='files(id)').execute()
        files = res.get('files', [])
        if not files:
            return False, "FPD_Service_Log not found in Drive."

        ws = client.open_by_key(files[0]['id']).sheet1
        all_rows = ws.get_all_values()
        target_vid = (resolve_unit_identifiers(vehicle_id=vehicle_id)["vehicle_id"] or vehicle_id).lower()
        for r_idx in range(len(all_rows), 1, -1):
            row = all_rows[r_idx - 1]
            if len(row) >= 6:
                r_vid = (resolve_unit_identifiers(vehicle_id=str(row[0]).strip())["vehicle_id"] or str(row[0]).strip()).lower()
                r_type = str(row[3]).strip()
                r_vend = str(row[5]).strip()
                if r_vid == target_vid and r_type == svc_type and (not vendor_val or r_vend == vendor_val):
                    ws.delete_rows(r_idx)
                    return True, ""

        return False, f"Matching service row for '{vehicle_id}' not found in FPD_Service_Log."
    except Exception as err:
        return False, str(err)


def upload_file_to_drive_sync(
    local_filepath: str,
    drive_filename: str,
    subfolder_name: Optional[str] = None
) -> Tuple[bool, str, str]:
    """
    Synchronously uploads a local file into an isolated subfolder inside FPD_ROOT_FOLDER_ID.
    Automatically provisions the subfolder if it does not already exist.
    """
    if not os.path.exists(local_filepath):
        return False, "", f"Local file not found: {local_filepath}"

    if STRICT_FOLDER_LOCK and not FPD_ROOT_FOLDER_ID:
        return False, "", "Safety Guard: FPD_ROOT_FOLDER_ID is empty in config.py."

    creds = get_gcp_credentials(interactive=False)
    if not creds:
        return False, "", "Authentication missing. Please connect your Google account in the sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)

        # Route to auto-provisioned subfolder or root FPD
        if subfolder_name:
            target_parent_id = ensure_subfolder(service, subfolder_name, FPD_ROOT_FOLDER_ID)
        else:
            target_parent_id = FPD_ROOT_FOLDER_ID

        ext = Path(local_filepath).suffix.lower()
        mime = 'application/pdf' if ext == '.pdf' else 'application/octet-stream'
        media = MediaFileUpload(local_filepath, mimetype=mime, resumable=True)

        # Check if file with exact name already exists in target folder
        query_file = (
            f"name = '{drive_filename}' and "
            f"'{target_parent_id}' in parents and "
            f"trashed = false"
        )
        res_file = service.files().list(q=query_file, spaces='drive', fields='files(id, webViewLink)').execute()
        existing_files = res_file.get('files', [])

        if existing_files:
            # Overwrite existing file in-place on Google Drive
            file_id = existing_files[0]['id']
            file = service.files().update(
                fileId=file_id,
                media_body=media,
                fields='id, webViewLink'
            ).execute()
        else:
            # Create new file if it does not exist yet
            file_metadata = {
                'name': drive_filename,
                'parents': [target_parent_id]
            }
            file = service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id, webViewLink'
            ).execute()

        return True, file.get('webViewLink', ''), ""

    except Exception as err:
        return False, "", str(err)


def upload_unit_file_to_drive_sync(
    local_filepath: str,
    drive_filename: str,
    vehicle_id: str,
    sub_category: Optional[str] = "Compliance"
) -> Tuple[bool, str, str]:
    """
    Uploads a document directly into an isolated unit-specific category subfolder:
    FPD_ROOT / Unit Records / <vehicle_id> / <sub_category> / <drive_filename>
    Example sub_categories: 'Compliance', 'Invoices', 'PAVE'
    """
    if not os.path.exists(local_filepath):
        return False, "", f"Local file not found: {local_filepath}"

    creds = get_gcp_credentials(interactive=False)
    if not creds:
        return False, "", "Authentication missing. Please connect your Google account in the sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)

        # 1. Master "Unit Records" directory
        units_root_id = ensure_subfolder(service, "Unit Records", FPD_ROOT_FOLDER_ID)

        # 2. Individual vehicle folder (e.g., "amzn_DV1")
        unit_folder_id = ensure_subfolder(service, vehicle_id, units_root_id)

        # 3. Recursive directory nesting (Unit Records -> <vehicle_id> -> Service -> InHouse / ShopRepairs)
        target_parent_id = unit_folder_id
        if sub_category:
            clean_sub = sub_category.strip("/").replace("\\", "/")
            for folder_part in clean_sub.split("/"):
                folder_name = folder_part.strip()
                if folder_name:
                    target_parent_id = ensure_subfolder(service, folder_name, target_parent_id)

        ext = Path(local_filepath).suffix.lower()
        mime = 'application/pdf' if ext == '.pdf' else 'application/octet-stream'
        media = MediaFileUpload(local_filepath, mimetype=mime, resumable=True)

        query_file = (
            f"name = '{drive_filename}' and "
            f"'{target_parent_id}' in parents and "
            f"trashed = false"
        )
        res_file = service.files().list(q=query_file, spaces='drive', fields='files(id, webViewLink)').execute()
        existing_files = res_file.get('files', [])

        if existing_files:
            file_id = existing_files[0]['id']
            file = service.files().update(
                fileId=file_id,
                media_body=media,
                fields='id, webViewLink'
            ).execute()
        else:
            file_metadata = {
                'name': drive_filename,
                'parents': [target_parent_id]
            }
            file = service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id, webViewLink'
            ).execute()

        return True, file.get('webViewLink', ''), ""

    except Exception as err:
        return False, "", str(err)


class AuthWorker(QThread):
    auth_finished = Signal(bool, str)

    def run(self) -> None:
        if not os.path.exists(CREDENTIALS_PATH):
            self.auth_finished.emit(False, f"Missing credentials.json at project root ({CREDENTIALS_PATH.name}).")
            return
        try:
            creds = get_gcp_credentials(interactive=True)
            if creds and creds.valid:
                if os.path.exists(TOKEN_PATH) and os.path.getsize(TOKEN_PATH) > 0:
                    self.auth_finished.emit(True, f"Successfully authenticated! Fresh token.json written ({os.path.getsize(TOKEN_PATH)} bytes).")
                else:
                    self.auth_finished.emit(False, "OAuth completed, but token.json file could not be written to disk.")
            else:
                self.auth_finished.emit(False, "Authentication was cancelled, revoked, or failed to validate.")
        except Exception as err:
            self.auth_finished.emit(False, f"Sign-in error: {str(err)}")


class DriveUploadWorker(QThread):
    upload_started = Signal(str)
    upload_finished = Signal(bool, str, str)

    def __init__(self, local_path: str, filename: str, subfolder_name: Optional[str] = None):
        super().__init__()
        self.local_path = local_path
        self.filename = filename
        self.subfolder_name = subfolder_name

    def run(self) -> None:
        self.upload_started.emit(self.filename)
        success, link, err = upload_file_to_drive_sync(self.local_path, self.filename, self.subfolder_name)
        if success:
            self.upload_finished.emit(True, self.filename, link)
        else:
            self.upload_finished.emit(False, self.filename, err)


class UpdateCheckWorker(QThread):
    """Pings GitHub API to compare current client build against remote releases."""
    update_available = Signal(str, str, str)  # latest_ver, changelog, download_url
    check_finished = Signal(bool, str)

    def run(self) -> None:
        try:
            req = urllib.request.Request(
                GITHUB_LATEST_RELEASE_URL,
                headers={"User-Agent": "FleetPortalDesktop-Updater"}
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                if response.status != 200:
                    self.check_finished.emit(False, f"HTTP Error {response.status}")
                    return
                data = json.loads(response.read().decode())

            remote_tag = data.get("tag_name", "").lstrip("v")
            body = data.get("body", "No changelog provided.")
            assets = data.get("assets", [])

            # Identify platform binary asset (e.g., .exe or .zip)
            download_url = ""
            for asset in assets:
                name = asset.get("name", "").lower()
                if name.endswith(".exe") or name.endswith(".zip"):
                    download_url = asset.get("browser_download_url", "")
                    break

            if version.parse(remote_tag) > version.parse(APP_VERSION):
                self.update_available.emit(remote_tag, body, download_url)
                self.check_finished.emit(True, f"New version {remote_tag} found.")
            else:
                self.check_finished.emit(True, "Application up to date.")

        except Exception as err:
            self.check_finished.emit(False, f"Update check failed: {str(err)}")


class SyncWorker(QThread):
    sync_finished = Signal(bool, str)
    vehicles_loaded = Signal(int)

    def __init__(
        self,
        db_manager: DatabaseManager,
        pre_sync_hook: Optional[Callable[[Path, str], Tuple[bool, str]]] = None,
    ):
        super().__init__()
        self.db = db_manager
        self.pre_sync_hook = pre_sync_hook

    def run(self) -> None:
        """Actively reconciles local SQLite cache with Google Sheets on application startup."""
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.sync_finished.emit(False, "Session Expired (Click to Connect)")
            return

        try:
            # 1. Push any offline-created local vehicles upstream first
            push_unsynced_vehicles_to_cloud(self.db)

            # 1b. Flush any pending offline fuel card, mileage, audit, or inventory updates upstream
            for m in self.db.get_pending_mutations():
                m_id = m['id']
                a_type = m['action_type']
                payload = json.loads(m['payload_json'])
                if a_type == "UPDATE_FUEL_CARD":
                    ok, _ = update_cloud_fuel_card(
                        payload.get('vehicle_id', ''),
                        payload.get('fuel_card_number', ''),
                        payload.get('fuel_card_provider', '')
                    )
                    if ok:
                        self.db.mark_mutation_synced(m_id)
                elif a_type == "UPDATE_MILEAGE":
                    ok, _ = update_cloud_vehicle_mileage(
                        payload.get('vehicle_id', ''),
                        payload.get('mileage', 0),
                        db_manager=self.db,
                    )
                    if ok:
                        self.db.mark_mutation_synced(m_id)
                elif a_type == "AUDIT_LOG":
                    ok, _ = sync_audit_log_to_cloud(payload)
                    if ok:
                        self.db.mark_mutation_synced(m_id)
                elif a_type == "LOG_PARTS_USAGE":
                    ok, _ = sync_parts_usage_to_cloud(payload)
                    if ok:
                        self.db.mark_mutation_synced(m_id)
                elif a_type == "SYNC_INVENTORY":
                    ok, _ = sync_inventory_item_to_cloud(payload)
                    if ok:
                        self.db.mark_mutation_synced(m_id)
                elif a_type == "DELETE_INVENTORY":
                    ok, _ = delete_inventory_item_from_cloud(payload.get("item_name", ""))
                    if ok:
                        self.db.mark_mutation_synced(m_id)

            # 2. Pull authoritative cloud fleet
            success, cloud_df, err = pull_fpd_master_sheet()
            if success:
                if self.pre_sync_hook:
                    bak_ok, bak_msg = self.pre_sync_hook(self.db.db_path, "startup")
                    if bak_ok:
                        print(f"[STARTUP BACKUP] {bak_msg}")
                    else:
                        print(f"[STARTUP BACKUP WARNING] {bak_msg}")

                if not cloud_df.empty:
                    self.db.replace_all_vehicles(cloud_df)
                    self.vehicles_loaded.emit(len(cloud_df))

                # 3. Hydrate missing service, fuel card, audit, parts usage, and inventory records
                svc_ok, svc_records, svc_err = pull_fpd_service_log()
                if svc_ok and svc_records:
                    added_svc = self.db.hydrate_service_logs_from_cloud(svc_records)
                    if added_svc:
                        print(f"[STARTUP SYNC] Hydrated {added_svc} service record(s) from FPD_Service_Log.")
                elif not svc_ok:
                    print(f"[STARTUP SYNC WARNING] Service log pull skipped: {svc_err}")

                card_ok, card_records, card_err = pull_fpd_fuel_card_log()
                if card_ok and card_records:
                    added_cards = self.db.hydrate_fuel_card_history_from_cloud(card_records)
                    if added_cards:
                        print(f"[STARTUP SYNC] Hydrated {added_cards} fuel card log(s) from FPD_Fuel_Card_Log.")
                elif not card_ok:
                    print(f"[STARTUP SYNC WARNING] Fuel card log pull skipped: {card_err}")

                aud_ok, aud_records, aud_err = pull_fpd_audit_log()
                if aud_ok and aud_records:
                    added_aud = self.db.hydrate_audit_logs_from_cloud(aud_records)
                    if added_aud:
                        print(f"[STARTUP SYNC] Hydrated {added_aud} audit record(s) from FPD_Audit_Log.")
                elif not aud_ok:
                    print(f"[STARTUP SYNC WARNING] Audit log pull skipped: {aud_err}")

                parts_ok, parts_records, parts_err = pull_fpd_parts_usage_log()
                if parts_ok and parts_records:
                    added_parts = self.db.hydrate_parts_usage_logs_from_cloud(parts_records)
                    if added_parts:
                        print(f"[STARTUP SYNC] Hydrated {added_parts} parts usage record(s) from FPD_Parts_Usage_Log.")
                elif not parts_ok:
                    print(f"[STARTUP SYNC WARNING] Parts usage log pull skipped: {parts_err}")

                inv_ok, inv_records, inv_err = pull_fpd_inventory()
                if inv_ok:
                    if not inv_records and self.db.get_meta("inventory_cloud_seeded", "") != "1":
                        local_inv = self.db.get_inventory()
                        if not local_inv.empty:
                            seeded = 0
                            for _, r in local_inv.iterrows():
                                ok_seed, _ = sync_inventory_item_to_cloud(r.to_dict())
                                if ok_seed:
                                    seeded += 1
                            if seeded:
                                self.db.set_meta("inventory_cloud_seeded", "1")
                                print(f"[STARTUP SYNC] Seeded {seeded} SKU(s) into FPD_Inventory.")
                    else:
                        if inv_records:
                            self.db.set_meta("inventory_cloud_seeded", "1")
                        added_inv, updated_inv, removed_inv = self.db.hydrate_inventory_from_cloud(inv_records)
                        if added_inv or updated_inv or removed_inv:
                            print(
                                f"[STARTUP SYNC] FPD_Inventory synced "
                                f"(+{added_inv} new, ~{updated_inv} updated, -{removed_inv} removed)."
                            )
                else:
                    print(f"[STARTUP SYNC WARNING] Inventory pull skipped: {inv_err}")

                self.sync_finished.emit(True, "Cloud Sync: Up to Date")
            else:
                print(f"[STARTUP SYNC WARNING] Could not pull cloud master: {err}")
                self.sync_finished.emit(True, "Local Cache Active (Cloud Pull Failed)")
        except Exception as e:
            print(f"[STARTUP SYNC ERROR] {e}")
            self.sync_finished.emit(False, f"Sync error: {e}")


class PushWorker(QThread):
    push_finished = Signal(bool, str)

    def __init__(self, db_manager: DatabaseManager):
        super().__init__()
        self.db = db_manager

    def run(self) -> None:
        """Executes upstream cloud reconciliation and processes pending mutations."""
        creds = get_gcp_credentials(interactive=False)
        if not creds or not creds.valid:
            self.push_finished.emit(False, "Google Cloud disconnected. Changes queued locally.")
            return

        try:
            # 1. Push any offline-created vehicles missing from FPD_Master_Sheet
            pushed_count, err = push_unsynced_vehicles_to_cloud(self.db)
            if err:
                self.push_finished.emit(False, f"Push warning: {err}")
                return

            # 2. Process pending mutations from sync_queue
            mutations = self.db.get_pending_mutations()
            for m in mutations:
                m_id = m['id']
                a_type = m['action_type']
                payload = json.loads(m['payload_json'])

                ok = False
                if a_type == "UPDATE_MILEAGE":
                    ok, _ = update_cloud_vehicle_mileage(
                        payload.get('vehicle_id', ''),
                        payload.get('mileage', 0),
                        db_manager=self.db,
                    )
                elif a_type == "ADD_UNIT":
                    ok, _, _ = sync_unit_to_fpd_sheet(payload)
                elif a_type == "LOG_SERVICE":
                    ok, _ = sync_service_log_to_cloud(payload)
                elif a_type == "UPDATE_FUEL_CARD":
                    ok_card, _ = update_cloud_fuel_card(
                        payload.get('vehicle_id', ''),
                        payload.get('fuel_card_number', ''),
                        payload.get('fuel_card_provider', '')
                    )
                    ok_log, _ = sync_fuel_card_log_to_cloud(payload)
                    ok = ok_card and ok_log
                elif a_type == "AUDIT_LOG":
                    ok, _ = sync_audit_log_to_cloud(payload)
                elif a_type == "LOG_PARTS_USAGE":
                    ok, _ = sync_parts_usage_to_cloud(payload)
                elif a_type == "SYNC_INVENTORY":
                    ok, _ = sync_inventory_item_to_cloud(payload)
                elif a_type == "DELETE_INVENTORY":
                    ok, _ = delete_inventory_item_from_cloud(payload.get("item_name", ""))
                else:
                    ok = True

                if ok:
                    self.db.mark_mutation_synced(m_id)

            status_msg = "Cloud Sync: Up to Date"
            if pushed_count > 0:
                status_msg = f"Auto-synced {pushed_count} offline unit(s) to Google Sheets."
            self.push_finished.emit(True, status_msg)

        except Exception as err:
            self.push_finished.emit(False, f"Sync error: {str(err)}")