"""
utils/csv_import_engine.py
--------------------------
Standalone CSV ingestion, compound Unit_ID normalization, and local keyword
learning engine for G7 Fleet Portal Desktop.

Handles messy legacy portal exports (UTF-8/CP1252, multi-line browser copy/paste
artifacts, combined Provider+Unit_Number IDs) and maintains a local JSON lexicon
(csv_keyword_rules.json) that learns column aliases, provider prefixes, and
recurring maintenance/part keywords from historical free text.
"""

from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from utils.platform_helper import get_app_data_directory

if TYPE_CHECKING:
    from db_manager import DatabaseManager

from utils.unit_id_helper import (
    DEFAULT_PROVIDER_GROUPS,
    build_provider_alias_map,
    clean_id_text,
    normalize_slug,
    resolve_unit_identifiers,
)


RULES_FILENAME = "csv_keyword_rules.json"

DEFAULT_PROVIDER_GROUPS: Dict[str, List[str]] = {
    "amazon": ["amazon", "amzn", "amz", "dsp"],
    "kingbee": ["kingbee", "king bee", "kb"],
    "merchant": ["merchants", "merchant", "merch", "mer"],
    "uhaul": ["u-haul", "uhaul", "u haul", "uh"],
    "budget": ["budget", "bdg", "bgt"],
    "enterprise": ["enterprise", "ent"],
    "ryder": ["ryder", "ryd"],
    "penske": ["penske", "pnk"],
}

DEFAULT_CATEGORY_KEYWORDS: Dict[str, List[str]] = {
    "A Service": [
        "a service", "service a", "pm a", "pma", "oil change", "oil filter",
        "lube oil", "tire rotation", "rotate tires", "5k", "7.5k", "10k",
    ],
    "B Service": [
        "b service", "service b", "pm b", "pmb", "air filter", "cabin filter",
        "fuel filter", "transmission fluid", "comprehensive", "full service",
    ],
    "Tires": [
        "tire", "tires", "tread", "sidewall", "flat", "puncture", "nail",
        "patch", "plug", "mount", "balance", "alignment", "235/65", "225/75",
        "245/75", "tpms", "valve stem", "spare",
    ],
    "Brakes": [
        "brake", "brakes", "pad", "pads", "rotor", "rotors", "caliper",
        "shoe", "drum", "abs", "squeak", "grinding",
    ],
    "Diagnostics": [
        "diagnostic", "diagnostics", "diag", "check engine", "cel", "obd",
        "code", "codes", "scanner", "scan", "misfire", "sensor", "electrical",
        "wiring", "no start", "intermittent",
    ],
    "Repair / Other": [
        "mirror", "wiper", "wipers", "blade", "headlight", "taillight",
        "tail light", "bulb", "door", "sliding door", "latch", "handle",
        "bumper", "fender", "windshield", "glass", "battery", "alternator",
        "starter", "belt", "hose", "coolant", "radiator", "ac", "a/c", "hvac",
        "step", "camera", "netradyne", "body damage", "tow", "road call",
    ],
}

