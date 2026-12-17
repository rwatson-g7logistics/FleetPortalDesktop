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
    Safely decomposes Vehicle_ID into (canonical_provider, unit_id).
    Prevents truncation on multi-word providers (e.g. 'u_haul_1' -> 'U-Haul', '1').
    """
    if '_' not in vehicle_id:
        return 'Fleet', vehicle_id

    prov_tag, unit_id = vehicle_id.rsplit('_', 1)
    canonical_map = {
        'u_haul': 'U-Haul',
        'merchants': 'Merchants',
        'amzn': 'AMZN',
        'kingbee': 'Kingbee',
        'budget': 'Budget',
        'enterprise': 'Enterprise',
        'lmr': 'LMR',
        'hertz': 'Hertz',
    }
    clean_tag = prov_tag.lower().strip()
    provider = canonical_map.get(clean_tag, prov_tag.replace('_', '-').title())
    return provider, unit_id


def build_vehicle_id(provider: str, unit_id: str) -> str:
    """Builds compound Vehicle_ID slug from provider and unit number."""
    clean_prov = provider.lower().replace(' ', '_').replace('-', '_')
    clean_unit = str(unit_id).lstrip('0') or str(unit_id)
    return f"{clean_prov}_{clean_unit}"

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

        prov_hint, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = worksheet.get_all_values()
        target_row_idx = None

        for idx, row in enumerate(all_rows[1:], start=2):
            if len(row) >= 2:
                row_uid = str(row[0]).strip()
                row_prov = str(row[1]).strip()
                if (row_uid == raw_uid and (not prov_hint or row_prov.lower() == prov_hint.lower())) or row_uid == vehicle_id:
                    target_row_idx = idx
                    break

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

        column_map = {
            'Unit_ID': 'vehicle_id',
            'Unit ID': 'vehicle_id',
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
            'Size': 'size'
        }
        df = df.rename(columns=column_map)
        if 'vehicle_id' in df.columns and 'provider' in df.columns:
            df['unit_id'] = df['vehicle_id'].astype(str)
            df['vehicle_id'] = df.apply(
                lambda r: f"{str(r['provider']).lower().replace(' ', '_').replace('-', '_')}_{str(r['unit_id'])}"
                if '_' not in str(r['vehicle_id']) else str(r['vehicle_id']),
                axis=1
            )
        # Normalize Fuel Card columns during cloud pull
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
                # Strip accidental multi-line browser copy-paste artifacts from single-line fields
                single_line_cols = (
                    "unit_id", "provider", "status", "restrictions", "location",
                    "camera_status", "make", "model", "year", "vin", "plate", "state", "size"
                )
                for col in single_line_cols:
                    if col in df.columns:
                        df[col] = (
                            df[col]
                            .fillna("")
                            .astype(str)
                            .apply(lambda v: next((ln.strip() for ln in v.splitlines() if ln.strip()), ""))
                        )
                if "vin" in df.columns:
                    df["vin"] = df["vin"].str.replace(r"[^A-Za-z0-9]", "", regex=True).str.upper()
                if "plate" in df.columns:
                    df["plate"] = df["plate"].str.replace(r"[^A-Za-z0-9-]", "", regex=True).str.upper()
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
        target_row_idx = None
        row_values = []

        for idx, row in enumerate(all_rows[1:], start=2):
            if len(row) >= 2:
                row_uid = str(row[0]).strip()
                row_prov = str(row[1]).strip()
                if (row_uid == raw_uid and (not prov_hint or row_prov.lower() == prov_hint.lower())) or row_uid == unit_id:
                    target_row_idx = idx
                    row_values = row
                    break

        if not target_row_idx:
            cell = master_ws.find(raw_uid)
            if cell:
                target_row_idx = cell.row
                row_values = master_ws.row_values(cell.row)
            else:
                return False, f"Unit {unit_id} not found in Google Sheet."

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
            cell = ret_ws.find(vehicle_id.split('_')[-1])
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

        prov_hint, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = worksheet.get_all_values()
        target_row_idx = None

        for idx, row in enumerate(all_rows[1:], start=2):
            if len(row) >= 2:
                row_uid = str(row[0]).strip()
                row_prov = str(row[1]).strip()
                if (row_uid == raw_uid and (not prov_hint or row_prov.lower() == prov_hint.lower())) or row_uid == vehicle_id:
                    target_row_idx = idx
                    break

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

        unit_num = vehicle_id.split('_')[-1]
        cell = worksheet.find(unit_num)
        if not cell:
            cell = worksheet.find(vehicle_id)
        if not cell:
            return False, f"Unit {vehicle_id} not found in FPD_Master_Sheet."

        # Return_Date is Column 17 (Column S)
        worksheet.update_cell(cell.row, 17, new_return_date)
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

        prov_hint, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = worksheet.get_all_values()
        target_row_idx = None

        for idx, row in enumerate(all_rows[1:], start=2):
            if len(row) >= 2:
                row_uid = str(row[0]).strip()
                row_prov = str(row[1]).strip()
                if (row_uid == raw_uid and (not prov_hint or row_prov.lower() == prov_hint.lower())) or row_uid == vehicle_id:
                    target_row_idx = idx
                    break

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
        cloud_ids = set()
        for row in all_rows[1:]:
            if len(row) >= 2:
                u_id = str(row[0]).strip().lower()
                prov = str(row[1]).strip().lower().replace(' ', '_').replace('-', '_')
                cloud_ids.add(u_id)
                cloud_ids.add(f"{prov}_{u_id}")
            elif len(row) >= 1:
                cloud_ids.add(str(row[0]).strip().lower())

        local_df = db_manager.get_all_vehicles()
        if local_df.empty:
            return 0, ""

        pushed_count = 0
        for _, row in local_df.iterrows():
            v_id = str(row.get('vehicle_id', '')).strip()
            raw_uid = str(row.get('unit_id') or v_id.split('_')[-1]).strip()
            prov = str(row.get('provider', '')).strip()
            clean_prov_tag = prov.lower().replace(' ', '_').replace('-', '_')
            combined_key = f"{clean_prov_tag}_{raw_uid}".lower()

            # If unit does not exist in FPD_Master_Sheet, upload it
            if raw_uid.lower() not in cloud_ids and v_id.lower() not in cloud_ids and combined_key not in cloud_ids:
                unit_data = row.to_dict()
                unit_data['unit_id'] = raw_uid
                ok, _, err = sync_unit_to_fpd_sheet(unit_data)
                if ok:
                    pushed_count += 1
                    cloud_ids.add(raw_uid.lower())
                    cloud_ids.add(combined_key)
                else:
                    print(f"[AUTO-PUSH ERROR] Failed to push {v_id}: {err}")

        return pushed_count, ""
    except Exception as e:
        return 0, str(e)

def sync_unit_to_fpd_sheet(unit_data: Dict[Any, Any]) -> Tuple[bool, str, str]:
    """
    Appends a new unit record to the FPD Master Google Sheet.
    Creates the sheet and headers if they do not exist.
    Returns: (success: bool, web_sheet_link: str, error_message: str)
    """
    creds = get_gcp_credentials(interactive=False)
    client = get_gspread_client()
    if not creds or not client:
        return False, "", "Authentication missing. Please connect your Google account in the sidebar."

    try:
        service = build('drive', 'v3', credentials=creds)
        worksheet, sheet_url = get_or_create_fpd_sheet(service, client)
        display_unit_id = str(unit_data.get('unit_id') or str(unit_data.get('vehicle_id', '')).split('_')[-1])

        # Build row aligned with FLEET_SHEET_HEADERS
        row = [
            display_unit_id,
            str(unit_data.get('provider', '')),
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
            int(unit_data.get('mileage', 0)),
            str(unit_data.get('pave_insp', '')),
            str(unit_data.get('registration', '')),
            str(unit_data.get('insurance', '')),
            str(unit_data.get('return_date', '')),
            str(unit_data.get('size', 'L')),
            str(unit_data.get('fuel_card_number', '')),
            str(unit_data.get('fuel_card_provider', ''))
        ]

        _ensure_fuel_card_headers(worksheet)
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

        row = [
            str(service_data.get('vehicle_id', '')),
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

        row = [
            str(usage_data.get('timestamp', '')),
            str(usage_data.get('date', '')),
            str(usage_data.get('vehicle_id', '')),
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
        prov_hint, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = ws.get_all_values()

        for r_idx, row in enumerate(all_rows[1:], start=2):
            if len(row) >= 2:
                row_uid = str(row[0]).strip()
                row_prov = str(row[1]).strip()
                if (row_uid == raw_uid and (not prov_hint or row_prov.lower() == prov_hint.lower())) or row_uid == vehicle_id:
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
        prov_hint, raw_uid = parse_vehicle_id(vehicle_id)
        all_rows = ws.get_all_values()

        for r_idx in range(len(all_rows), 1, -1):
            row = all_rows[r_idx - 1]
            if len(row) >= 2:
                row_uid = str(row[0]).strip()
                row_prov = str(row[1]).strip()
                if (row_uid == raw_uid and (not prov_hint or row_prov.lower() == prov_hint.lower())) or row_uid == vehicle_id:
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
        for r_idx in range(len(all_rows), 1, -1):
            row = all_rows[r_idx - 1]
            if len(row) >= 6:
                r_vid = str(row[0]).strip()
                r_type = str(row[3]).strip()
                r_vend = str(row[5]).strip()
                if r_vid == vehicle_id and r_type == svc_type and (not vendor_val or r_vend == vendor_val):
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

        file_metadata = {
            'name': drive_filename,
            'parents': [target_parent_id]
        }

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

            # 1b. Flush any pending offline fuel card or mileage updates upstream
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

                # 3. Hydrate missing service, fuel card & audit logs for multi-machine parity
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