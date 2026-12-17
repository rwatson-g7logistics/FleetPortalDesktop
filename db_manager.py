"""
FleetPortalDesktop/db_manager.py
-------------
SQLite database manager for local data persistence, caching, and HIVE mirror ingestion.
"""

import json
import sqlite3
import pandas as pd

from pathlib import Path
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional
from config import DB_PATH

from utils.audit_logger import record_audit_event
from utils.platform_helper import get_app_data_directory
from utils.unit_id_helper import (
    build_provider_alias_map,
    normalize_slug,
    resolve_unit_identifiers,
    strip_provider_prefix,
)


class DatabaseManager:
    """Manages local SQLite database operations and sync queuing."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path:
            self.db_path = Path(db_path)
        else:
            self.db_path = get_app_data_directory() / "data" / "fleet_portal_cache.db"

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()
        self.init_lookup_tables()

    def get_connection(self) -> sqlite3.Connection:
        """Returns a connection instance to the local SQLite database."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        """Initializes database tables for local caching and HIVE queue if missing."""
        with self.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS master_vehicles (
                    vehicle_id TEXT PRIMARY KEY,
                    provider TEXT,
                    status TEXT,
                    restrictions TEXT,
                    location TEXT,
                    camera_status TEXT,
                    make TEXT,
                    model TEXT,
                    year TEXT,
                    vin TEXT,
                    plate TEXT,
                    state TEXT,
                    mileage INTEGER,
                    last_a_service INTEGER,
                    last_b_service INTEGER,
                    pave_insp TEXT,
                    registration TEXT,
                    insurance TEXT,
                    last_mile_update TEXT,
                    last_mile_name TEXT,
                    size TEXT,
                    service_interval INTEGER DEFAULT 7500,
                    return_date TEXT
                )
            """)
            self._ensure_master_vehicles_schema(cursor)

            # --- 2. SERVICE LOGS TABLE DEFINITION ---
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS service_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id TEXT,
                    vin TEXT,
                    date TEXT,
                    service_type TEXT,
                    mileage INTEGER,
                    vendor TEXT,
                    invoice_num TEXT,
                    cost REAL,
                    notes TEXT,
                    doc_type TEXT,
                    payment_route TEXT,
                    tire_count INTEGER DEFAULT 0,
                    tire_positions TEXT,
                    tread_df INTEGER DEFAULT 0,
                    tread_pf INTEGER DEFAULT 0,
                    tread_dr INTEGER DEFAULT 0,
                    tread_pr INTEGER DEFAULT 0,
                    brake_front_mm INTEGER DEFAULT 0,
                    brake_front_pct INTEGER DEFAULT 0,
                    brake_rear_mm INTEGER DEFAULT 0,
                    brake_rear_pct INTEGER DEFAULT 0,
                    rotor_condition TEXT DEFAULT 'Good'
                )
            """)

            # --- 2B. AUTO-MIGRATE EXISTING DATABASE CACHES ---
            cursor.execute("PRAGMA table_info(service_logs)")
            existing_cols = [c[1] for c in cursor.fetchall()]

            inspection_fields = {
                'location': "TEXT DEFAULT 'On Yard'",
                'payment_route': "TEXT DEFAULT 'Provider'",
                'tread_df': 'INTEGER DEFAULT 0',
                'tread_pf': 'INTEGER DEFAULT 0',
                'tread_dr': 'INTEGER DEFAULT 0',
                'tread_pr': 'INTEGER DEFAULT 0',
                'brake_front_mm': 'INTEGER DEFAULT 0',
                'brake_front_pct': 'INTEGER DEFAULT 0',
                'brake_rear_mm': 'INTEGER DEFAULT 0',
                'brake_rear_pct': 'INTEGER DEFAULT 0',
                'rotor_condition': "TEXT DEFAULT 'Good'"
            }

            for col_name, col_type in inspection_fields.items():
                if col_name not in existing_cols:
                    cursor.execute(f"ALTER TABLE service_logs ADD COLUMN {col_name} {col_type}")

            # --- 3. FUEL CARD COLUMNS & TIMESTAMPED AUDIT LEDGER ---
            cursor.execute("PRAGMA table_info(master_vehicles)")
            mv_cols = {row[1] for row in cursor.fetchall()}
            if 'fuel_card_number' not in mv_cols:
                cursor.execute("ALTER TABLE master_vehicles ADD COLUMN fuel_card_number TEXT DEFAULT ''")
            if 'fuel_card_provider' not in mv_cols:
                cursor.execute("ALTER TABLE master_vehicles ADD COLUMN fuel_card_provider TEXT DEFAULT ''")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS fuel_card_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id TEXT NOT NULL,
                    old_card_number TEXT DEFAULT '',
                    new_card_number TEXT DEFAULT '',
                    card_provider TEXT DEFAULT '',
                    action_type TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    notes TEXT DEFAULT ''
                )
            """)

            # --- 4. INVENTORY & VENDOR TABLES ---
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS inventory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_name TEXT UNIQUE,
                    category TEXT,
                    quantity INTEGER DEFAULT 0,
                    min_threshold INTEGER DEFAULT 2,
                    reorder_link TEXT,
                    notes TEXT
                )
            """)

            cursor.execute("PRAGMA table_info(inventory)")
            inv_cols = {row[1] for row in cursor.fetchall()}
            if "unit_cost" not in inv_cols:
                cursor.execute("ALTER TABLE inventory ADD COLUMN unit_cost REAL DEFAULT 0.0")
            if "updated_at" not in inv_cols:
                cursor.execute("ALTER TABLE inventory ADD COLUMN updated_at TEXT DEFAULT ''")

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS inventory_usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    date TEXT NOT NULL,
                    vehicle_id TEXT DEFAULT '',
                    item_name TEXT NOT NULL,
                    qty_used INTEGER NOT NULL DEFAULT 1,
                    unit_cost REAL NOT NULL DEFAULT 0.0,
                    total_cost REAL NOT NULL DEFAULT 0.0,
                    source_type TEXT DEFAULT 'Service Deduction',
                    invoice_num TEXT DEFAULT '',
                    notes TEXT DEFAULT ''
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS vendors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vendor_name TEXT UNIQUE
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sync_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action_type TEXT NOT NULL,
                    target_id TEXT,
                    payload_json TEXT NOT NULL,
                    status TEXT DEFAULT 'PENDING',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    synced_at TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    machine_id TEXT DEFAULT '',
                    vehicle_id TEXT DEFAULT '',
                    target_label TEXT DEFAULT '',
                    action_type TEXT NOT NULL,
                    field_name TEXT NOT NULL,
                    old_value TEXT DEFAULT '',
                    new_value TEXT DEFAULT '',
                    reverted INTEGER DEFAULT 0
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS app_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT DEFAULT ''
                )
            """)

            conn.commit()

    # --- LOOKUP TABLES FOR PROVIDERS, MAKES, AND MODELS ---
    def init_lookup_tables(self) -> None:
        """Initializes and migrates lookup tables for Providers, Makes, and Models."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            # 1. Ensure unit_type column exists on master_vehicles
            cursor.execute("PRAGMA table_info(master_vehicles)")
            columns = [row[1] for row in cursor.fetchall()]
            if "unit_type" not in columns:
                cursor.execute("ALTER TABLE master_vehicles ADD COLUMN unit_type TEXT DEFAULT 'Fleet'")
            if "size" not in columns:
                cursor.execute("ALTER TABLE master_vehicles ADD COLUMN size TEXT DEFAULT ''")

            # 2. Providers Lookup Table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS lookup_providers (
                    name TEXT PRIMARY KEY,
                    provider_type TEXT NOT NULL DEFAULT 'Fleet'
                )
            """)

            # Ensure provider_type column exists if table was previously created without it
            cursor.execute("PRAGMA table_info(lookup_providers)")
            prov_cols = [row[1] for row in cursor.fetchall()]
            if "provider_type" not in prov_cols:
                cursor.execute("ALTER TABLE lookup_providers ADD COLUMN provider_type TEXT DEFAULT 'Fleet'")

            # PURGE LEGACY PREFIXES: Remove old 'Temp-*' records from cache
            cursor.execute("DELETE FROM lookup_providers WHERE name LIKE 'Temp-%'")

            # Clean seed data with strict type separation
            clean_providers = [
                # Fleet Providers (Dedicated / Long-term)
                ("Merchants", "Fleet"),
                ("AMZN", "Fleet"),
                ("Kingbee", "Fleet"),
                # Temp Providers (Rentals / Short-term)
                ("U-Haul", "Temp"),
                ("Budget", "Temp"),
                ("Enterprise", "Temp"),
                ("LMR", "Temp"),
                ("Hertz", "Temp")
            ]
            cursor.executemany(
                "INSERT OR REPLACE INTO lookup_providers (name, provider_type) VALUES (?, ?)",
                clean_providers
            )

            # 3. Cascading Make & Model Lookup Table
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS lookup_vehicle_models (
                    make TEXT NOT NULL,
                    model TEXT NOT NULL,
                    PRIMARY KEY (make, model)
                )
            """)

            # Purge pruned models if previously seeded in local cache
            cursor.execute("""
                DELETE FROM lookup_vehicle_models
                WHERE (make = 'Chevrolet' AND model IN ('Express 2500', 'Express 3500'))
                   OR (make = 'Rivian' AND model IN ('EDV 500', 'EDV 700'))
            """)

            # --- 4. PROVIDER SOP THRESHOLDS TABLE ---
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS lookup_provider_sops (
                    provider_name TEXT PRIMARY KEY,
                    oil_pm_interval INTEGER DEFAULT 7500,
                    tire_reimburse_miles INTEGER DEFAULT 10000,
                    tire_warning_window INTEGER DEFAULT 1000,
                    brake_check_interval INTEGER DEFAULT 18000,
                    alignment_interval INTEGER DEFAULT 15000,
                    notes TEXT DEFAULT ''
                )
            """)

            # Default Vendor SOP Matrix
            default_sops = [
                ("Merchants", 5000, 10000, 1000, 18000, 15000, "Quarterly PM cycle; strict 10k tire coverage"),
                ("Kingbee", 7000, 10000, 1000, 20000, 15000, "7k PM window; 10k tire claim authorization required"),
                ("AMZN", 5000, 10000, 1000, 15000, 15000, "Strict safety audits; A-PM every 5k"),
                ("U-Haul", 7500, 10000, 1000, 18000, 15000, "Rental maintenance terms"),
                ("Budget", 7500, 10000, 1000, 18000, 15000, "Rental maintenance terms"),
                ("Enterprise", 7500, 10000, 1000, 18000, 15000, "Rental maintenance terms"),
                ("Other", 7500, 10000, 1000, 18000, 15000, "Standard fleet defaults")
            ]
            cursor.executemany("""
                INSERT OR IGNORE INTO lookup_provider_sops (
                    provider_name, oil_pm_interval, tire_reimburse_miles,
                    tire_warning_window, brake_check_interval, alignment_interval, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, default_sops)

            # 5. Streamlined Delivery Fleet Defaults
            default_vehicles = [
                ("Ford", "Transit 150"),
                ("Ford", "Transit 250"),
                ("Ford", "Transit 350"),
                ("Ford", "E-Transit"),
                ("Ram", "ProMaster 1500"),
                ("Ram", "ProMaster 2500"),
                ("Ram", "ProMaster 3500"),
                ("Mercedes-Benz", "Sprinter 2500"),
                ("Mercedes-Benz", "Sprinter 3500"),
                ("Freightliner", "MT45 Step Van"),
                ("Freightliner", "MT55 Step Van")
            ]
            cursor.executemany(
                "INSERT OR IGNORE INTO lookup_vehicle_models (make, model) VALUES (?, ?)",
                default_vehicles
            )
            conn.commit()

    def get_providers(self, provider_type: Optional[str] = None) -> list:
        """Retrieves registered providers, filtered strictly by provider_type ('Fleet' or 'Temp')."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            if provider_type:
                cursor.execute(
                    "SELECT name FROM lookup_providers WHERE provider_type = ? ORDER BY name ASC",
                    (provider_type,)
                )
            else:
                cursor.execute("SELECT name FROM lookup_providers ORDER BY name ASC")
            return [row[0] for row in cursor.fetchall()]

    def add_provider(self, name: str, provider_type: str = "Fleet") -> bool:
        """Adds or updates a provider in the lookup cache with its designated unit type."""
        clean_name = name.strip()
        if not clean_name:
            return False
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO lookup_providers (name, provider_type) VALUES (?, ?)",
                (clean_name, provider_type)
            )
            conn.commit()
            return cursor.rowcount > 0

    def get_makes(self) -> list:
        """Retrieves unique vehicle makes."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT make FROM lookup_vehicle_models ORDER BY make ASC")
            return [row[0] for row in cursor.fetchall()]

    def get_models_for_make(self, make: str) -> list:
        """Retrieves models associated with a specific make."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT model FROM lookup_vehicle_models WHERE make = ? ORDER BY model ASC", (make,))
            return [row[0] for row in cursor.fetchall()]

    def add_make_model(self, make: str, model: str) -> bool:
        """Adds a new Make/Model combination."""
        clean_make = make.strip()
        clean_model = model.strip()
        if not clean_make or not clean_model:
            return False
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO lookup_vehicle_models (make, model) VALUES (?, ?)", (clean_make, clean_model))
            conn.commit()
            return cursor.rowcount > 0

    # --- VEHICLE QUERIES & CACHING ---

    def get_provider_sop(self, provider_name: str) -> Dict[str, Any]:
        """Fetches dynamic SOP thresholds for a specific vendor with fallback defaults."""
        clean_prov = provider_name.strip()

        # Normalize common fleet provider aliases
        alias_map = {
            'amazon': 'AMZN',
            'amzn': 'AMZN',
            'merchants': 'Merchants',
            'merchant': 'Merchants',
            'kingbee': 'Kingbee',
            'u-haul': 'U-Haul',
            'uhaul': 'U-Haul',
            'u_haul': 'U-Haul',
            'budget': 'Budget',
            'enterprise': 'Enterprise',
            'hertz': 'Hertz',
            'lmr': 'LMR'
        }
        canonical_prov = alias_map.get(clean_prov.lower(), clean_prov)

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM lookup_provider_sops WHERE LOWER(provider_name) = LOWER(?)",
                (canonical_prov,)
            )
            row = cursor.fetchone()
            if row:
                return dict(row)

            # Fallback to general default if unlisted
            cursor.execute("SELECT * FROM lookup_provider_sops WHERE provider_name = 'Other'")
            fallback = cursor.fetchone()
            if fallback:
                return dict(fallback)

            return {
                "provider_name": canonical_prov,
                "oil_pm_interval": 7500,
                "tire_reimburse_miles": 10000,
                "tire_warning_window": 1000,
                "brake_check_interval": 18000,
                "alignment_interval": 15000,
                "notes": "System Default"
            }

    def save_provider_sop(self, sop_data: Dict[str, Any]) -> bool:
        """Inserts or updates a vendor's SOP compliance thresholds and logs changes."""
        prov = sop_data.get('provider_name', 'Other').strip()
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            old_row = cursor.execute(
                "SELECT * FROM lookup_provider_sops WHERE LOWER(provider_name) = LOWER(?)", (prov,)
            ).fetchone()
            old_str = (
                f"Oil:{old_row['oil_pm_interval']} | Tire:{old_row['tire_reimburse_miles']} | "
                f"Brake:{old_row['brake_check_interval']}"
            ) if old_row else ""

            cursor.execute("""
                INSERT OR REPLACE INTO lookup_provider_sops (
                    provider_name, oil_pm_interval, tire_reimburse_miles,
                    tire_warning_window, brake_check_interval, alignment_interval, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                prov,
                int(sop_data.get('oil_pm_interval', 7500)),
                int(sop_data.get('tire_reimburse_miles', 10000)),
                int(sop_data.get('tire_warning_window', 1000)),
                int(sop_data.get('brake_check_interval', 18000)),
                int(sop_data.get('alignment_interval', 15000)),
                str(sop_data.get('notes', '')).strip()
            ))
            conn.commit()
            changed = cursor.rowcount > 0

        if changed:
            new_str = (
                f"Oil:{sop_data.get('oil_pm_interval', 7500)} | "
                f"Tire:{sop_data.get('tire_reimburse_miles', 10000)} | "
                f"Brake:{sop_data.get('brake_check_interval', 18000)}"
            )
            self._emit_audit("", f"SOP: {prov}", "sop_thresholds", old_str, new_str, action_type="SOP_UPDATE")
        return changed

    def get_all_provider_sops(self) -> List[Dict[str, Any]]:
        """Retrieves all registered vendor SOP profiles."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM lookup_provider_sops ORDER BY provider_name ASC")
            return [dict(r) for r in cursor.fetchall()]

    def save_vehicles_bulk(self, vehicles_df: pd.DataFrame) -> None:
        """Saves or updates a batch of vehicle records with canonical provider-stripped IDs."""
        if vehicles_df.empty:
            return

        with self.get_connection() as conn:
            cursor = conn.cursor()
            self._ensure_master_vehicles_schema(cursor)

            for _, row in vehicles_df.iterrows():
                resolved = resolve_unit_identifiers(
                    unit_id=str(row.get('Unit_ID', row.get('unit_id', '')) or ''),
                    vehicle_id=str(row.get('Vehicle_ID', row.get('vehicle_id', '')) or ''),
                    unit_number=str(row.get('Unit_Number', row.get('unit_number', '')) or ''),
                    provider=str(row.get('Provider', row.get('provider', '')) or ''),
                    raw_vin=str(row.get('VIN', row.get('vin', '')) or ''),
                )
                vid = resolved["vehicle_id"]
                if not vid:
                    continue

                raw_mileage = str(row.get('Mileage', row.get('mileage', 0)) or 0).replace(',', '').split('.')[0].strip()
                mileage = int(raw_mileage) if raw_mileage.isdigit() else 0

                raw_interval = str(row.get('Service_Interval', row.get('service_interval', 7500)) or 7500).split('.')[0].strip()
                interval = int(raw_interval) if raw_interval.isdigit() else 7500

                unit_type = str(row.get('Unit_Type', row.get('unit_type', '')) or '').strip()
                card_num = str(row.get('Fuel_Card_Number', row.get('fuel_card_number', '')) or '').strip()
                card_prov = str(row.get('Fuel_Card_Provider', row.get('fuel_card_provider', '')) or '').strip()
                if card_num.lower() in ('nan', 'none'):
                    card_num = ''
                if card_prov.lower() in ('nan', 'none'):
                    card_prov = ''

                cursor.execute("""
                    INSERT INTO master_vehicles (
                        vehicle_id, unit_id, provider, status, restrictions, location, camera_status,
                        make, model, year, vin, plate, state, mileage, pave_insp,
                        registration, insurance, size, service_interval, return_date,
                        unit_type, fuel_card_number, fuel_card_provider
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(vehicle_id) DO UPDATE SET
                        unit_id=excluded.unit_id,
                        provider=excluded.provider,
                        status=excluded.status,
                        restrictions=excluded.restrictions,
                        location=excluded.location,
                        camera_status=excluded.camera_status,
                        make=excluded.make,
                        model=excluded.model,
                        year=excluded.year,
                        vin=excluded.vin,
                        plate=excluded.plate,
                        state=excluded.state,
                        mileage=excluded.mileage,
                        pave_insp=excluded.pave_insp,
                        registration=excluded.registration,
                        insurance=excluded.insurance,
                        size=excluded.size,
                        service_interval=excluded.service_interval,
                        return_date=excluded.return_date,
                        unit_type=CASE WHEN excluded.unit_type != '' THEN excluded.unit_type ELSE master_vehicles.unit_type END,
                        fuel_card_number=CASE WHEN excluded.fuel_card_number != '' THEN excluded.fuel_card_number ELSE master_vehicles.fuel_card_number END,
                        fuel_card_provider=CASE WHEN excluded.fuel_card_provider != '' THEN excluded.fuel_card_provider ELSE master_vehicles.fuel_card_provider END
                """, (
                    vid,
                    resolved["unit_id"],
                    resolved["provider"],
                    str(row.get('Status', row.get('status', 'Active')) or 'Active'),
                    str(row.get('Restrictions', row.get('restrictions', 'Clear')) or 'Clear'),
                    str(row.get('Location', row.get('location', 'WNC4')) or 'WNC4'),
                    str(row.get('Camera Status', row.get('camera_status', 'No')) or 'No'),
                    str(row.get('Make', row.get('make', '')) or ''),
                    str(row.get('Model', row.get('model', '')) or ''),
                    str(row.get('Year', row.get('year', '')) or ''),
                    str(row.get('VIN', row.get('vin', '')) or ''),
                    str(row.get('Plate', row.get('plate', '')) or ''),
                    str(row.get('State', row.get('state', '')) or ''),
                    mileage,
                    str(row.get('PAVE_Insp', row.get('pave_insp', '')) or ''),
                    str(row.get('Registration', row.get('registration', '')) or ''),
                    str(row.get('Insurance', row.get('insurance', '')) or ''),
                    str(row.get('Size', row.get('size', 'L')) or 'L'),
                    interval,
                    str(row.get('Return_Date', row.get('return_date', '')) or ''),
                    unit_type or 'Fleet',
                    card_num,
                    card_prov,
                ))
            conn.commit()

    def get_all_vehicles(self) -> pd.DataFrame:
        """Retrieves all cached active vehicles as a Pandas DataFrame."""
        with self.get_connection() as conn:
            return pd.read_sql_query("SELECT * FROM master_vehicles ORDER BY vehicle_id ASC", conn)

    def _emit_audit(
        self,
        vehicle_id: str,
        target_label: str,
        field_name: str,
        old_value: Any,
        new_value: Any,
        action_type: str = "UPDATE",
    ) -> None:
        """Records an immutable Old -> New audit entry locally and dispatches cloud sync."""
        record_audit_event(
            db_manager=self,
            vehicle_id=vehicle_id,
            target_label=target_label,
            field_name=field_name,
            old_value=old_value,
            new_value=new_value,
            action_type=action_type,
        )

    def _get_unit_label(self, cursor, vehicle_id: str) -> str:
        """Resolves a readable unit label like 'AMZN #402' from master_vehicles."""
        row = cursor.execute(
            "SELECT provider, unit_id FROM master_vehicles WHERE vehicle_id = ?", (vehicle_id,)
        ).fetchone()
        if not row:
            return vehicle_id
        prov = str(row["provider"] or "").strip()
        raw_src = str(row["unit_id"] or vehicle_id).strip()
        uid = strip_provider_prefix(raw_src, known_provider=prov)["unit_id"] or raw_src
        return f"{prov} #{uid}".strip() if prov else uid

    def update_vehicle_field(
        self, vehicle_id: str, field_name: str, new_value: Any, action_type: str = "UPDATE"
    ) -> None:
        """Updates a single whitelisted column on master_vehicles and logs Old -> New."""
        allowed_fields = {
            "status", "restrictions", "location", "camera_status",
            "registration", "insurance", "return_date", "pave_insp",
            "plate", "state", "vin", "size", "unit_type", "mileage"
        }
        if field_name not in allowed_fields:
            return

        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(
                f"SELECT provider, unit_id, {field_name} FROM master_vehicles WHERE vehicle_id = ?",
                (vehicle_id,),
            ).fetchone()
            if not row:
                return
            old_val = row[field_name]
            label = f"{row['provider']} #{row['unit_id']}".strip() if row["provider"] else vehicle_id
            cursor.execute(
                f"UPDATE master_vehicles SET {field_name} = ? WHERE vehicle_id = ?",
                (new_value, vehicle_id),
            )
            conn.commit()

        self._emit_audit(vehicle_id, label, field_name, old_val, new_value, action_type=action_type)

    def update_vehicle_mileage(self, vehicle_id: str, new_mileage: int) -> None:
        """Updates vehicle mileage in SQLite, logs Old -> New audit, and queues cloud sync."""
        old_mileage = 0
        label = vehicle_id
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT provider, unit_id, mileage FROM master_vehicles WHERE vehicle_id = ?",
                (vehicle_id,),
            ).fetchone()
            if row:
                old_mileage = int(row["mileage"] or 0)
                label = f"{row['provider']} #{row['unit_id']}".strip() if row["provider"] else vehicle_id
            cursor.execute(
                "UPDATE master_vehicles SET mileage = ? WHERE vehicle_id = ?",
                (new_mileage, vehicle_id)
            )
            conn.commit()

        self._emit_audit(vehicle_id, label, "mileage", old_mileage, new_mileage, action_type="MILEAGE")
        self.enqueue_mutation(
            action_type="UPDATE_MILEAGE",
            target_id=vehicle_id,
            payload={"vehicle_id": vehicle_id, "mileage": new_mileage}
        )

    def save_single_vehicle(self, vehicle_data: Dict[str, Any]) -> None:
        """Inserts or updates a unit in SQLite, logs ADD_UNIT/UPDATE audit, and enqueues sync."""
        clean_data = dict(vehicle_data)
        resolved = resolve_unit_identifiers(
            unit_id=str(clean_data.get("unit_id", "")),
            vehicle_id=str(clean_data.get("vehicle_id", "")),
            unit_number=str(clean_data.get("unit_number", "")),
            provider=str(clean_data.get("provider", "")),
            raw_vin=str(clean_data.get("vin", "")),
        )
        vid = resolved["vehicle_id"]
        prov = resolved["provider"]
        uid = resolved["unit_id"]

        clean_data["vehicle_id"] = vid
        clean_data["provider"] = prov
        clean_data["unit_id"] = uid
        clean_data.pop("unit_number", None)
        if not vid:
            return

        with self.get_connection() as conn:
            existing = conn.execute(
                "SELECT year, make, model, vin, mileage FROM master_vehicles WHERE vehicle_id = ?",
                (vid,),
            ).fetchone()

        old_summary = (
            f"{existing['year'] or ''} {existing['make'] or ''} {existing['model'] or ''} | "
            f"VIN: {existing['vin'] or ''} | Mileage: {existing['mileage'] or 0}"
        ).strip() if existing else ""

        label = f"{prov} #{uid}".strip() if prov else vid
        summary = (
            f"{clean_data.get('year', '')} {clean_data.get('make', '')} "
            f"{clean_data.get('model', '')} | VIN: {clean_data.get('vin', '')} | "
            f"Mileage: {clean_data.get('mileage', 0)}"
        ).strip()

        df = pd.DataFrame([clean_data])
        self.save_vehicles_bulk(df)
        if existing:
            self._emit_audit(vid, label, "unit_lifecycle", old_summary, f"Updated: {summary}", action_type="UPDATE")
        else:
            self._emit_audit(vid, label, "unit_lifecycle", "", f"Added: {summary}", action_type="ADD_UNIT")
        self.enqueue_mutation(
            action_type="ADD_UNIT",
            target_id=vid,
            payload=clean_data,
        )

    # --- VEHICLE PURGE & RETIREMENT ---

    def _ensure_master_vehicles_schema(self, cursor) -> None:
        """Adds any missing columns to an existing master_vehicles table before sync."""
        cursor.execute("PRAGMA table_info(master_vehicles)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        if not existing_cols:
            return

        required_cols = {
            'unit_id': "TEXT DEFAULT ''",
            'status': "TEXT DEFAULT 'Active'",
            'restrictions': "TEXT DEFAULT 'Clear'",
            'location': "TEXT DEFAULT 'WNC4'",
            'camera_status': "TEXT DEFAULT 'No'",
            'pave_insp': "TEXT DEFAULT ''",
            'registration': "TEXT DEFAULT ''",
            'insurance': "TEXT DEFAULT ''",
            'return_date': "TEXT DEFAULT ''",
            'unit_type': "TEXT DEFAULT 'Standard'",
            'size': "TEXT DEFAULT 'L'",
            'fuel_card_number': "TEXT DEFAULT ''",
            'fuel_card_provider': "TEXT DEFAULT ''",
        }
        for col_name, col_def in required_cols.items():
            if col_name not in existing_cols:
                cursor.execute(f"ALTER TABLE master_vehicles ADD COLUMN {col_name} {col_def}")

    def replace_all_vehicles(self, df: pd.DataFrame) -> None:
        """
        Replaces cached master_vehicles with fresh cloud records while preserving
        active fuel card assignments if Google Sheets has not yet received them.
        """
        if df is None or df.empty:
            return

        with self.get_connection() as conn:
            cursor = conn.cursor()
            self._ensure_master_vehicles_schema(cursor)

            # Snapshot existing local fuel cards by both vehicle_id and (provider_group, unit_id)
            cursor.execute("SELECT vehicle_id, unit_id, provider, fuel_card_number, fuel_card_provider FROM master_vehicles")
            local_cards_by_vid: Dict[str, tuple] = {}
            local_cards_by_key: Dict[tuple, tuple] = {}
            for r in cursor.fetchall():
                c_num = str(r['fuel_card_number'] or '').strip()
                c_prov = str(r['fuel_card_provider'] or '').strip()
                if not c_num:
                    continue
                old_vid = str(r['vehicle_id'] or '').strip()
                local_cards_by_vid[old_vid] = (c_num, c_prov)
                r_res = resolve_unit_identifiers(
                    unit_id=str(r['unit_id'] or ''),
                    vehicle_id=old_vid,
                    provider=str(r['provider'] or ''),
                )
                r_amap = build_provider_alias_map(extra_providers=[r_res['provider']] if r_res['provider'] else None)
                r_grp = r_amap.get(r_res['provider'].lower()) or r_amap.get(normalize_slug(r_res['provider']), '')
                r_unorm = r_res['unit_id'].lstrip('0').lower() or r_res['unit_id'].lower()
                if r_grp and r_unorm:
                    local_cards_by_key[(r_grp, r_unorm)] = (c_num, c_prov)

            cursor.execute("DELETE FROM master_vehicles")

            for _, row in df.iterrows():
                resolved = resolve_unit_identifiers(
                    unit_id=str(row.get('unit_id', '') or ''),
                    vehicle_id=str(row.get('vehicle_id', '') or ''),
                    unit_number=str(row.get('unit_number', '') or ''),
                    provider=str(row.get('provider', '') or ''),
                    raw_vin=str(row.get('vin', '') or ''),
                )
                vid = resolved["vehicle_id"]
                if not vid:
                    continue

                cloud_card = str(row.get('fuel_card_number', '') or '').strip()
                cloud_prov = str(row.get('fuel_card_provider', '') or '').strip()
                if cloud_card.lower() in ('nan', 'none'):
                    cloud_card = ''
                if cloud_prov.lower() in ('nan', 'none'):
                    cloud_prov = ''

                if not cloud_card:
                    if vid in local_cards_by_vid:
                        cloud_card, cloud_prov = local_cards_by_vid[vid]
                    else:
                        amap = build_provider_alias_map(extra_providers=[resolved['provider']] if resolved['provider'] else None)
                        p_grp = amap.get(resolved['provider'].lower()) or amap.get(normalize_slug(resolved['provider']), '')
                        u_norm = resolved['unit_id'].lstrip('0').lower() or resolved['unit_id'].lower()
                        if p_grp and u_norm and (p_grp, u_norm) in local_cards_by_key:
                            cloud_card, cloud_prov = local_cards_by_key[(p_grp, u_norm)]

                raw_mil = str(row.get('mileage', 0) or 0).replace(',', '').split('.')[0].strip()
                mil_val = int(raw_mil) if raw_mil.isdigit() else 0

                cursor.execute("""
                    INSERT OR REPLACE INTO master_vehicles (
                        vehicle_id, unit_id, provider, status, restrictions,
                        location, camera_status, make, model, year,
                        vin, plate, state, mileage, pave_insp,
                        registration, insurance, return_date, unit_type, size,
                        fuel_card_number, fuel_card_provider
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    vid,
                    resolved["unit_id"],
                    resolved["provider"],
                    str(row.get('status', 'Active') or 'Active'),
                    str(row.get('restrictions', 'Clear') or 'Clear'),
                    str(row.get('location', 'WNC4') or 'WNC4'),
                    str(row.get('camera_status', 'No') or 'No'),
                    str(row.get('make', '') or ''),
                    str(row.get('model', '') or ''),
                    str(row.get('year', '') or ''),
                    str(row.get('vin', '') or ''),
                    str(row.get('plate', '') or ''),
                    str(row.get('state', '') or ''),
                    mil_val,
                    str(row.get('pave_insp', '') or ''),
                    str(row.get('registration', '') or ''),
                    str(row.get('insurance', '') or ''),
                    str(row.get('return_date', '') or ''),
                    str(row.get('unit_type', 'Standard') or 'Standard'),
                    str(row.get('size', 'L') or 'L'),
                    cloud_card,
                    cloud_prov,
                ))
            conn.commit()

    def retire_vehicle(self, unit_id: str) -> None:
        """Removes a retired unit from the active roster in SQLite and logs RETIRE_UNIT."""
        label = unit_id
        prev_status = "Active"
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT provider, unit_id, status, mileage FROM master_vehicles WHERE vehicle_id = ?",
                (unit_id,),
            ).fetchone()
            if row:
                label = f"{row['provider']} #{row['unit_id']}".strip() if row["provider"] else unit_id
                prev_status = f"{row['status'] or 'Active'} ({row['mileage'] or 0} mi)"
            cursor.execute("DELETE FROM master_vehicles WHERE vehicle_id = ?", (unit_id,))
            conn.commit()

        self._emit_audit(unit_id, label, "unit_lifecycle", prev_status, "Retired", action_type="RETIRE_UNIT")

    # --- QUEUE MANAGEMENT ---

    def enqueue_mutation(self, action_type: str, target_id: str, payload: Dict[str, Any]) -> None:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO sync_queue (action_type, target_id, payload_json, status)
                VALUES (?, ?, ?, 'PENDING')
            """, (action_type, str(target_id), json.dumps(payload)))
            conn.commit()

    def get_pending_mutations(self) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM sync_queue WHERE status = 'PENDING' ORDER BY id ASC")
            return [dict(row) for row in cursor.fetchall()]

    def mark_mutation_synced(self, queue_id: int) -> None:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE sync_queue
                SET status = 'SYNCED', synced_at = ?
                WHERE id = ?
            """, (datetime.utcnow().isoformat(), queue_id))
            conn.commit()

    # --- Fuel Card Management ---

    def assign_or_replace_fuel_card(
        self,
        vehicle_id: str,
        new_card_number: str,
        card_provider: str,
        action_type: str,
        notes: str = "",
        reassigned_from_vid: Optional[str] = None
    ) -> str:
        """
        Updates the active fuel card on a vehicle, writes a timestamped audit entry
        to fuel_card_history, and queues a cloud sync mutation.
        """
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clean_new = new_card_number.strip().upper()
        clean_prov = card_provider.strip()

        target_label = vehicle_id
        from_label = reassigned_from_vid or ""

        with self.get_connection() as conn:
            cursor = conn.cursor()

            # 1. Fetch existing card & label on target unit
            cursor.execute(
                "SELECT provider, unit_id, fuel_card_number FROM master_vehicles WHERE vehicle_id = ?",
                (vehicle_id,),
            )
            row = cursor.fetchone()
            old_card = str(row['fuel_card_number'] or '') if row else ''
            if row and row['provider']:
                target_label = f"{row['provider']} #{row['unit_id']}".strip()

            # 2. If card was pulled from another active unit, clear it there and log transfer
            if reassigned_from_vid and reassigned_from_vid != vehicle_id:
                from_label = self._get_unit_label(cursor, reassigned_from_vid)
                cursor.execute("""
                    UPDATE master_vehicles
                    SET fuel_card_number = '', fuel_card_provider = ''
                    WHERE vehicle_id = ?
                """, (reassigned_from_vid,))
                cursor.execute("""
                    INSERT INTO fuel_card_history (
                        vehicle_id, old_card_number, new_card_number, card_provider,
                        action_type, timestamp, notes
                    ) VALUES (?, ?, '', ?, ?, ?, ?)
                """, (
                    reassigned_from_vid,
                    clean_new,
                    clean_prov,
                    "Transferred Out",
                    ts,
                    f"Card {clean_new} reassigned to unit {vehicle_id}."
                ))

            # 3. Update active card on target unit (cleared if deactivating)
            active_card = "" if action_type.startswith("Deactivate") else clean_new
            active_prov = "" if action_type.startswith("Deactivate") else clean_prov

            cursor.execute("""
                UPDATE master_vehicles
                SET fuel_card_number = ?, fuel_card_provider = ?
                WHERE vehicle_id = ?
            """, (active_card, active_prov, vehicle_id))

            # 4. Append immutable timestamped audit record
            cursor.execute("""
                INSERT INTO fuel_card_history (
                    vehicle_id, old_card_number, new_card_number, card_provider,
                    action_type, timestamp, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                vehicle_id,
                old_card,
                active_card,
                clean_prov,
                action_type,
                ts,
                notes.strip()
            ))
            conn.commit()

        if reassigned_from_vid and reassigned_from_vid != vehicle_id:
            self._emit_audit(
                reassigned_from_vid, from_label, "fuel_card_number", clean_new, "", action_type="FUEL_CARD"
            )

        card_new_display = f"{active_card} ({active_prov})" if active_card else f"Cleared [{action_type}]"
        self._emit_audit(
            vehicle_id, target_label, "fuel_card_number", old_card, card_new_display, action_type="FUEL_CARD"
        )

        self.enqueue_mutation(
            action_type="UPDATE_FUEL_CARD",
            target_id=vehicle_id,
            payload={
                "vehicle_id": vehicle_id,
                "old_card_number": old_card,
                "fuel_card_number": active_card,
                "fuel_card_provider": active_prov,
                "action_type": action_type,
                "timestamp": ts,
                "notes": notes.strip()
            }
        )
        return ts

    def get_fuel_card_history(self, vehicle_id: str) -> list:
        """Returns chronological fuel card assignment and replacement logs for a unit."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, timestamp, action_type, old_card_number, new_card_number, card_provider, notes
                FROM fuel_card_history
                WHERE vehicle_id = ?
                ORDER BY id DESC
            """, (vehicle_id,))
            return [dict(r) for r in cursor.fetchall()]

    def hydrate_service_logs_from_cloud(self, records: List[Dict[str, Any]]) -> int:
        """
        Inserts missing cloud service/inspection records into local SQLite without
        re-enqueuing upstream mutations. Returns count of newly hydrated rows.
        """
        if not records:
            return 0

        inserted = 0
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT vehicle_id, date, service_type, mileage, invoice_num
                FROM service_logs
            """)
            existing_keys = {
                (
                    (
                        resolve_unit_identifiers(vehicle_id=str(r['vehicle_id'] or ''))["vehicle_id"]
                        or str(r['vehicle_id'] or '').strip()
                    ).lower(),
                    str(r['date'] or '').strip(),
                    str(r['service_type'] or '').strip(),
                    int(r['mileage'] or 0),
                    str(r['invoice_num'] or '').strip(),
                )
                for r in cursor.fetchall()
            }

            def _to_int(val: Any, default: int = 0) -> int:
                try:
                    return int(float(str(val).replace(',', '').strip())) if str(val).strip() not in ('', 'None', 'nan') else default
                except (ValueError, TypeError):
                    return default

            def _to_float(val: Any, default: float = 0.0) -> float:
                try:
                    return float(str(val).replace('$', '').replace(',', '').strip()) if str(val).strip() not in ('', 'None', 'nan') else default
                except (ValueError, TypeError):
                    return default

            for rec in records:
                raw_vid = str(rec.get('Vehicle_ID') or rec.get('vehicle_id') or '').strip()
                raw_uid = str(rec.get('Unit_ID') or rec.get('unit_id') or '').strip()
                raw_prov = str(rec.get('Provider') or rec.get('provider') or '').strip()
                raw_vin = str(rec.get('VIN') or rec.get('vin') or '').strip()
                vid = resolve_unit_identifiers(
                    unit_id=raw_uid, vehicle_id=raw_vid, provider=raw_prov, raw_vin=raw_vin
                )["vehicle_id"] or raw_vid
                if not vid:
                    continue

                dt_val = str(rec.get('Date') or rec.get('date') or '').strip()
                svc_val = str(rec.get('Service_Type') or rec.get('service_type') or '').strip()
                mil_val = _to_int(rec.get('Mileage') if 'Mileage' in rec else rec.get('mileage', 0))
                inv_val = str(rec.get('Invoice_Num') or rec.get('invoice_num') or '').strip()

                dedup_key = (vid.lower(), dt_val, svc_val, mil_val, inv_val)
                if dedup_key in existing_keys:
                    continue

                cursor.execute("""
                    INSERT INTO service_logs (
                        vehicle_id, vin, date, service_type, mileage, vendor, location,
                        invoice_num, cost, notes, payment_route, tire_count, tire_positions,
                        tread_df, tread_pf, tread_dr, tread_pr,
                        brake_front_mm, brake_front_pct, brake_rear_mm, brake_rear_pct,
                        rotor_condition
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    vid,
                    raw_vin,
                    dt_val,
                    svc_val,
                    mil_val,
                    str(rec.get('Vendor') or rec.get('vendor') or '').strip(),
                    str(rec.get('Location') or rec.get('location') or 'On Yard').strip(),
                    inv_val,
                    _to_float(rec.get('Cost') if 'Cost' in rec else rec.get('cost', 0.0)),
                    str(rec.get('Notes') or rec.get('notes') or '').strip(),
                    str(rec.get('Payment_Route') or rec.get('payment_route') or 'Provider').strip(),
                    _to_int(rec.get('Tire_Count') if 'Tire_Count' in rec else rec.get('tire_count', 0)),
                    str(rec.get('Tire_Positions') or rec.get('tire_positions') or '').strip(),
                    _to_int(rec.get('Tread_DF') if 'Tread_DF' in rec else rec.get('tread_df', 0)),
                    _to_int(rec.get('Tread_PF') if 'Tread_PF' in rec else rec.get('tread_pf', 0)),
                    _to_int(rec.get('Tread_DR') if 'Tread_DR' in rec else rec.get('tread_dr', 0)),
                    _to_int(rec.get('Tread_PR') if 'Tread_PR' in rec else rec.get('tread_pr', 0)),
                    _to_int(rec.get('Brake_Front_MM') if 'Brake_Front_MM' in rec else rec.get('brake_front_mm', 0)),
                    _to_int(rec.get('Brake_Front_Pct') if 'Brake_Front_Pct' in rec else rec.get('brake_front_pct', 0)),
                    _to_int(rec.get('Brake_Rear_MM') if 'Brake_Rear_MM' in rec else rec.get('brake_rear_mm', 0)),
                    _to_int(rec.get('Brake_Rear_Pct') if 'Brake_Rear_Pct' in rec else rec.get('brake_rear_pct', 0)),
                    str(rec.get('Rotor_Condition') or rec.get('rotor_condition') or 'Good').strip()
                ))

                cursor.execute("""
                    UPDATE master_vehicles
                    SET mileage = MAX(COALESCE(mileage, 0), ?)
                    WHERE vehicle_id = ?
                """, (mil_val, vid))

                existing_keys.add(dedup_key)
                inserted += 1

            conn.commit()
        return inserted

    def hydrate_fuel_card_history_from_cloud(self, records: List[Dict[str, Any]]) -> int:
        """
        Inserts missing cloud fuel card audit events into local SQLite without
        re-enqueuing upstream mutations. Returns count of newly hydrated rows.
        """
        if not records:
            return 0

        inserted = 0
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT vehicle_id, timestamp, action_type, old_card_number, new_card_number
                FROM fuel_card_history
            """)
            existing_keys = {
                (
                    str(r['vehicle_id'] or '').strip(),
                    str(r['timestamp'] or '').strip(),
                    str(r['action_type'] or '').strip(),
                    str(r['old_card_number'] or '').strip(),
                    str(r['new_card_number'] or '').strip(),
                )
                for r in cursor.fetchall()
            }

            for rec in records:
                vid = str(rec.get('Vehicle_ID') or rec.get('vehicle_id') or '').strip()
                ts_val = str(rec.get('Timestamp') or rec.get('timestamp') or '').strip()
                act_val = str(rec.get('Action_Type') or rec.get('action_type') or '').strip()
                if not vid or not ts_val or not act_val:
                    continue

                old_c = str(rec.get('Old_Card_Number') or rec.get('old_card_number') or '').strip()
                new_c = str(rec.get('New_Card_Number') or rec.get('new_card_number') or '').strip()
                prov_c = str(rec.get('Card_Provider') or rec.get('card_provider') or '').strip()
                notes_c = str(rec.get('Notes') or rec.get('notes') or '').strip()

                dedup_key = (vid, ts_val, act_val, old_c, new_c)
                if dedup_key in existing_keys:
                    continue

                cursor.execute("""
                    INSERT INTO fuel_card_history (
                        vehicle_id, old_card_number, new_card_number, card_provider,
                        action_type, timestamp, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (vid, old_c, new_c, prov_c, act_val, ts_val, notes_c))

                existing_keys.add(dedup_key)
                inserted += 1

            conn.commit()
        return inserted

    # --- AUDIT LOG & SESSION TRACKING ---

    def insert_audit_entry(self, entry: Dict[str, Any]) -> int:
        """Writes an audit row to SQLite and enqueues an AUDIT_LOG mutation. Returns queue_id."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO audit_log (
                    timestamp, actor, machine_id, vehicle_id, target_label,
                    action_type, field_name, old_value, new_value
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entry.get("timestamp", ""),
                entry.get("actor", ""),
                entry.get("machine_id", ""),
                entry.get("vehicle_id", ""),
                entry.get("target_label", ""),
                entry.get("action_type", "UPDATE"),
                entry.get("field_name", ""),
                entry.get("old_value", ""),
                entry.get("new_value", ""),
            ))
            cursor.execute("""
                INSERT INTO sync_queue (action_type, target_id, payload_json, status)
                VALUES ('AUDIT_LOG', ?, ?, 'PENDING')
            """, (str(entry.get("vehicle_id", "")), json.dumps(entry)))
            queue_id = cursor.lastrowid or 0
            conn.commit()
        return queue_id

    def hydrate_audit_logs_from_cloud(self, records: List[Dict[str, Any]]) -> int:
        """Inserts missing FPD_Audit_Log rows into local SQLite without re-queuing upstream."""
        if not records:
            return 0

        inserted = 0
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT timestamp, actor, vehicle_id, field_name, old_value, new_value
                FROM audit_log
            """)
            existing_keys = {
                (
                    str(r["timestamp"] or "").strip(),
                    str(r["actor"] or "").strip(),
                    str(r["vehicle_id"] or "").strip(),
                    str(r["field_name"] or "").strip(),
                    str(r["old_value"] or "").strip(),
                    str(r["new_value"] or "").strip(),
                )
                for r in cursor.fetchall()
            }

            for rec in records:
                ts_val = str(rec.get("Timestamp") or rec.get("timestamp") or "").strip()
                act_val = str(rec.get("Actor") or rec.get("actor") or "").strip()
                fld_val = str(rec.get("Field_Name") or rec.get("field_name") or "").strip()
                if not ts_val or not act_val or not fld_val:
                    continue

                vid_val = str(rec.get("Vehicle_ID") or rec.get("vehicle_id") or "").strip()
                tgt_val = str(rec.get("Target_Label") or rec.get("target_label") or vid_val).strip()
                mch_val = str(rec.get("Machine_ID") or rec.get("machine_id") or "").strip()
                typ_val = str(rec.get("Action_Type") or rec.get("action_type") or "UPDATE").strip()
                old_val = str(rec.get("Old_Value") or rec.get("old_value") or "").strip()
                new_val = str(rec.get("New_Value") or rec.get("new_value") or "").strip()

                dedup_key = (ts_val, act_val, vid_val, fld_val, old_val, new_val)
                if dedup_key in existing_keys:
                    continue

                cursor.execute("""
                    INSERT INTO audit_log (
                        timestamp, actor, machine_id, vehicle_id, target_label,
                        action_type, field_name, old_value, new_value
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (ts_val, act_val, mch_val, vid_val, tgt_val, typ_val, fld_val, old_val, new_val))

                existing_keys.add(dedup_key)
                inserted += 1

            conn.commit()
        return inserted

    def get_meta(self, key: str, default: str = "") -> str:
        with self.get_connection() as conn:
            row = conn.execute("SELECT meta_value FROM app_meta WHERE meta_key = ?", (key,)).fetchone()
            return str(row["meta_value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_meta (meta_key, meta_value) VALUES (?, ?)",
                (key, str(value)),
            )
            conn.commit()

    def get_audit_logs_since(self, since_ts: str = "", days: int = 30) -> List[Dict[str, Any]]:
        """Returns unseen audit entries since since_ts, or the full rolling 30-day audit trail."""
        with self.get_connection() as conn:
            if since_ts:
                rows = conn.execute(
                    "SELECT * FROM audit_log WHERE timestamp > ? ORDER BY timestamp DESC, id DESC",
                    (since_ts,),
                ).fetchall()
            else:
                cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
                rows = conn.execute(
                    "SELECT * FROM audit_log WHERE timestamp >= ? ORDER BY timestamp DESC, id DESC",
                    (cutoff,),
                ).fetchall()
            return [dict(r) for r in rows]

    def mark_audit_reverted(self, audit_id: int) -> None:
        with self.get_connection() as conn:
            conn.execute("UPDATE audit_log SET reverted = 1 WHERE id = ?", (int(audit_id),))
            conn.commit()

    def delete_service_record_by_summary(self, vehicle_id: str, svc_summary: str) -> bool:
        """Removes the matching service_logs entry created by an audited SERVICE_LOG event."""
        parts = [p.strip() for p in svc_summary.split("|")]
        svc_type = parts[0] if len(parts) >= 1 else ""
        cost_val = 0.0
        if len(parts) >= 2:
            raw_cost = parts[1].replace("$", "").replace(",", "").strip()
            try:
                cost_val = float(raw_cost)
            except ValueError:
                cost_val = 0.0
        vendor_val = parts[2] if len(parts) >= 3 else ""

        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute("""
                SELECT id FROM service_logs
                WHERE vehicle_id = ? AND service_type = ? AND vendor = ? AND ABS(COALESCE(cost, 0) - ?) < 0.02
                ORDER BY id DESC LIMIT 1
            """, (vehicle_id, svc_type, vendor_val, cost_val)).fetchone()
            if not row:
                row = cursor.execute("""
                    SELECT id FROM service_logs
                    WHERE vehicle_id = ? AND service_type = ?
                    ORDER BY id DESC LIMIT 1
                """, (vehicle_id, svc_type)).fetchone()
            if not row:
                return False
            cursor.execute("DELETE FROM service_logs WHERE id = ?", (int(row["id"]),))
            conn.commit()
            return True

    def restore_inventory_item(
        self,
        item_name: str,
        quantity: int,
        min_threshold: int = 2,
        category: str = "General",
        reorder_link: str = "",
        notes: str = "",
        unit_cost: float = 0.0,
    ) -> None:
        """Re-inserts or restores an inventory row during an Admin Revert and queues cloud sync."""
        clean_name = item_name.strip()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO inventory (
                    item_name, category, quantity, min_threshold,
                    reorder_link, notes, unit_cost, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(item_name) DO UPDATE SET
                    quantity = excluded.quantity,
                    min_threshold = excluded.min_threshold,
                    unit_cost = excluded.unit_cost,
                    updated_at = excluded.updated_at
            """, (
                clean_name,
                category,
                int(quantity),
                int(min_threshold),
                reorder_link,
                notes,
                float(unit_cost or 0.0),
                ts,
            ))
            conn.commit()

        self.enqueue_mutation("SYNC_INVENTORY", clean_name, {
            "item_name": clean_name,
            "category": category,
            "quantity": int(quantity),
            "unit_cost": float(unit_cost or 0.0),
            "min_threshold": int(min_threshold),
            "reorder_link": reorder_link,
            "notes": notes,
            "updated_at": ts,
        })

    def restore_sop_from_summary(self, provider_name: str, old_summary: str) -> bool:
        """Parses 'Oil:X | Tire:Y | Brake:Z' and restores vendor SOP thresholds without re-queuing SOP_UPDATE."""
        metrics = {}
        for token in old_summary.split("|"):
            if ":" in token:
                k, v = token.split(":", 1)
                digits = "".join(ch for ch in v if ch.isdigit())
                if digits:
                    metrics[k.strip().lower()] = int(digits)
        if not metrics:
            return False

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE lookup_provider_sops
                SET oil_pm_interval = COALESCE(?, oil_pm_interval),
                    tire_reimburse_miles = COALESCE(?, tire_reimburse_miles),
                    brake_check_interval = COALESCE(?, brake_check_interval)
                WHERE LOWER(provider_name) = LOWER(?)
            """, (
                metrics.get("oil"),
                metrics.get("tire"),
                metrics.get("brake"),
                provider_name.strip(),
            ))
            conn.commit()
            return cursor.rowcount > 0

    # --- INVENTORY & VENDORS ---

    def get_vendor_list(self) -> List[str]:
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT vendor_name FROM vendors ORDER BY vendor_name ASC")
            vendors = [row['vendor_name'] for row in cursor.fetchall()]
            if not vendors:
                default_vendors = ["In-House Shop", "Mavis Tire & Auto", "Take 5", "Safelite"]
                cursor.executemany("INSERT OR IGNORE INTO vendors (vendor_name) VALUES (?)", [(v,) for v in default_vendors])
                conn.commit()
                return default_vendors
            return vendors

    def get_inventory(self) -> pd.DataFrame:
        with self.get_connection() as conn:
            return pd.read_sql_query("SELECT * FROM inventory", conn)

    def update_item_quantity(self, item_name: str, new_qty: int) -> None:
        old_qty = 0
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sync_payload: Optional[Dict[str, Any]] = None

        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM inventory WHERE item_name = ?", (item_name,)).fetchone()
            if row:
                old_qty = int(row["quantity"] or 0)
                sync_payload = {
                    "item_name": str(row["item_name"]),
                    "category": str(row["category"] or "General"),
                    "quantity": int(new_qty),
                    "unit_cost": float(row["unit_cost"] or 0.0) if "unit_cost" in row.keys() else 0.0,
                    "min_threshold": int(row["min_threshold"] or 2),
                    "reorder_link": str(row["reorder_link"] or ""),
                    "notes": str(row["notes"] or ""),
                    "updated_at": ts,
                }
            cursor.execute(
                "UPDATE inventory SET quantity = ?, updated_at = ? WHERE item_name = ?",
                (int(new_qty), ts, item_name),
            )
            conn.commit()

        self._emit_audit("", f"Inventory: {item_name}", "quantity", old_qty, new_qty, action_type="INVENTORY")
        if sync_payload:
            self.enqueue_mutation("SYNC_INVENTORY", item_name, sync_payload)

    def add_inventory_item(self, item_data: Dict[str, Any]) -> None:
        """Inserts a new inventory SKU with unit_cost, logs audit, and queues FPD_Inventory sync."""
        clean_name = str(item_data.get("item_name", "")).strip()
        category = str(item_data.get("category", "General")).strip()
        qty = int(item_data.get("quantity", 0) or 0)
        min_t = int(item_data.get("min_threshold", 2) or 2)
        unit_cost = float(item_data.get("unit_cost", 0.0) or 0.0)
        reorder_link = str(item_data.get("reorder_link", "")).strip()
        notes = str(item_data.get("notes", "")).strip()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with self.get_connection() as conn:
            conn.execute("""
                INSERT INTO inventory (
                    item_name, category, quantity, min_threshold,
                    reorder_link, notes, unit_cost, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (clean_name, category, qty, min_t, reorder_link, notes, unit_cost, ts))
            conn.commit()

        new_summary = f"{clean_name} (Qty: {qty}, Min: {min_t}, Cost: ${unit_cost:.2f})"
        self._emit_audit("", f"Inventory: {clean_name}", "inventory_item", "", new_summary, action_type="INVENTORY")
        self.enqueue_mutation("SYNC_INVENTORY", clean_name, {
            "item_name": clean_name,
            "category": category,
            "quantity": qty,
            "unit_cost": unit_cost,
            "min_threshold": min_t,
            "reorder_link": reorder_link,
            "notes": notes,
            "updated_at": ts,
        })

    def update_inventory_item(self, item_data: Dict[str, Any]) -> None:
        old_summary = ""
        old_name = ""
        clean_name = str(item_data["item_name"]).strip()
        category = str(item_data["category"]).strip()
        qty = int(item_data["quantity"] or 0)
        min_t = int(item_data["min_threshold"] or 2)
        reorder_link = str(item_data.get("reorder_link", "")).strip()
        notes = str(item_data.get("notes", "")).strip()
        unit_cost = float(item_data.get("unit_cost", 0.0) or 0.0)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM inventory WHERE id = ?", (item_data["id"],)).fetchone()
            if row:
                old_name = str(row["item_name"] or "")
                old_cost = float(row["unit_cost"] or 0.0) if "unit_cost" in row.keys() else 0.0
                old_summary = (
                    f"{old_name} (Qty: {row['quantity']}, Min: {row['min_threshold']}, "
                    f"Cost: ${old_cost:.2f})"
                )
            cursor.execute("""
                UPDATE inventory SET
                    item_name = ?, category = ?, quantity = ?,
                    min_threshold = ?, reorder_link = ?, notes = ?,
                    unit_cost = ?, updated_at = ?
                WHERE id = ?
            """, (clean_name, category, qty, min_t, reorder_link, notes, unit_cost, ts, item_data["id"]))
            conn.commit()

        new_summary = f"{clean_name} (Qty: {qty}, Min: {min_t}, Cost: ${unit_cost:.2f})"
        self._emit_audit(
            "", f"Inventory: {clean_name}", "inventory_item", old_summary, new_summary, action_type="INVENTORY"
        )
        self.enqueue_mutation("SYNC_INVENTORY", clean_name, {
            "old_item_name": old_name,
            "item_name": clean_name,
            "category": category,
            "quantity": qty,
            "unit_cost": unit_cost,
            "min_threshold": min_t,
            "reorder_link": reorder_link,
            "notes": notes,
            "updated_at": ts,
        })

    def _record_parts_usage_row(
        self,
        cursor: sqlite3.Cursor,
        vehicle_id: str,
        item_name: str,
        qty_used: int,
        unit_cost: float,
        source_type: str,
        usage_date: str = "",
        invoice_num: str = "",
        notes: str = "",
    ) -> Dict[str, Any]:
        """Inserts a row into inventory_usage_logs within an open cursor and returns its cloud payload."""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        dt_str = (usage_date or ts[:10]).strip()
        total_cost = round(int(qty_used) * float(unit_cost or 0.0), 2)
        payload = {
            "timestamp": ts,
            "date": dt_str,
            "vehicle_id": str(vehicle_id or "").strip(),
            "item_name": str(item_name).strip(),
            "qty_used": int(qty_used),
            "unit_cost": round(float(unit_cost or 0.0), 2),
            "total_cost": total_cost,
            "source_type": str(source_type or "In-House Issue").strip(),
            "invoice_num": str(invoice_num or "").strip(),
            "notes": str(notes or "").strip(),
        }
        cursor.execute("""
            INSERT INTO inventory_usage_logs (
                timestamp, date, vehicle_id, item_name, qty_used,
                unit_cost, total_cost, source_type, invoice_num, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            payload["timestamp"], payload["date"], payload["vehicle_id"],
            payload["item_name"], payload["qty_used"], payload["unit_cost"],
            payload["total_cost"], payload["source_type"], payload["invoice_num"],
            payload["notes"],
        ))
        return payload

    def issue_inventory_to_unit(
        self,
        item_id: int,
        vehicle_id: str,
        qty_used: int,
        notes: str = "",
        usage_date: str = "",
    ) -> Optional[Dict[str, Any]]:
        """
        Deducts stock for a manually issued shop part, logs cost against vehicle_id,
        emits an INVENTORY audit entry, and queues SYNC_INVENTORY + LOG_PARTS_USAGE.
        """
        if qty_used <= 0:
            return None

        payload: Optional[Dict[str, Any]] = None
        inv_sync_payload: Optional[Dict[str, Any]] = None
        item_name = ""
        cur_qty = 0
        new_qty = 0
        unit_label = vehicle_id
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM inventory WHERE id = ?", (int(item_id),)).fetchone()
            if not row:
                return None

            item_name = str(row["item_name"])
            cur_qty = int(row["quantity"] or 0)
            unit_cost = float(row["unit_cost"] or 0.0)
            actual_qty = min(cur_qty, int(qty_used))
            if actual_qty <= 0:
                return None

            new_qty = max(0, cur_qty - actual_qty)
            unit_label = self._get_unit_label(cursor, vehicle_id) if vehicle_id else "General Shop"
            cursor.execute(
                "UPDATE inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                (new_qty, ts, int(item_id)),
            )
            inv_sync_payload = {
                "item_name": item_name,
                "category": str(row["category"] or "General"),
                "quantity": new_qty,
                "unit_cost": unit_cost,
                "min_threshold": int(row["min_threshold"] or 2),
                "reorder_link": str(row["reorder_link"] or ""),
                "notes": str(row["notes"] or ""),
                "updated_at": ts,
            }
            payload = self._record_parts_usage_row(
                cursor=cursor,
                vehicle_id=vehicle_id,
                item_name=item_name,
                qty_used=actual_qty,
                unit_cost=unit_cost,
                source_type="Manual Shop Issue",
                usage_date=usage_date,
                invoice_num="STOCK",
                notes=notes,
            )
            conn.commit()

        if payload:
            self._emit_audit(
                vehicle_id,
                f"Inventory: {item_name}",
                "quantity",
                cur_qty,
                new_qty,
                action_type="INVENTORY",
            )
            if inv_sync_payload:
                self.enqueue_mutation("SYNC_INVENTORY", item_name, inv_sync_payload)
            self.enqueue_mutation("LOG_PARTS_USAGE", vehicle_id or item_name, payload)
        return payload

    def get_parts_usage_logs(self, vehicle_id: str = "") -> List[Dict[str, Any]]:
        """Returns internal inventory consumption records (optionally scoped to one vehicle_id)."""
        with self.get_connection() as conn:
            if vehicle_id:
                rows = conn.execute(
                    "SELECT * FROM inventory_usage_logs WHERE vehicle_id = ? ORDER BY date DESC, id DESC",
                    (vehicle_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM inventory_usage_logs ORDER BY date DESC, id DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def hydrate_parts_usage_logs_from_cloud(self, records: List[Dict[str, Any]]) -> int:
        """Inserts missing FPD_Parts_Usage_Log rows into SQLite without re-queuing upstream."""
        if not records:
            return 0

        def _to_int(val: Any, default: int = 0) -> int:
            try:
                return int(float(str(val).replace(",", "").strip())) if str(val).strip() not in ("", "None", "nan") else default
            except (ValueError, TypeError):
                return default

        def _to_float(val: Any, default: float = 0.0) -> float:
            try:
                return float(str(val).replace("$", "").replace(",", "").strip()) if str(val).strip() not in ("", "None", "nan") else default
            except (ValueError, TypeError):
                return default

        inserted = 0
        with self.get_connection() as conn:
            cursor = conn.cursor()
            existing_keys = {
                (
                    str(r["timestamp"] or "").strip(),
                    str(r["vehicle_id"] or "").strip(),
                    str(r["item_name"] or "").strip(),
                    int(r["qty_used"] or 0),
                    str(r["source_type"] or "").strip(),
                    str(r["invoice_num"] or "").strip(),
                )
                for r in cursor.execute(
                    "SELECT timestamp, vehicle_id, item_name, qty_used, source_type, invoice_num FROM inventory_usage_logs"
                ).fetchall()
            }

            for rec in records:
                ts_val = str(rec.get("Timestamp") or rec.get("timestamp") or "").strip()
                item_val = str(rec.get("Item_Name") or rec.get("item_name") or "").strip()
                if not ts_val or not item_val:
                    continue

                raw_vid = str(rec.get("Vehicle_ID") or rec.get("vehicle_id") or "").strip()
                vid_val = (
                    resolve_unit_identifiers(vehicle_id=raw_vid)["vehicle_id"] or raw_vid
                    if raw_vid
                    else ""
                )
                dt_val = str(rec.get("Date") or rec.get("date") or ts_val[:10]).strip()
                qty_val = _to_int(rec.get("Qty_Used") if "Qty_Used" in rec else rec.get("qty_used", 0))
                u_cost = _to_float(rec.get("Unit_Cost") if "Unit_Cost" in rec else rec.get("unit_cost", 0.0))
                t_cost = _to_float(
                    rec.get("Total_Cost") if "Total_Cost" in rec else rec.get("total_cost", round(qty_val * u_cost, 2))
                )
                src_val = str(rec.get("Source_Type") or rec.get("source_type") or "Service Deduction").strip()
                inv_val = str(rec.get("Invoice_Num") or rec.get("invoice_num") or "").strip()
                notes_val = str(rec.get("Notes") or rec.get("notes") or "").strip()

                dedup_key = (ts_val, vid_val, item_val, qty_val, src_val, inv_val)
                if dedup_key in existing_keys:
                    continue

                cursor.execute("""
                    INSERT INTO inventory_usage_logs (
                        timestamp, date, vehicle_id, item_name, qty_used,
                        unit_cost, total_cost, source_type, invoice_num, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (ts_val, dt_val, vid_val, item_val, qty_val, u_cost, t_cost, src_val, inv_val, notes_val))
                existing_keys.add(dedup_key)
                inserted += 1

            conn.commit()
        return inserted

    def hydrate_inventory_from_cloud(self, records: List[Dict[str, Any]]) -> tuple:
        """
        Reconciles local inventory with authoritative FPD_Inventory rows.
        Protects any SKU with an unsynced local SYNC_INVENTORY / DELETE_INVENTORY mutation.
        Returns (added_count, updated_count, removed_count).
        """
        pending_names = {
            str(m.get("target_id") or "").strip().lower()
            for m in self.get_pending_mutations()
            if m.get("action_type") in ("SYNC_INVENTORY", "DELETE_INVENTORY")
        }

        def _to_int(val: Any, default: int = 0) -> int:
            try:
                return int(float(str(val).replace(",", "").strip())) if str(val).strip() not in ("", "None", "nan") else default
            except (ValueError, TypeError):
                return default

        def _to_float(val: Any, default: float = 0.0) -> float:
            try:
                return float(str(val).replace("$", "").replace(",", "").strip()) if str(val).strip() not in ("", "None", "nan") else default
            except (ValueError, TypeError):
                return default

        added = 0
        updated = 0
        removed = 0
        cloud_names = set()

        with self.get_connection() as conn:
            cursor = conn.cursor()
            local_map = {
                str(r["item_name"] or "").strip().lower(): dict(r)
                for r in cursor.execute("SELECT * FROM inventory").fetchall()
            }

            for rec in records:
                name_val = str(rec.get("Item_Name") or rec.get("item_name") or "").strip()
                if not name_val:
                    continue
                key = name_val.lower()
                cloud_names.add(key)

                if key in pending_names:
                    continue

                cat_val = str(rec.get("Category") or rec.get("category") or "General").strip()
                qty_val = _to_int(rec.get("Quantity") if "Quantity" in rec else rec.get("quantity", 0))
                cost_val = _to_float(rec.get("Unit_Cost") if "Unit_Cost" in rec else rec.get("unit_cost", 0.0))
                min_val = _to_int(rec.get("Min_Threshold") if "Min_Threshold" in rec else rec.get("min_threshold", 2), 2)
                link_val = str(rec.get("Reorder_Link") if "Reorder_Link" in rec else rec.get("reorder_link", "")).strip()
                notes_val = str(rec.get("Notes") if "Notes" in rec else rec.get("notes", "")).strip()
                upd_val = str(rec.get("Updated_At") if "Updated_At" in rec else rec.get("updated_at", "")).strip()

                existing = local_map.get(key)
                if not existing:
                    cursor.execute("""
                        INSERT INTO inventory (
                            item_name, category, quantity, min_threshold,
                            reorder_link, notes, unit_cost, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (name_val, cat_val, qty_val, min_val, link_val, notes_val, cost_val, upd_val))
                    added += 1
                else:
                    local_upd = str(existing.get("updated_at") or "").strip()
                    if not local_upd or upd_val >= local_upd:
                        changed = (
                            str(existing.get("category") or "") != cat_val
                            or int(existing.get("quantity") or 0) != qty_val
                            or round(float(existing.get("unit_cost") or 0.0), 2) != round(cost_val, 2)
                            or int(existing.get("min_threshold") or 2) != min_val
                            or str(existing.get("reorder_link") or "") != link_val
                            or str(existing.get("notes") or "") != notes_val
                        )
                        if changed or (upd_val and upd_val != local_upd):
                            cursor.execute("""
                                UPDATE inventory SET
                                    item_name = ?, category = ?, quantity = ?,
                                    min_threshold = ?, reorder_link = ?, notes = ?,
                                    unit_cost = ?, updated_at = ?
                                WHERE id = ?
                            """, (name_val, cat_val, qty_val, min_val, link_val, notes_val, cost_val, upd_val, existing["id"]))
                            if changed:
                                updated += 1

            # Remove local SKUs deleted on another machine (skipping any with pending local writes)
            for key, existing in local_map.items():
                if key not in cloud_names and key not in pending_names:
                    cursor.execute("DELETE FROM inventory WHERE id = ?", (existing["id"],))
                    removed += 1

            conn.commit()
        return added, updated, removed

    def delete_inventory_item(self, item_id: int) -> None:
        deleted_label = f"Item #{item_id}"
        deleted_name = ""
        old_summary = ""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute("SELECT * FROM inventory WHERE id = ?", (item_id,)).fetchone()
            if row:
                deleted_name = str(row["item_name"] or "").strip()
                old_cost = float(row["unit_cost"] or 0.0) if "unit_cost" in row.keys() else 0.0
                deleted_label = f"Inventory: {deleted_name}"
                old_summary = (
                    f"{deleted_name} (Qty: {row['quantity']}, "
                    f"Min: {row['min_threshold']}, Cost: ${old_cost:.2f})"
                )
            cursor.execute("DELETE FROM inventory WHERE id = ?", (item_id,))
            conn.commit()

        self._emit_audit("", deleted_label, "inventory_item", old_summary, "Deleted", action_type="INVENTORY")
        if deleted_name:
            self.enqueue_mutation("DELETE_INVENTORY", deleted_name, {"item_name": deleted_name})

    def save_service_record(self, data: Dict[str, Any]) -> None:
        """Persists maintenance event, inspection telemetry, and payment route to SQLite."""
        clean_data = dict(data)
        raw_vid = str(clean_data.get('vehicle_id', '') or '').strip()
        resolved = resolve_unit_identifiers(
            unit_id=str(clean_data.get('unit_id', '') or ''),
            vehicle_id=raw_vid,
            unit_number=str(clean_data.get('unit_number', '') or ''),
            provider=str(clean_data.get('provider', '') or ''),
            raw_vin=str(clean_data.get('vin', '') or ''),
        )
        vid = resolved["vehicle_id"] or raw_vid
        clean_data["vehicle_id"] = vid
        clean_data.pop("unit_number", None)
        data = clean_data

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO service_logs (
                    vehicle_id, vin, date, service_type, mileage, vendor, location,
                    invoice_num, cost, notes, payment_route, tire_count, tire_positions,
                    tread_df, tread_pf, tread_dr, tread_pr,
                    brake_front_mm, brake_front_pct, brake_rear_mm, brake_rear_pct,
                    rotor_condition
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                data.get('vehicle_id', ''),
                data.get('vin', ''),
                data.get('date', ''),
                data.get('service_type', ''),
                int(data.get('mileage', 0)),
                data.get('vendor', ''),
                data.get('location', 'On Yard'),
                data.get('invoice_num', ''),
                float(data.get('cost', 0.0)),
                data.get('notes', ''),
                data.get('payment_route', 'Provider'),
                int(data.get('tire_count', 0)),
                data.get('tire_positions', ''),
                int(data.get('tread_df', 0)),
                int(data.get('tread_pf', 0)),
                int(data.get('tread_dr', 0)),
                int(data.get('tread_pr', 0)),
                int(data.get('brake_front_mm', 0)),
                int(data.get('brake_front_pct', 0)),
                int(data.get('brake_rear_mm', 0)),
                int(data.get('brake_rear_pct', 0)),
                data.get('rotor_condition', 'Good')
            ))
            vid = str(data.get('vehicle_id', '')).strip()
            svc_mil = int(data.get('mileage', 0) or 0)
            row = cursor.execute(
                "SELECT provider, unit_id, mileage FROM master_vehicles WHERE vehicle_id = ?", (vid,)
            ).fetchone()
            old_mil = int(row["mileage"] or 0) if row else 0
            label = f"{row['provider']} #{row['unit_id']}".strip() if (row and row["provider"]) else vid

            cursor.execute("""
                UPDATE master_vehicles
                SET mileage = MAX(COALESCE(mileage, 0), ?)
                WHERE vehicle_id = ?
            """, (svc_mil, vid))
            conn.commit()

        cost_val = float(data.get('cost', 0.0) or 0.0)
        svc_summary = (
            f"{data.get('service_type', 'Service')} | ${cost_val:,.2f} | "
            f"{data.get('vendor', '')} | Route: {data.get('payment_route', 'Provider')}"
        )
        self._emit_audit(vid, label, "service_log", "", svc_summary, action_type="SERVICE_LOG")
        if svc_mil > old_mil:
            self._emit_audit(vid, label, "mileage", old_mil, svc_mil, action_type="MILEAGE")

        self.enqueue_mutation(
            action_type="LOG_SERVICE",
            target_id=str(data.get('vehicle_id', '')),
            payload=data
        )

    def auto_deduct_inventory(
        self,
        service_types: str,
        repair_text: str,
        tire_count: int,
        vehicle_make: str,
        vehicle_id: str = "",
        service_date: str = "",
        invoice_num: str = "",
    ) -> List[Dict[str, Any]]:
        """
        Deducts matching in-house stock for a logged service event, records unit costs
        in inventory_usage_logs, and emits audit + FPD_Inventory/FPD_Parts_Usage_Log
        sync mutations safely post-commit.
        """
        deducted_payloads: List[Dict[str, Any]] = []
        pending_audits: List[tuple] = []
        pending_inv_syncs: List[Dict[str, Any]] = []
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tire_deducted_once = False

        stop_words = {
            "stock", "bulk", "tire", "tires", "ford", "transit", "promaster",
            "sprinter", "mercedes", "benz", "ram", "van", "vans", "fleet",
            "amzn", "unit", "heavy", "duty", "high", "roof", "front", "rear",
            "left", "right", "side", "driver", "passenger", "part", "parts",
            "replacement", "replaced", "install", "installed", "assy",
            "assembly", "kit", "size", "inch", "quart", "gallon", "liter",
            "bottle",
        }

        def _tokenize(raw: str) -> set:
            cleaned = "".join(ch if ch.isalnum() else " " for ch in str(raw or "").lower())
            return {tok for tok in cleaned.split() if len(tok) >= 3 and tok not in stop_words}

        repair_tokens = _tokenize(repair_text)

        with self.get_connection() as conn:
            cursor = conn.cursor()
            items = cursor.execute("SELECT * FROM inventory").fetchall()

            for item in items:
                item_id = item["id"]
                raw_name = str(item["item_name"])
                item_name = raw_name.lower()
                cur_qty = int(item["quantity"] or 0)
                unit_cost = float(item["unit_cost"] or 0.0) if "unit_cost" in item.keys() else 0.0
                qty_to_deduct = 0
                is_tire_sku = "tire" in item_name or str(item["category"] or "").strip().lower() == "tires"

                if is_tire_sku:
                    if not tire_deducted_once and "tire" in service_types.lower() and tire_count > 0 and cur_qty > 0:
                        mk = vehicle_make.lower()
                        if ("transit" in item_name or "235/65" in item_name) and "ford" in mk:
                            qty_to_deduct = tire_count
                        elif ("ram" in item_name or "promaster" in item_name or "225/75" in item_name) and "ram" in mk:
                            qty_to_deduct = tire_count
                        elif ("sprinter" in item_name or "245/75" in item_name) and "mercedes" in mk:
                            qty_to_deduct = tire_count
                elif repair_tokens:
                    sku_tokens = _tokenize(raw_name)
                    if sku_tokens:
                        overlap = len(sku_tokens & repair_tokens)
                        needed = len(sku_tokens) if len(sku_tokens) <= 2 else 2
                        if overlap >= needed:
                            qty_to_deduct = 1

                if qty_to_deduct > 0 and cur_qty > 0:
                    actual_deduct = min(cur_qty, qty_to_deduct)
                    new_q = max(0, cur_qty - actual_deduct)
                    cursor.execute(
                        "UPDATE inventory SET quantity = ?, updated_at = ? WHERE id = ?",
                        (new_q, ts, item_id),
                    )
                    if is_tire_sku:
                        tire_deducted_once = True

                    payload = self._record_parts_usage_row(
                        cursor=cursor,
                        vehicle_id=vehicle_id,
                        item_name=raw_name,
                        qty_used=actual_deduct,
                        unit_cost=unit_cost,
                        source_type="Service Deduction",
                        usage_date=service_date,
                        invoice_num=invoice_num,
                        notes=f"Auto-deducted via service: {service_types}",
                    )
                    deducted_payloads.append(payload)
                    pending_audits.append((raw_name, cur_qty, new_q))
                    pending_inv_syncs.append({
                        "item_name": raw_name,
                        "category": str(item["category"] or "General"),
                        "quantity": new_q,
                        "unit_cost": unit_cost,
                        "min_threshold": int(item["min_threshold"] or 2),
                        "reorder_link": str(item["reorder_link"] or ""),
                        "notes": str(item["notes"] or ""),
                        "updated_at": ts,
                    })

            conn.commit()

        # Emit audits & enqueue cloud sync strictly after releasing the SQLite write lock
        for raw_name, old_q, new_q in pending_audits:
            self._emit_audit(vehicle_id, f"Inventory: {raw_name}", "quantity", old_q, new_q, action_type="INVENTORY")
        for inv_payload in pending_inv_syncs:
            self.enqueue_mutation("SYNC_INVENTORY", inv_payload["item_name"], inv_payload)
        for payload in deducted_payloads:
            self.enqueue_mutation("LOG_PARTS_USAGE", vehicle_id or payload["item_name"], payload)

        return deducted_payloads

    def export_hive_training_snapshot(self) -> Dict[str, Any]:
        """Direct extraction hook for HIVE agent mirror ingestion."""
        with self.get_connection() as conn:
            vehicles = pd.read_sql_query("SELECT * FROM master_vehicles", conn).to_dict(orient="records")
            services = pd.read_sql_query("SELECT * FROM service_logs ORDER BY id DESC", conn).to_dict(orient="records")
            inventory = pd.read_sql_query("SELECT * FROM inventory", conn).to_dict(orient="records")
            mutations = pd.read_sql_query("SELECT * FROM sync_queue ORDER BY id DESC LIMIT 500", conn).to_dict(orient="records")

        return {
            "snapshot_timestamp": datetime.utcnow().isoformat(),
            "vehicles": vehicles,
            "services": services,
            "inventory": inventory,
            "recent_mutations": mutations
        }