# Field spec tuples: (internal_key, display_label, default_header_aliases)
CSV_FIELD_SPECS: Dict[str, List[Tuple[str, str, List[str]]]] = {
    "vehicles": [
        ("vehicle_id", "Vehicle ID (Compound)", ["vehicle_id", "vehicle id", "asset id", "asset"]),
        ("unit_id", "Unit ID", ["unit_id", "unit id", "unit", "unit #", "unit#", "van", "van #"]),
        ("unit_number", "Unit Number", ["unit_number", "unit number", "unit num", "unit no", "van number", "van num"]),
        ("provider", "Provider", ["provider", "fleet provider", "leasing", "lease", "company", "source", "owner", "vendor group",]),
        ("vin", "VIN", ["vin", "vin #", "vin number", "vehicle identification number"]),
        ("make", "Make", ["make", "brand", "manufacturer"]),
        ("model", "Model", ["model", "trim", "body"]),
        ("year", "Year", ["year", "yr", "model year"]),
        ("plate", "Plate #", ["plate", "plate #", "license plate", "tag", "license"]),
        ("state", "State", ["state", "plate state", "st"]),
        ("mileage", "Mileage / Odo", ["mileage", "odometer", "odo", "miles", "current miles", "cur mileage"]),
        ("status", "Status", ["status", "state status", "active status", "condition"]),
        ("unit_type", "Unit Type", ["unit_type", "unit type", "type", "class", "size", "vehicle type"]),
        ("return_date", "Return Date", ["return_date", "return date", "lease end", "due back", "exp date"]),
        ("fuel_card_number", "Fuel Card #", ["fuel_card_number", "fuel card", "card #", "card number", "wex"]),
        ("notes", "Notes", ["notes", "note", "comments", "comment", "remarks"]),
    ],
    "service_logs": [
        ("vehicle_id", "Vehicle ID (Compound)", ["vehicle_id", "vehicle id", "asset id", "asset"]),
        ("unit_id", "Unit ID", ["unit_id", "unit id", "unit", "unit #", "unit#", "van", "van #"]),
        ("unit_number", "Unit Number", ["unit_number", "unit number", "unit num", "unit no", "van number", "van num"]),
        ("provider", "Provider", ["provider", "fleet provider", "company", "leasing", "owner"]),
        ("vin", "VIN", ["vin", "vin #", "vin number"]),
        ("date", "Service Date", ["date", "service_date", "service date", "work date", "invoice date", "completed"]),
        ("service_type", "Service Type", ["service_type", "service type", "category", "type", "work type", "job"]),
        ("mileage", "Mileage", ["mileage", "odometer", "odo", "miles", "service mileage"]),
        ("vendor", "Vendor / Shop", ["vendor", "shop", "garage", "repair shop", "location name", "merchant"]),
        ("location", "Location / Address", ["location", "address", "shop address", "site"]),
        ("invoice_num", "Invoice #", ["invoice_num", "invoice #", "invoice", "inv #", "inv", "ro", "ro #", "po #", "ticket"]),
        ("cost", "Total Cost ($)", ["cost", "total", "total cost", "amount", "price", "invoice total", "spend", "charge"]),
        ("payment_route", "Payment Route", ["payment_route", "payment route", "cost type", "paid by", "billing", "payment"]),
        ("issue", "Reported Issue", ["issue", "reported issue", "complaint", "problem", "reason", "symptom"]),
        ("repair", "Repair Performed", ["repair", "repair performed", "work performed", "resolution", "action", "description"]),
        ("notes", "Notes / Description", ["notes", "note", "comments", "details", "summary", "memo"]),
        ("tire_count", "Tires Replaced Qty", ["tire_count", "tire count", "tires replaced", "tire qty", "num tires"]),
        ("tire_positions", "Tire Positions", ["tire_positions", "tire positions", "positions", "corners"]),
        ("tread_df", "Tread DF (/32)", ["tread_df", "df tread", "lf tread", "front left tread"]),
        ("tread_pf", "Tread PF (/32)", ["tread_pf", "pf tread", "rf tread", "front right tread"]),
        ("tread_dr", "Tread DR (/32)", ["tread_dr", "dr tread", "lr tread", "rear left tread"]),
        ("tread_pr", "Tread PR (/32)", ["tread_pr", "pr tread", "rr tread", "rear right tread"]),
        ("brake_front_mm", "Front Brake (mm)", ["brake_front_mm", "front brake mm", "f brake mm"]),
        ("brake_front_pct", "Front Brake (%)", ["brake_front_pct", "front brake %", "f brake %"]),
        ("brake_rear_mm", "Rear Brake (mm)", ["brake_rear_mm", "rear brake mm", "r brake mm"]),
        ("brake_rear_pct", "Rear Brake (%)", ["brake_rear_pct", "rear brake %", "r brake %"]),
        ("rotor_condition", "Rotor Condition", ["rotor_condition", "rotors", "rotor condition"]),
    ],
    "inventory": [
        ("item_name", "Item Name / SKU", [
            "item_name", "item name", "item", "part", "part name", "sku",
            "product", "description", "name",
        ]),
        ("category", "Category", ["category", "cat", "group", "type", "dept"]),
        ("quantity", "Quantity On Hand", ["quantity", "qty", "on hand", "on_hand", "stock", "count", "inv qty"]),
        ("unit_cost", "Unit Cost ($)", ["unit_cost", "unit cost", "cost", "unit price", "price", "each", "ea cost"]),
        ("min_threshold", "Min Threshold", ["min_threshold", "min", "min qty", "reorder point", "threshold", "par"]),
        ("reorder_link", "Reorder URL", ["reorder_link", "reorder url", "url", "link", "buy link", "order link"]),
        ("notes", "Notes", ["notes", "note", "comments", "size", "specs", "bin"]),
    ],
}

_STOP_WORDS: Set[str] = {
    "the", "and", "for", "with", "that", "this", "from", "were", "was", "are",
    "have", "has", "had", "not", "but", "out", "all", "one", "two", "per",
    "new", "old", "due", "got", "put", "did", "off", "back", "into", "over",
    "after", "before", "when", "then", "also", "only", "still", "very", "just",
    "unit", "van", "vans", "vehicle", "fleet", "shop", "work", "done", "good",
    "checked", "check", "inspected", "service", "serviced", "replaced", "replace",
    "installed", "install", "repaired", "repair", "issue", "notes", "note",
    "customer", "driver", "truck", "ford", "transit", "ram", "promaster",
    "mercedes", "sprinter", "amzn", "amazon", "kingbee", "merchant", "uhaul",
    "budget", "enterprise", "none", "yes", "no", "true", "false", "n/a",
}

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\xa0]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


