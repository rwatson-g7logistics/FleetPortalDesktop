"""
utils/unit_id_helper.py
-----------------------
Dependency-free canonical Unit_ID / Vehicle_ID / Unit_Number normalizer for
G7 Fleet Portal Desktop.

Contract for the new build:
- unit_id    -> stripped unit number only (MasterSheet Column A, no provider prefix)
- provider   -> canonical provider display name (MasterSheet Column B)
- vehicle_id -> single compound key '<provider_slug>_<unit_id>' (SQLite & logs)
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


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

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\xa0]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HASH_PREFIX_RE = re.compile(r"^#[\s_\-]*")
_NOISE_WORD_RE = re.compile(
    r"^(?:unit|van|truck|veh|vehicle|asset|num|number|no)[\s_\-/:.#]+",
    re.IGNORECASE,
)
_TRAILING_PAREN_RE = re.compile(r"^(.+?)\s*\(([^)]+)\)\s*$")
_TRAILING_DELIM_RE = re.compile(r"^(.+?)[\s_\-/:]+([A-Za-z][A-Za-z0-9\s\-']*)$")


def clean_id_text(val: Any) -> str:
    """Strips invisible Unicode, HTML tags, newlines, and extra spaces."""
    if val is None:
        return ""
    text = str(val)
    if text.strip().lower() in ("nan", "none", "null"):
        return ""
    text = _ZERO_WIDTH_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _CONTROL_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_slug(text: str) -> str:
    """Collapses text to lowercase alphanumeric slug characters."""
    return re.sub(r"[^a-z0-9]+", "", clean_id_text(text).lower())


def clean_vin_value(raw: Any) -> str:
    """Strips whitespace, symbols, and invalid VIN characters (I, O, Q)."""
    return re.sub(r"[^A-HJ-NPR-Z0-9]", "", clean_id_text(raw).upper())


def build_provider_alias_map(
    provider_aliases: Optional[Dict[str, str]] = None,
    extra_providers: Optional[Iterable[str]] = None,
) -> Dict[str, str]:
    """Builds lowercase alias token -> canonical provider group lookup."""
    alias_to_group: Dict[str, str] = {}
    for grp, tokens in DEFAULT_PROVIDER_GROUPS.items():
        for tok in tokens:
            t_low = tok.strip().lower()
            alias_to_group[t_low] = grp
            alias_to_group.setdefault(normalize_slug(t_low), grp)

    if provider_aliases:
        for tok, canon in provider_aliases.items():
            tok_low = clean_id_text(tok).lower()
            canon_low = clean_id_text(canon).lower()
            if tok_low and canon_low:
                grp = alias_to_group.get(canon_low) or alias_to_group.get(
                    normalize_slug(canon_low), normalize_slug(canon_low)
                )
                alias_to_group[tok_low] = grp
                alias_to_group.setdefault(normalize_slug(tok_low), grp)

    if extra_providers:
        for prov in extra_providers:
            p_low = clean_id_text(prov).lower()
            if not p_low:
                continue
            p_slug = normalize_slug(p_low)
            grp = alias_to_group.get(p_low) or alias_to_group.get(p_slug) or p_slug
            if grp:
                alias_to_group.setdefault(p_low, grp)
                alias_to_group.setdefault(p_slug, grp)

    return alias_to_group


def _token_to_regex(token: str) -> str:
    parts = [re.escape(p) for p in re.split(r"[\s_\-]+", token.strip()) if p]
    return r"[\s_\-]*".join(parts)


def strip_provider_prefix(
    raw_value: Any,
    known_provider: str = "",
    provider_aliases: Optional[Dict[str, str]] = None,
    extra_providers: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """
    Strips leading/trailing provider prefixes and noise tokens ('Unit #', 'Van', etc.)
    from any Unit_ID, Vehicle_ID, or Unit_Number string.
    """
    orig = clean_id_text(raw_value)
    if not orig:
        return {
            "raw": "",
            "unit_id": "",
            "prefixes": [],
            "groups": [],
            "removed_duplicate_prefix": False,
        }

    extras = list(extra_providers or [])
    if known_provider:
        extras.append(known_provider)
    alias_to_group = build_provider_alias_map(provider_aliases, extras)

    # Sort longest token first so 'amazon' / 'u-haul' match before 'amz' / 'uh'
    sorted_tokens = sorted(
        (t for t in alias_to_group.keys() if t),
        key=lambda t: (len(normalize_slug(t)), len(t)),
        reverse=True,
    )
    compiled_patterns: List[Tuple[str, str, str, re.Pattern, re.Pattern]] = []
    for tok in sorted_tokens:
        pat = _token_to_regex(tok)
        if not pat:
            continue
        compiled_patterns.append((
            tok,
            alias_to_group[tok],
            normalize_slug(tok),
            re.compile(rf"^({pat})[\s_\-/:.#]+", re.IGNORECASE),
            re.compile(rf"^({pat})(?=\d)", re.IGNORECASE),
        ))

    working = orig
    stripped_prefixes: List[str] = []
    stripped_groups: List[str] = []

    for _ in range(6):
        progressed = False

        m_hash = _HASH_PREFIX_RE.match(working)
        if m_hash and working[m_hash.end():].strip():
            working = working[m_hash.end():].strip()
            progressed = True
            continue

        for _, grp, tok_slug, delim_re, glued_re in compiled_patterns:
            m_delim = delim_re.match(working)
            if m_delim:
                rest = working[m_delim.end():].strip()
                if rest:
                    stripped_prefixes.append(m_delim.group(1).strip())
                    stripped_groups.append(grp)
                    working = rest
                    progressed = True
                    break

            if len(tok_slug) >= 2:
                m_glued = glued_re.match(working)
                if m_glued:
                    rest = working[m_glued.end():].strip()
                    if rest:
                        stripped_prefixes.append(m_glued.group(1).strip())
                        stripped_groups.append(grp)
                        working = rest
                        progressed = True
                        break

        if progressed:
            continue

        m_noise = _NOISE_WORD_RE.match(working)
        if m_noise:
            rest = working[m_noise.end():].strip()
            if rest:
                working = rest
                progressed = True

        if not progressed:
            break

    # Handle trailing parenthetical provider: e.g. '101 (AMZN)'
    m_paren = _TRAILING_PAREN_RE.match(working)
    if m_paren:
        head = m_paren.group(1).strip()
        tail = m_paren.group(2).strip()
        tail_grp = alias_to_group.get(tail.lower()) or alias_to_group.get(normalize_slug(tail))
        if head and tail_grp:
            stripped_prefixes.append(tail)
            stripped_groups.append(tail_grp)
            working = head

    # Handle trailing delimited provider when head has digits: e.g. '402 - KB'
    m_tail = _TRAILING_DELIM_RE.match(working)
    if m_tail:
        head = m_tail.group(1).strip()
        tail = m_tail.group(2).strip()
        tail_grp = alias_to_group.get(tail.lower()) or alias_to_group.get(normalize_slug(tail))
        if head and tail_grp and any(ch.isdigit() for ch in head):
            stripped_prefixes.append(tail)
            stripped_groups.append(tail_grp)
            working = head

    working = working.strip(" _-/:").lstrip("#").strip()

    return {
        "raw": orig,
        "unit_id": working,
        "prefixes": stripped_prefixes,
        "groups": stripped_groups,
        "removed_duplicate_prefix": len(stripped_groups) > 1,
    }


def resolve_unit_identifiers(
    unit_id: str = "",
    vehicle_id: str = "",
    unit_number: str = "",
    provider: str = "",
    provider_aliases: Optional[Dict[str, str]] = None,
    extra_providers: Optional[Iterable[str]] = None,
    fleet_index: Optional[Dict[str, Any]] = None,
    raw_vin: str = "",
) -> Dict[str, Any]:
    """
    Checks Unit_ID, Vehicle_ID, Unit_Number, and Provider together, strips provider
    prefixes from all three, detects mismatches, matches existing fleet rows when
    fleet_index is supplied, and returns the canonical (provider, unit_id, vehicle_id).
    """
    orig_p = clean_id_text(provider)
    cleaned_vin = clean_vin_value(raw_vin)
    display_by_group: Dict[str, str] = (fleet_index or {}).get("provider_display_by_group", {})

    extras: List[str] = list(extra_providers or [])
    extras.extend(display_by_group.values())
    if orig_p:
        extras.append(orig_p)

    alias_to_group = build_provider_alias_map(provider_aliases, extras)

    # Check in precedence order: explicit unit_number -> unit_id -> vehicle_id
    field_specs = [
        ("unit_number", clean_id_text(unit_number)),
        ("unit_id", clean_id_text(unit_id)),
        ("vehicle_id", clean_id_text(vehicle_id)),
    ]

    parsed_fields: List[Tuple[str, Dict[str, Any]]] = []
    notes: List[str] = []
    conflict = False

    for fname, fval in field_specs:
        if not fval:
            continue
        res = strip_provider_prefix(fval, orig_p, provider_aliases, extras)
        parsed_fields.append((fname, res))
        if res["removed_duplicate_prefix"]:
            notes.append(f"Removed duplicate prefix in {fname} '{fval}' -> '{res['unit_id']}'")
        elif res["prefixes"]:
            notes.append(
                f"Stripped prefix '{res['prefixes'][0]}' from {fname} '{fval}' -> '{res['unit_id']}'"
            )

    col_group = ""
    if orig_p:
        col_group = alias_to_group.get(orig_p.lower()) or alias_to_group.get(
            normalize_slug(orig_p), normalize_slug(orig_p)
        )

    prefix_pairs: List[Tuple[str, str]] = []
    for _, res in parsed_fields:
        for raw_pref, grp in zip(res["prefixes"], res["groups"]):
            prefix_pairs.append((raw_pref, grp))

    if col_group:
        for raw_pref, grp in prefix_pairs:
            if grp != col_group:
                conflict = True
                notes.append(
                    f"Prefix '{raw_pref}' conflicts with Provider column '{orig_p}'"
                )
                break
    elif prefix_pairs:
        first_grp = prefix_pairs[0][1]
        for raw_pref, grp in prefix_pairs[1:]:
            if grp != first_grp:
                conflict = True
                notes.append(
                    f"Conflicting prefixes found: '{prefix_pairs[0][0]}' vs '{raw_pref}'"
                )
                break

    distinct_norms: List[str] = []
    for _, res in parsed_fields:
        uid_val = res["unit_id"]
        if not uid_val:
            continue
        norm = uid_val.lstrip("0").lower() or uid_val.lower()
        if norm not in distinct_norms:
            distinct_norms.append(norm)
    if len(distinct_norms) > 1:
        conflict = True
        notes.append(f"Unit number mismatch across ID columns: {distinct_norms}")

    clean_uid = ""
    for _, res in parsed_fields:
        if res["unit_id"]:
            clean_uid = res["unit_id"]
            break

    final_group = col_group or (prefix_pairs[0][1] if prefix_pairs else "")
    if final_group in display_by_group:
        final_provider = display_by_group[final_group]
    elif orig_p:
        final_provider = orig_p
    elif prefix_pairs:
        first_pref = prefix_pairs[0][0]
        final_provider = first_pref.upper() if len(first_pref) <= 4 else first_pref.title()
    else:
        final_provider = ""

    raw_vid = clean_id_text(vehicle_id)
    raw_uid = clean_id_text(unit_id)
    raw_unum = clean_id_text(unit_number)
    raw_display = " / ".join(dict.fromkeys(x for x in (raw_vid, raw_uid, raw_unum) if x))

    # Match against existing fleet_index when available
    matched_row: Optional[Dict[str, Any]] = None
    match_reason = ""
    if fleet_index:
        uid_norm = clean_uid.lstrip("0").lower() or clean_uid.lower()
        for candidate in (raw_vid, raw_uid, raw_unum):
            if candidate and candidate.lower() in fleet_index["by_vehicle_id"]:
                matched_row = fleet_index["by_vehicle_id"][candidate.lower()]
                match_reason = "exact vehicle_id"
                break
        if not matched_row and final_group and uid_norm and (final_group, uid_norm) in fleet_index["by_group_unit"]:
            matched_row = fleet_index["by_group_unit"][(final_group, uid_norm)]
            match_reason = "provider + unit #"
        if not matched_row and cleaned_vin and cleaned_vin in fleet_index["by_vin"]:
            matched_row = fleet_index["by_vin"][cleaned_vin]
            match_reason = "VIN match"
        if not matched_row and uid_norm and len(fleet_index["by_unit_only"].get(uid_norm, [])) == 1 and not conflict:
            matched_row = fleet_index["by_unit_only"][uid_norm][0]
            match_reason = "unique unit #"

    if matched_row:
        canonical_vid = clean_id_text(matched_row.get("vehicle_id"))
        final_provider = clean_id_text(matched_row.get("provider")) or final_provider
        clean_uid = clean_id_text(matched_row.get("unit_id")) or clean_uid
        if match_reason != "exact vehicle_id":
            notes.append(f"Matched existing unit '{canonical_vid}' ({match_reason})")
    elif not clean_uid:
        canonical_vid = ""
    else:
        uid_norm = clean_uid.lstrip("0").lower() or clean_uid.lower()
        preserved = ""
        # Preserve an existing single-prefix compound key (e.g. 'amzn_101' when provider='Amazon')
        if raw_vid and raw_vid.count("_") == 1:
            p_part, u_part = raw_vid.split("_", 1)
            p_grp = alias_to_group.get(p_part.lower()) or alias_to_group.get(normalize_slug(p_part))
            u_norm = u_part.lstrip("0").lower() or u_part.lower()
            if final_group and p_grp == final_group and u_norm == uid_norm:
                preserved = f"{normalize_slug(p_part)}_{u_part.strip().lower()}"

        if preserved:
            canonical_vid = preserved
        else:
            prov_slug = normalize_slug(final_provider) or "unit"
            uid_slug = re.sub(r"[^a-z0-9]+", "", clean_uid.lower()) or "unknown"
            canonical_vid = f"{prov_slug}_{uid_slug}"

    return {
        "raw_unit": raw_display,
        "provider": final_provider,
        "unit_id": clean_uid,
        "vehicle_id": canonical_vid,
        "matched_existing": matched_row is not None,
        "existing_row": matched_row,
        "conflict": conflict,
        "notes": notes,
    }


def build_lookup_keys(
    vehicle_id: str = "",
    unit_id: str = "",
    provider: str = "",
    provider_aliases: Optional[Dict[str, str]] = None,
    include_bare_unit: bool = True,
) -> Tuple[str, ...]:
    """
    Returns deduplicated lowercase vehicle_id keys for SQLite LOWER(vehicle_id) IN (...)
    queries so legacy hyphenated/spaced/alias rows resolve to the same unit.
    """
    res = resolve_unit_identifiers(
        unit_id=unit_id,
        vehicle_id=vehicle_id,
        provider=provider,
        provider_aliases=provider_aliases,
    )
    keys: List[str] = []
    for raw_cand in (clean_id_text(vehicle_id), res["vehicle_id"]):
        if raw_cand:
            keys.append(raw_cand.lower())

    clean_uid = res["unit_id"].lower()
    uid_norm = clean_uid.lstrip("0") or clean_uid
    alias_to_group = build_provider_alias_map(provider_aliases, [res["provider"]] if res["provider"] else None)
    prov_group = alias_to_group.get(res["provider"].lower()) or alias_to_group.get(normalize_slug(res["provider"]))

    if clean_uid and prov_group:
        group_slugs: Set[str] = {prov_group}
        if res["provider"]:
            group_slugs.add(normalize_slug(res["provider"]))
        for tok, grp in alias_to_group.items():
            if grp == prov_group:
                group_slugs.add(normalize_slug(tok))
        for slug in sorted(s for s in group_slugs if s):
            for sep in ("_", "-", " "):
                keys.append(f"{slug}{sep}{clean_uid}")
                if uid_norm != clean_uid:
                    keys.append(f"{slug}{sep}{uid_norm}")

    if include_bare_unit and clean_uid:
        keys.append(clean_uid)
        if uid_norm != clean_uid:
            keys.append(uid_norm)

    return tuple(dict.fromkeys(k for k in keys if k))