# =====================================================================
# --- 1. CELL CLEANING & PARSING HELPERS ---
# =====================================================================

def clean_text_cell(val: Any) -> str:
    """Strips invisible Unicode, HTML tags, newlines, and multi-line paste artifacts."""
    if val is None:
        return ""
    text = str(val)
    if text.strip().lower() in ("nan", "none", "null"):
        return ""
    text = _ZERO_WIDTH_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _CONTROL_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def clean_vin_value(raw: Any) -> str:
    """Strips whitespace, symbols, and invalid VIN letters (I, O, Q)."""
    cleaned = clean_text_cell(raw).upper()
    return re.sub(r"[^A-HJ-NPR-Z0-9]", "", cleaned)


def parse_int_value(raw: Any, default: int = 0) -> int:
    text = clean_text_cell(raw).replace(",", "")
    if not text:
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return default
    try:
        return int(float(m.group(0)))
    except ValueError:
        return default


def parse_float_value(raw: Any, default: float = 0.0) -> float:
    text = clean_text_cell(raw).replace("$", "").replace(",", "")
    if not text:
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return default
    try:
        return round(float(m.group(0)), 2)
    except ValueError:
        return default


def parse_date_value(raw: Any) -> Tuple[str, bool]:
    """Converts common US/ISO date strings to YYYY-MM-DD. Returns (date_str, parsed_ok)."""
    text = clean_text_cell(raw)
    if not text:
        return "", True
    # Strip trailing time component if present (e.g., '2026-04-12 14:30:00')
    date_part = text.split("T")[0].split(" ")[0].strip()
    formats = (
        "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y",
        "%Y/%m/%d", "%d-%b-%Y", "%d-%b-%y", "%b %d, %Y", "%B %d, %Y",
    )
    for candidate in (date_part, text):
        for fmt in formats:
            try:
                return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d"), True
            except ValueError:
                continue
    return text, False


def _normalize_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean_text_cell(text).lower())


def load_csv_file(filepath: str) -> Tuple[List[str], List[Dict[str, str]], str]:
    """
    Loads a CSV/TSV file robustly across common encodings and delimiters.
    Returns (headers, list_of_row_dicts, encoding_used).
    """
    raw_bytes = Path(filepath).read_bytes()
    decoded = ""
    used_enc = "utf-8-sig"
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            decoded = raw_bytes.decode(enc)
            used_enc = enc
            break
        except UnicodeDecodeError:
            continue
    if not decoded:
        decoded = raw_bytes.decode("latin-1", errors="replace")
        used_enc = "latin-1"

    sample = decoded[:4096]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = "\t" if sample.count("\t") > sample.count(",") else ","

    reader = csv.reader(decoded.splitlines(), delimiter=delimiter)
    raw_headers = next(reader, [])
    headers: List[str] = []
    seen_counts: Counter = Counter()
    for idx, h in enumerate(raw_headers, start=1):
        base = clean_text_cell(h) or f"Column_{idx}"
        seen_counts[base] += 1
        final_h = base if seen_counts[base] == 1 else f"{base}_{seen_counts[base]}"
        headers.append(final_h)

    rows: List[Dict[str, str]] = []
    for raw_row in reader:
        if not raw_row or not any(clean_text_cell(c) for c in raw_row):
            continue
        row_dict: Dict[str, str] = {}
        for i, h in enumerate(headers):
            row_dict[h] = clean_text_cell(raw_row[i]) if i < len(raw_row) else ""
        rows.append(row_dict)

    return headers, rows, used_enc


# =====================================================================
# --- 2. PERSISTENT KEYWORD & ALIAS LEARNER ---
# =====================================================================

class KeywordLearner:
    """Self-healing local JSON rule store that learns headers, provider prefixes, and repair keywords."""

    def __init__(self, rules_path: Optional[Path] = None):
        self.rules_path = Path(rules_path) if rules_path else (get_app_data_directory() / RULES_FILENAME)
        self.rules: Dict[str, Any] = self._default_rules()
        self.load()

    def _default_rules(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "header_aliases": {},
            "provider_aliases": {},
            "category_keywords": {k: list(v) for k, v in DEFAULT_CATEGORY_KEYWORDS.items()},
            "part_aliases": {},
            "ignored_keywords": [],
            "learned_corpus": {},
        }

    def load(self) -> None:
        if not self.rules_path.exists():
            self.save()
            return
        try:
            data = json.loads(self.rules_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults = self._default_rules()
                for key, val in defaults.items():
                    if key not in data or not isinstance(data[key], type(val)):
                        data[key] = val
                self.rules = data
        except (OSError, json.JSONDecodeError):
            self.rules = self._default_rules()

    def save(self) -> None:
        self.rules["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.rules_path.parent.mkdir(parents=True, exist_ok=True)
        self.rules_path.write_text(json.dumps(self.rules, indent=2, sort_keys=True), encoding="utf-8")

    def learn_header_alias(self, field_key: str, raw_header: str) -> None:
        norm = clean_text_cell(raw_header).lower()
        if not norm or not field_key:
            return
        aliases = self.rules.setdefault("header_aliases", {})
        bucket = aliases.setdefault(field_key, [])
        if norm not in bucket:
            bucket.append(norm)
            self.save()

    def learn_provider_alias(self, prefix_token: str, canonical_provider: str) -> None:
        tok = clean_text_cell(prefix_token).lower()
        canon = clean_text_cell(canonical_provider)
        if not tok or not canon:
            return
        self.rules.setdefault("provider_aliases", {})[tok] = canon
        self.save()

    def assign_category_keyword(self, keyword: str, category: str) -> None:
        kw = clean_text_cell(keyword).lower()
        if not kw or not category:
            return
        cats = self.rules.setdefault("category_keywords", {})
        bucket = cats.setdefault(category, [])
        if kw not in [x.lower() for x in bucket]:
            bucket.append(kw)
        self.rules["ignored_keywords"] = [x for x in self.rules.get("ignored_keywords", []) if x.lower() != kw]
        self.save()

    def assign_part_alias(self, phrase: str, sku_name: str) -> None:
        kw = clean_text_cell(phrase).lower()
        sku = clean_text_cell(sku_name)
        if not kw or not sku:
            return
        self.rules.setdefault("part_aliases", {})[kw] = sku
        self.rules["ignored_keywords"] = [x for x in self.rules.get("ignored_keywords", []) if x.lower() != kw]
        self.save()

    def ignore_keyword(self, keyword: str) -> None:
        kw = clean_text_cell(keyword).lower()
        if not kw:
            return
        ignored = self.rules.setdefault("ignored_keywords", [])
        if kw not in [x.lower() for x in ignored]:
            ignored.append(kw)
            self.save()

    def get_mapped_keywords(self) -> Set[str]:
        mapped: Set[str] = set()
        for kw_list in self.rules.get("category_keywords", {}).values():
            mapped.update(str(k).lower() for k in kw_list)
        mapped.update(str(k).lower() for k in self.rules.get("part_aliases", {}).keys())
        mapped.update(str(k).lower() for k in self.rules.get("ignored_keywords", []))
        return mapped

    def extract_keywords(self, text: str) -> List[str]:
        """Extracts meaningful unigrams and bigrams from free-text maintenance notes."""
        cleaned = clean_text_cell(text).lower()
        if not cleaned:
            return []
        tokens = [
            tok for tok in re.findall(r"[a-z0-9/]+", cleaned)
            if len(tok) >= 3 and not tok.isdigit() and tok not in _STOP_WORDS
        ]
        if not tokens:
            return []
        ignored = {x.lower() for x in self.rules.get("ignored_keywords", [])}
        found: List[str] = []
        seen: Set[str] = set()

        for tok in tokens:
            if tok not in ignored and tok not in seen:
                seen.add(tok)
                found.append(tok)

        for i in range(len(tokens) - 1):
            bg = f"{tokens[i]} {tokens[i + 1]}"
            if bg not in ignored and bg not in seen:
                seen.add(bg)
                found.append(bg)

        return found

    def suggest_service_type(self, text: str) -> Tuple[str, List[str]]:
        """Matches free text against learned category_keywords to propose a Service Type."""
        cleaned = clean_text_cell(text).lower()
        if not cleaned:
            return "", []

        scores: Dict[str, int] = defaultdict(int)
        matched_by_cat: Dict[str, List[str]] = defaultdict(list)

        for cat, kw_list in self.rules.get("category_keywords", {}).items():
            for kw in kw_list:
                norm_kw = str(kw).strip().lower()
                if not norm_kw:
                    continue
                pattern = r"(?<![a-z0-9])" + re.escape(norm_kw) + r"(?![a-z0-9])"
                if re.search(pattern, cleaned):
                    weight = 2 if " " in norm_kw else 1
                    scores[cat] += weight
                    matched_by_cat[cat].append(norm_kw)

        if not scores:
            return "", []
        best_cat = max(scores.items(), key=lambda kv: (kv[1], kv[0] != "Repair / Other"))[0]
        return best_cat, matched_by_cat[best_cat]

    def suggest_part_aliases(self, text: str) -> List[str]:
        cleaned = clean_text_cell(text).lower()
        if not cleaned:
            return []
        hits: List[str] = []
        for phrase, sku in self.rules.get("part_aliases", {}).items():
            pattern = r"(?<![a-z0-9])" + re.escape(str(phrase).lower()) + r"(?![a-z0-9])"
            if re.search(pattern, cleaned):
                hits.append(str(sku))
        return list(dict.fromkeys(hits))

    def learn_from_texts(self, pairs: List[Tuple[str, str]]) -> int:
        """Ingests (free_text, category_label) pairs into learned_corpus and saves."""
        corpus = self.rules.setdefault("learned_corpus", {})
        today = datetime.now().strftime("%Y-%m-%d")
        touched = 0

        for raw_text, cat_label in pairs:
            keywords = self.extract_keywords(raw_text)
            clean_cat = clean_text_cell(cat_label)
            for kw in keywords:
                entry = corpus.get(kw)
                if not isinstance(entry, dict):
                    entry = {"count": 0, "categories": {}, "last_seen": today}
                    corpus[kw] = entry
                entry["count"] = int(entry.get("count", 0)) + 1
                entry["last_seen"] = today
                if clean_cat:
                    cat_map = entry.setdefault("categories", {})
                    cat_map[clean_cat] = int(cat_map.get(clean_cat, 0)) + 1
                touched += 1

        if touched:
            self.save()
        return touched

    def get_discoveries(self, min_count: int = 1, limit: int = 120) -> List[Dict[str, Any]]:
        """Returns recurring unmapped phrases ranked by frequency for human review."""
        mapped = self.get_mapped_keywords()
        corpus = self.rules.get("learned_corpus", {})
        items: List[Dict[str, Any]] = []

        for phrase, meta in corpus.items():
            if not isinstance(meta, dict):
                continue
            low_phrase = str(phrase).lower()
            if low_phrase in mapped:
                continue
            cnt = int(meta.get("count", 0))
            if cnt < min_count:
                continue
            cats = meta.get("categories", {}) or {}
            top_cat = max(cats.items(), key=lambda kv: kv[1])[0] if cats else ""
            items.append({
                "phrase": phrase,
                "count": cnt,
                "top_category": top_cat,
                "last_seen": str(meta.get("last_seen", "")),
            })

        items.sort(key=lambda x: (-x["count"], -len(x["phrase"]), x["phrase"]))
        return items[:limit]


# =====================================================================
# --- 3. HEADER DETECTION & COMPOUND UNIT_ID SPLITTER ---
# =====================================================================

def detect_dataset_type(headers: List[str]) -> str:
    """Guesses whether a CSV contains vehicles, service_logs, or inventory rows."""
    low_headers = {clean_text_cell(h).lower() for h in headers}
    scores = {
        "vehicles": 0,
        "service_logs": 0,
        "inventory": 0,
    }
    hints = {
        "vehicles": {"vin", "plate", "plate #", "make", "model", "return date", "return_date", "fuel card"},
        "service_logs": {"invoice", "invoice #", "invoice_num", "vendor", "service type", "service_type", "repair", "issue", "tread_df", "ro #", "cost"},
        "inventory": {"item_name", "item name", "sku", "quantity", "qty", "unit_cost", "unit cost", "min_threshold", "reorder_link", "on hand"},
    }
    for ds_type, kw_set in hints.items():
        for h in low_headers:
            if h in kw_set or any(kw in h for kw in kw_set):
                scores[ds_type] += 1

    best = max(scores.items(), key=lambda kv: kv[1])
    return best[0] if best[1] > 0 else "service_logs"


def auto_map_headers(
    headers: List[str],
    dataset_type: str,
    learner: KeywordLearner,
) -> Dict[str, str]:
    """Maps CSV column names -> portal internal field keys using defaults + learned aliases."""
    specs = CSV_FIELD_SPECS.get(dataset_type, [])
    learned = learner.rules.get("header_aliases", {})
    mapping: Dict[str, str] = {}
    used_fields: Set[str] = set()

    # Pass 1: exact alias matches (learned aliases take priority)
    for col in headers:
        norm = clean_text_cell(col).lower()
        matched_key = ""
        for field_key, _, default_aliases in specs:
            if field_key in used_fields:
                continue
            combined = [str(a).lower() for a in learned.get(field_key, [])] + [a.lower() for a in default_aliases]
            if norm in combined:
                matched_key = field_key
                break
        if matched_key:
            mapping[col] = matched_key
            used_fields.add(matched_key)

    # Pass 2: loose substring matches for unmapped headers
    for col in headers:
        if col in mapping:
            continue
        norm = clean_text_cell(col).lower()
        for field_key, _, default_aliases in specs:
            if field_key in used_fields:
                continue
            if any(len(a) >= 4 and a.lower() in norm for a in default_aliases):
                mapping[col] = field_key
                used_fields.add(field_key)
                break

    return mapping


def build_existing_fleet_index(db: DatabaseManager) -> Dict[str, Any]:
    """Indexes master_vehicles so CSV imports reuse exact existing IDs and provider casing."""
    by_vehicle_id: Dict[str, Dict[str, Any]] = {}
    by_vin: Dict[str, Dict[str, Any]] = {}
    by_group_unit: Dict[Tuple[str, str], Dict[str, Any]] = {}
    by_unit_only: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    provider_counts: Dict[str, Counter] = defaultdict(Counter)

    alias_lookup = _build_static_alias_map()

    with db.get_connection() as conn:
        rows = conn.execute("SELECT * FROM master_vehicles").fetchall()
        for r in rows:
            d = dict(r)
            vid = clean_text_cell(d.get("vehicle_id"))
            uid = clean_text_cell(d.get("unit_id")) or (vid.split("_")[-1] if "_" in vid else vid)
            prov = clean_text_cell(d.get("provider"))
            vin = clean_vin_value(d.get("vin"))

            if vid:
                by_vehicle_id[vid.lower()] = d
            if vin:
                by_vin[vin] = d

            uid_norm = uid.lstrip("0").lower() or uid.lower()
            if uid_norm:
                by_unit_only[uid_norm].append(d)

            if prov:
                p_low = prov.lower()
                grp = alias_lookup.get(p_low, _normalize_slug(p_low))
                provider_counts[grp][prov] += 1
                if uid_norm:
                    by_group_unit[(grp, uid_norm)] = d

    provider_display_by_group: Dict[str, str] = {
        grp: cnt.most_common(1)[0][0]
        for grp, cnt in provider_counts.items()
        if cnt
    }

    return {
        "by_vehicle_id": by_vehicle_id,
        "by_vin": by_vin,
        "by_group_unit": by_group_unit,
        "by_unit_only": by_unit_only,
        "provider_display_by_group": provider_display_by_group,
    }


def _build_static_alias_map(learner: Optional[KeywordLearner] = None) -> Dict[str, str]:
    return build_provider_alias_map(
        provider_aliases=(learner.rules.get("provider_aliases", {}) if learner else None)
    )


def split_compound_unit_id(
    raw_unit: str,
    raw_provider: str,
    learner: KeywordLearner,
    fleet_index: Optional[Dict[str, Any]] = None,
    raw_vin: str = "",
    raw_vehicle_id: str = "",
    raw_unit_number: str = "",
) -> Dict[str, Any]:
    """Delegates Unit_ID / Vehicle_ID / Unit_Number splitting to utils.unit_id_helper."""
    return resolve_unit_identifiers(
        unit_id=raw_unit,
        vehicle_id=raw_vehicle_id,
        unit_number=raw_unit_number,
        provider=raw_provider,
        provider_aliases=learner.rules.get("provider_aliases", {}),
        fleet_index=fleet_index,
        raw_vin=raw_vin,
    )


# =====================================================================
# --- 4. DRY-RUN PREVIEW BUILDER ---
# =====================================================================

def _extract_mapped_row(raw_row: Dict[str, str], col_map: Dict[str, str]) -> Dict[str, str]:
    extracted: Dict[str, str] = {}
    for csv_col, field_key in col_map.items():
        if not field_key:
            continue
        val = clean_text_cell(raw_row.get(csv_col, ""))
        if val:
            if field_key in extracted:
                extracted[field_key] = f"{extracted[field_key]} | {val}"
            else:
                extracted[field_key] = val
    return extracted


def preview_csv_import(
    dataset_type: str,
    rows: List[Dict[str, str]],
    col_map: Dict[str, str],
    db: DatabaseManager,
    learner: KeywordLearner,
    update_existing: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    Validates and normalizes every CSV row in dry-run mode without writing to SQLite.
    Returns (preview_records, status_counts).
    """
    fleet_index = build_existing_fleet_index(db)
    preview: List[Dict[str, Any]] = []
    counts = {"READY": 0, "UPDATE": 0, "SKIP": 0, "WARN": 0, "ERROR": 0}

    # Pre-index existing inventory and service logs for duplicate detection
    existing_inv: Dict[str, Dict[str, Any]] = {}
    existing_svc_keys: Set[Tuple[str, ...]] = set()
    with db.get_connection() as conn:
        for r in conn.execute("SELECT * FROM inventory").fetchall():
            existing_inv[clean_text_cell(r["item_name"]).lower()] = dict(r)
        for r in conn.execute(
            "SELECT vehicle_id, date, invoice_num, service_type, mileage, cost FROM service_logs"
        ).fetchall():
            vid = clean_text_cell(r["vehicle_id"]).lower()
            dt = clean_text_cell(r["date"])
            inv = clean_text_cell(r["invoice_num"]).lower()
            c_val = f"{parse_float_value(r['cost']):.2f}"
            existing_svc_keys.add((vid, dt, inv, c_val))
            if not inv or inv == "in-house":
                existing_svc_keys.add((vid, dt, clean_text_cell(r["service_type"]).lower(), str(parse_int_value(r["mileage"])), c_val))

    for idx, raw_row in enumerate(rows, start=2):
        vals = _extract_mapped_row(raw_row, col_map)
        msgs: List[str] = []
        status = "READY"
        keywords: List[str] = []

        if dataset_type == "vehicles":
            split = split_compound_unit_id(
                raw_unit=vals.get("unit_id", ""),
                raw_provider=vals.get("provider", ""),
                learner=learner,
                fleet_index=fleet_index,
                raw_vin=vals.get("vin", ""),
                raw_vehicle_id=vals.get("vehicle_id", ""),
                raw_unit_number=vals.get("unit_number", ""),
            )
            msgs.extend(split["notes"])
            vin_clean = clean_vin_value(vals.get("vin", ""))
            if vals.get("vin") and len(vin_clean) != 17:
                msgs.append(f"VIN length {len(vin_clean)} (expected 17)")
                status = "WARN"

            ret_date, dt_ok = parse_date_value(vals.get("return_date", ""))
            if vals.get("return_date") and not dt_ok:
                msgs.append(f"Unparsed return date '{vals['return_date']}'")
                status = "WARN"

            if not split["unit_id"] and not vin_clean:
                status = "ERROR"
                msgs.append("Missing both Unit ID and VIN")
            elif split["conflict"]:
                status = "WARN"
            elif split["matched_existing"]:
                status = "UPDATE" if update_existing else "SKIP"
                if not update_existing:
                    msgs.append("Already in Fleet (enable 'Update Existing' to overwrite)")

            parsed = {
                "vehicle_id": split["vehicle_id"],
                "unit_id": split["unit_id"],
                "provider": split["provider"] or "Unknown",
                "vin": vin_clean,
                "make": vals.get("make", ""),
                "model": vals.get("model", ""),
                "year": vals.get("year", ""),
                "plate": vals.get("plate", ""),
                "state": vals.get("state", "").upper()[:2],
                "mileage": parse_int_value(vals.get("mileage", "0")),
                "status": vals.get("status", "") or "Active",
                "unit_type": vals.get("unit_type", "") or "Fleet",
                "return_date": ret_date,
                "fuel_card_number": vals.get("fuel_card_number", ""),
                "notes": vals.get("notes", ""),
            }
            if parsed["notes"]:
                keywords = learner.extract_keywords(parsed["notes"])

            preview.append({
                "row_num": idx,
                "status": status,
                "raw_unit": split["raw_unit"],
                "provider": parsed["provider"],
                "unit_id": parsed["unit_id"],
                "vehicle_id": parsed["vehicle_id"],
                "parsed": parsed,
                "text_for_learning": parsed["notes"],
                "category_for_learning": "",
                "keywords": keywords,
                "messages": msgs,
            })

        elif dataset_type == "service_logs":
            split = split_compound_unit_id(
                raw_unit=vals.get("unit_id", ""),
                raw_provider=vals.get("provider", ""),
                learner=learner,
                fleet_index=fleet_index,
                raw_vin=vals.get("vin", ""),
                raw_vehicle_id=vals.get("vehicle_id", ""),
                raw_unit_number=vals.get("unit_number", ""),
            )
            msgs.extend(split["notes"])
            svc_date, dt_ok = parse_date_value(vals.get("date", ""))
            if not svc_date:
                status = "ERROR"
                msgs.append("Missing Service Date")
            elif not dt_ok:
                status = "WARN"
                msgs.append(f"Unparsed date '{vals.get('date', '')}'")

            issue_txt = vals.get("issue", "")
            repair_txt = vals.get("repair", "")
            notes_txt = vals.get("notes", "")
            combined_text = " ".join(x for x in (vals.get("service_type", ""), issue_txt, repair_txt, notes_txt) if x)
            keywords = learner.extract_keywords(combined_text)

            svc_type = vals.get("service_type", "")
            if not svc_type and combined_text:
                guessed_cat, hits = learner.suggest_service_type(combined_text)
                if guessed_cat:
                    svc_type = guessed_cat
                    msgs.append(f"Auto-tagged '{guessed_cat}' via keywords: {', '.join(hits[:4])}")
                else:
                    svc_type = "Repair / Other"
                    msgs.append("No category match; defaulted to 'Repair / Other'")

            part_hits = learner.suggest_part_aliases(combined_text)
            if part_hits:
                msgs.append(f"Matched part alias: {', '.join(part_hits)}")

            inv_num = vals.get("invoice_num", "") or "LEGACY"
            cost_val = parse_float_value(vals.get("cost", "0"))
            mileage_val = parse_int_value(vals.get("mileage", "0"))

            if not split["unit_id"] and not split["matched_existing"]:
                status = "ERROR"
                msgs.append("Missing Unit ID")
            elif not split["matched_existing"] and status == "READY":
                status = "WARN"
                msgs.append(f"Unit '{split['vehicle_id']}' not in current fleet roster")
            elif split["conflict"] and status != "ERROR":
                status = "WARN"

            dup_key = (split["vehicle_id"].lower(), svc_date, inv_num.lower(), f"{cost_val:.2f}")
            dup_key_no_inv = (split["vehicle_id"].lower(), svc_date, svc_type.lower(), str(mileage_val), f"{cost_val:.2f}")
            if status in ("READY", "WARN") and (dup_key in existing_svc_keys or dup_key_no_inv in existing_svc_keys):
                status = "SKIP"
                msgs.append("Duplicate service log already exists")

            full_notes_parts: List[str] = []
            if issue_txt:
                full_notes_parts.append(f"ISSUE: {issue_txt}")
            if repair_txt:
                full_notes_parts.append(f"REPAIR: {repair_txt}")
            if notes_txt:
                full_notes_parts.append(notes_txt)

            parsed = {
                "vehicle_id": split["vehicle_id"],
                "vin": clean_vin_value(vals.get("vin", "")) or clean_vin_value((split["existing_row"] or {}).get("vin", "")),
                "date": svc_date,
                "service_type": svc_type or "Repair / Other",
                "mileage": mileage_val,
                "vendor": vals.get("vendor", "") or "Legacy Import",
                "location": vals.get("location", "") or "Commercial Shop",
                "invoice_num": inv_num,
                "cost": cost_val,
                "payment_route": vals.get("payment_route", "") or "Provider",
                "notes": "\n".join(full_notes_parts),
                "tire_count": parse_int_value(vals.get("tire_count", "0")),
                "tire_positions": vals.get("tire_positions", "") or "N/A",
                "tread_df": parse_int_value(vals.get("tread_df", "0")),
                "tread_pf": parse_int_value(vals.get("tread_pf", "0")),
                "tread_dr": parse_int_value(vals.get("tread_dr", "0")),
                "tread_pr": parse_int_value(vals.get("tread_pr", "0")),
                "brake_front_mm": parse_int_value(vals.get("brake_front_mm", "0")),
                "brake_front_pct": parse_int_value(vals.get("brake_front_pct", "0")),
                "brake_rear_mm": parse_int_value(vals.get("brake_rear_mm", "0")),
                "brake_rear_pct": parse_int_value(vals.get("brake_rear_pct", "0")),
                "rotor_condition": vals.get("rotor_condition", "") or "Good",
            }
            existing_svc_keys.add(dup_key)

            preview.append({
                "row_num": idx,
                "status": status,
                "raw_unit": split["raw_unit"],
                "provider": split["provider"],
                "unit_id": split["unit_id"],
                "vehicle_id": split["vehicle_id"],
                "parsed": parsed,
                "text_for_learning": combined_text,
                "category_for_learning": parsed["service_type"],
                "keywords": keywords,
                "messages": msgs,
            })

        else:  # inventory
            item_name = vals.get("item_name", "")
            if not item_name:
                status = "ERROR"
                msgs.append("Missing Item Name / SKU")
            notes_txt = vals.get("notes", "")
            combined_text = f"{item_name} {notes_txt}".strip()
            keywords = learner.extract_keywords(combined_text)

            category = vals.get("category", "")
            if not category:
                low_n = combined_text.lower()
                if "tire" in low_n or any(s in low_n for s in ("235/65", "225/75", "245/75")):
                    category = "Tires"
                elif any(s in low_n for s in ("oil", "coolant", "fluid", "washer", "def")):
                    category = "Fluids"
                elif any(s in low_n for s in ("tool", "jack", "wrench", "gauge")):
                    category = "Tools"
                else:
                    category = "Parts"
                msgs.append(f"Auto-categorized as '{category}'")

            unit_cost = parse_float_value(vals.get("unit_cost", "0"))
            if status == "READY" and unit_cost <= 0.0:
                msgs.append("Unit Cost is $0.00 (enter real cost for Cost Center accuracy)")

            existing_row = existing_inv.get(item_name.lower()) if item_name else None
            if existing_row:
                status = "UPDATE" if update_existing else "SKIP"
                if not update_existing:
                    msgs.append("SKU already exists (enable 'Update Existing' to overwrite)")

            parsed = {
                "item_name": item_name,
                "category": category,
                "quantity": max(0, parse_int_value(vals.get("quantity", "0"))),
                "unit_cost": unit_cost,
                "min_threshold": max(1, parse_int_value(vals.get("min_threshold", "2"), 2)),
                "reorder_link": vals.get("reorder_link", ""),
                "notes": notes_txt,
            }
            if existing_row:
                parsed["id"] = existing_row["id"]

            preview.append({
                "row_num": idx,
                "status": status,
                "raw_unit": item_name,
                "provider": category,
                "unit_id": str(parsed["quantity"]),
                "vehicle_id": f"${unit_cost:,.2f}",
                "parsed": parsed,
                "text_for_learning": combined_text,
                "category_for_learning": category,
                "keywords": keywords,
                "messages": msgs,
            })

        counts[status] = counts.get(status, 0) + 1

    return preview, counts