"""
Elite Dangerous EDSY/Coriolis Ship-Build Importer & Horizons Material Trader Swap Optimizer.

- Parses EDSY, SLEF, Journal Loadout, and Coriolis JSON exports into normalized
  `engineering_shopping.py` wishlist items, optionally diffing against the active ship.
- Implements a deterministic, reserve-safe Horizons Material Trader swap solver
  covering Raw (7x4), Manufactured (10x5), and Encoded (6x5) exchange matrices
  with exact Elite Dangerous trade ratios.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from .engineering_shopping import (
    EXPERIMENTAL_EFFECTS,
    MATERIAL_META,
    _SHIP_RECIPES,
    _norm_key,
)

# ---------------------------------------------------------------------------
# A. Complete Horizons Material Trader Taxonomy
# ---------------------------------------------------------------------------

# Format: (trader_type, category_label, [G1, G2, G3, G4 (, G5)])
_MATERIAL_MATRIX_SPEC: List[Tuple[str, str, Tuple[str, ...]]] = [
    # Raw: 7 categories x Grades 1-4 (28 materials)
    ("raw", "Raw Row 1 (Carbon)", ("Carbon", "Vanadium", "Niobium", "Yttrium")),
    ("raw", "Raw Row 2 (Phosphorus)", ("Phosphorus", "Chromium", "Molybdenum", "Technetium")),
    ("raw", "Raw Row 3 (Sulphur)", ("Sulphur", "Manganese", "Cadmium", "Ruthenium")),
    ("raw", "Raw Row 4 (Iron)", ("Iron", "Zinc", "Tin", "Selenium")),
    ("raw", "Raw Row 5 (Nickel)", ("Nickel", "Germanium", "Tungsten", "Tellurium")),
    ("raw", "Raw Row 6 (Rhenium)", ("Rhenium", "Arsenic", "Mercury", "Polonium")),
    ("raw", "Raw Row 7 (Lead)", ("Lead", "Zirconium", "Boron", "Antimony")),
    # Manufactured: 10 categories x Grades 1-5 (50 materials)
    (
        "manufactured",
        "Chemical",
        ("Chemical Storage Units", "Chemical Processors", "Chemical Distillery", "Chemical Manipulators", "Pharmaceutical Isolators"),
    ),
    (
        "manufactured",
        "Thermic",
        ("Tempered Alloys", "Heat Resistant Ceramics", "Precipitated Alloys", "Thermic Alloys", "Military Grade Alloys"),
    ),
    (
        "manufactured",
        "Heat",
        ("Heat Conduction Wiring", "Heat Dispersion Plate", "Heat Exchangers", "Heat Vanes", "Proto Heat Radiators"),
    ),
    (
        "manufactured",
        "Conductive",
        ("Basic Conductors", "Conductive Components", "Conductive Ceramics", "Conductive Polymers", "Biotech Conductors"),
    ),
    (
        "manufactured",
        "Mechanical Components",
        ("Mechanical Scrap", "Mechanical Equipment", "Mechanical Components", "Configurable Components", "Improvised Components"),
    ),
    (
        "manufactured",
        "Capacitors",
        ("Grid Resistors", "Hybrid Capacitors", "Electrochemical Arrays", "Polymer Capacitors", "Military Supercapacitors"),
    ),
    (
        "manufactured",
        "Shielding",
        ("Worn Shield Emitters", "Shield Emitters", "Shielding Sensors", "Compound Shielding", "Imperial Shielding"),
    ),
    (
        "manufactured",
        "Composite",
        ("Compact Composites", "Filament Composites", "High Density Composites", "Proprietary Composites", "Core Dynamics Composites"),
    ),
    (
        "manufactured",
        "Crystals",
        ("Crystal Shards", "Flawed Focus Crystals", "Focus Crystals", "Refined Focus Crystals", "Exquisite Focus Crystals"),
    ),
    (
        "manufactured",
        "Alloys",
        ("Salvaged Alloys", "Galvanising Alloys", "Phase Alloys", "Proto Light Alloys", "Proto Radiolic Alloys"),
    ),
    # Encoded: 6 tradable Horizons categories x Grades 1-5 (30 materials)
    (
        "encoded",
        "Emission Data",
        (
            "Exceptional Scrambled Emission Data",
            "Irregular Emission Data",
            "Unexpected Emission Data",
            "Decoded Emission Data",
            "Abnormal Compact Emissions Data",
        ),
    ),
    (
        "encoded",
        "Wake Scans",
        (
            "Atypical Disrupted Wake Echoes",
            "Anomalous FSD Telemetry",
            "Strange Wake Solutions",
            "Eccentric Hyperspace Trajectories",
            "Datamined Wake Exceptions",
        ),
    ),
    (
        "encoded",
        "Shield Data",
        (
            "Distorted Shield Cycle Recordings",
            "Inconsistent Shield Soak Analysis",
            "Untypical Shield Scans",
            "Aberrant Shield Pattern Analysis",
            "Peculiar Shield Frequency Data",
        ),
    ),
    (
        "encoded",
        "Encryption Files",
        (
            "Unusual Encrypted Files",
            "Tagged Encryption Codes",
            "Open Symmetric Keys",
            "Atypical Encryption Archives",
            "Adaptive Encryptors Capture",
        ),
    ),
    (
        "encoded",
        "Data Archives",
        (
            "Anomalous Bulk Scan Data",
            "Unidentified Scan Archives",
            "Classified Scan Databanks",
            "Divergent Scan Data",
            "Classified Scan Fragment",
        ),
    ),
    (
        "encoded",
        "Encoded Firmware",
        (
            "Specialised Legacy Firmware",
            "Modified Consumer Firmware",
            "Cracked Industrial Firmware",
            "Security Firmware Patch",
            "Modified Embedded Firmware",
        ),
    ),
]

HORIZONS_MATERIALS: Dict[str, Dict[str, Any]] = {}
_ALIAS_TO_CANON_KEY: Dict[str, str] = {}
_TRADER_INDEX: Dict[str, List[Dict[str, Any]]] = {"raw": [], "manufactured": [], "encoded": []}

for _trader_type, _cat_label, _mat_names in _MATERIAL_MATRIX_SPEC:
    for _idx, _disp_name in enumerate(_mat_names, start=1):
        _ck = _norm_key(_disp_name)
        _rec = {
            "key": _ck,
            "name": _disp_name,
            "trader_type": _trader_type,
            "category": _cat_label,
            "grade": _idx,
        }
        HORIZONS_MATERIALS[_ck] = _rec
        _ALIAS_TO_CANON_KEY[_ck] = _ck
        _TRADER_INDEX[_trader_type].append(_rec)

# Register additional aliases from engineering_shopping.MATERIAL_META
for _alias_k, _meta in MATERIAL_META.items():
    _canon = _norm_key(_meta.get("name"))
    if _canon in HORIZONS_MATERIALS:
        _ALIAS_TO_CANON_KEY[_alias_k] = _canon

_EXTRA_MAT_ALIASES = {
    "sulfur": "sulphur",
    "galvanizingalloys": "galvanisingalloys",
    "specializedlegacyfirmware": "specialisedlegacyfirmware",
    "classifiedscanfragments": "classifiedscanfragment",
}
for _ak, _ck in _EXTRA_MAT_ALIASES.items():
    if _ck in HORIZONS_MATERIALS:
        _ALIAS_TO_CANON_KEY[_ak] = _ck


def resolve_horizons_material(name_or_key: str) -> Optional[Dict[str, Any]]:
    """Resolves a display name or Frontier token into its canonical Horizons trader node."""
    nk = _norm_key(name_or_key)
    if not nk:
        return None
    ck = _ALIAS_TO_CANON_KEY.get(nk)
    if ck and ck in HORIZONS_MATERIALS:
        return HORIZONS_MATERIALS[ck]
    return None


def _compute_trade_step(
    src: Dict[str, Any],
    dst: Dict[str, Any],
) -> Tuple[int, int, int, str, str]:
    """
    Returns `(tier, unit_give, unit_receive, ratio_label, trade_kind)` for trading `src -> dst`
    at the matching Horizons Material Trader.
    """
    g_s = int(src["grade"])
    g_d = int(dst["grade"])
    same_cat = src["category"] == dst["category"]

    if same_cat and g_s > g_d:
        delta = g_s - g_d
        rec = 3 ** delta
        return (1, 1, rec, f"1:{rec}", "same_category_down")

    if (not same_cat) and g_s > g_d:
        delta = g_s - g_d
        rec = 3 ** (delta - 1)
        return (2, 2, rec, f"2:{rec}", "cross_category_down")

    if (not same_cat) and g_s == g_d:
        return (3, 6, 1, "6:1", "cross_category_same")

    if same_cat and g_s < g_d:
        delta = g_d - g_s
        give = 6 ** delta
        return (4, give, 1, f"{give}:1", "same_category_up")

    delta = g_d - g_s
    give = 6 ** (delta + 1)
    return (5, give, 1, f"{give}:1", "cross_category_up")


def _candidate_sort_key(
    tier: int,
    src: Dict[str, Any],
    dst: Dict[str, Any],
    avail_src: int,
) -> Tuple[Any, ...]:
    gap = abs(int(src["grade"]) - int(dst["grade"]))
    if tier == 1:
        # Same-cat down: smallest grade gap first (preserve G5s), then largest surplus
        return (tier, gap, -avail_src, src["name"])
    if tier == 2:
        # Cross-cat down: largest grade gap first (minimizes value loss), then highest surplus
        return (tier, -gap, -avail_src, src["name"])
    if tier == 3:
        # Cross-cat same: highest surplus first
        return (tier, 0, -avail_src, src["name"])
    # Up-trades (tier 4, 5): smallest grade gap first (6:1 before 36:1), then highest surplus
    return (tier, gap, -avail_src, src["name"])


def optimize_material_trades(
    missing_materials: Dict[str, int],
    inventory: Dict[str, int],
    reserved_needed: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """
    Solves Horizons Material Trader swaps/downgrades strictly from `surplus[m] = max(0, inventory[m] - reserved_needed[m])`.
    Returns trades grouped by trader (`raw`, `manufactured`, `encoded`) plus any unresolvable `still_missing`.
    """
    inv_map: Dict[str, int] = {}
    for raw_k, raw_v in (inventory or {}).items():
        node = resolve_horizons_material(str(raw_k))
        qty = max(0, int(raw_v or 0))
        if node is not None:
            inv_map[node["key"]] = max(inv_map.get(node["key"], 0), qty)

    res_map: Dict[str, int] = {}
    for raw_k, raw_v in (reserved_needed or {}).items():
        node = resolve_horizons_material(str(raw_k))
        qty = max(0, int(raw_v or 0))
        if node is not None:
            res_map[node["key"]] = res_map.get(node["key"], 0) + qty

    surplus: Dict[str, int] = {
        ck: max(0, inv_map.get(ck, 0) - res_map.get(ck, 0))
        for ck in HORIZONS_MATERIALS
    }

    non_horizons_missing: Dict[str, int] = {}
    deficits: List[Tuple[Dict[str, Any], int]] = []
    agg_deficits: Dict[str, int] = {}

    for raw_k, raw_v in (missing_materials or {}).items():
        qty = max(0, int(raw_v or 0))
        if qty <= 0:
            continue
        node = resolve_horizons_material(str(raw_k))
        if node is None:
            non_horizons_missing[str(raw_k)] = non_horizons_missing.get(str(raw_k), 0) + qty
            continue
        agg_deficits[node["key"]] = agg_deficits.get(node["key"], 0) + qty

    for ck, qty in agg_deficits.items():
        deficits.append((HORIZONS_MATERIALS[ck], qty))

    # Process highest grade deficits first to protect G5/G4 stock for expensive needs
    deficits.sort(key=lambda item: (-int(item[0]["grade"]), item[0]["trader_type"], item[0]["name"]))

    trades: List[Dict[str, Any]] = []
    still_missing: Dict[str, int] = dict(non_horizons_missing)

    for dst_node, need_qty in deficits:
        rem = int(need_qty)
        if rem <= 0:
            continue

        trader_nodes = _TRADER_INDEX[dst_node["trader_type"]]
        # Evaluate tiers 1..5 in strict cost order; allow multi-source passes if needed
        while rem > 0:
            candidates = []
            for src_node in trader_nodes:
                if src_node["key"] == dst_node["key"]:
                    continue
                avail = surplus.get(src_node["key"], 0)
                if avail <= 0:
                    continue
                tier, u_give, u_rec, r_lbl, kind = _compute_trade_step(src_node, dst_node)
                if avail < u_give:
                    continue
                candidates.append((_candidate_sort_key(tier, src_node, dst_node, avail), src_node, u_give, u_rec, r_lbl, kind))

            if not candidates:
                break

            candidates.sort(key=lambda c: c[0])
            _, src_node, u_give, u_rec, r_lbl, kind = candidates[0]
            avail = surplus[src_node["key"]]
            max_batches = avail // u_give
            needed_batches = int(math.ceil(rem / u_rec))
            batches = min(max_batches, needed_batches)
            if batches <= 0:
                break

            give_qty = batches * u_give
            rec_qty = batches * u_rec
            surplus[src_node["key"]] -= give_qty
            used = min(rem, rec_qty)
            leftover = rec_qty - used
            if leftover > 0:
                surplus[dst_node["key"]] = surplus.get(dst_node["key"], 0) + leftover
            rem -= used

            trades.append({
                "trader_type": dst_node["trader_type"],
                "from_material": src_node["name"],
                "from_grade": int(src_node["grade"]),
                "from_category": src_node["category"],
                "give_qty": int(give_qty),
                "to_material": dst_node["name"],
                "to_grade": int(dst_node["grade"]),
                "to_category": dst_node["category"],
                "receive_qty": int(rec_qty),
                "ratio_label": r_lbl,
                "trade_kind": kind,
            })

        if rem > 0:
            still_missing[dst_node["name"]] = rem

    by_trader: Dict[str, List[Dict[str, Any]]] = {"raw": [], "manufactured": [], "encoded": []}
    for tr in trades:
        by_trader[tr["trader_type"]].append(tr)

    return {
        "trades": trades,
        "by_trader": by_trader,
        "still_missing": still_missing,
        "fully_resolvable": len(still_missing) == 0,
        "total_trades": len(trades),
    }


# ---------------------------------------------------------------------------
# B. EDSY & Coriolis JSON Ship Build Importer
# ---------------------------------------------------------------------------

_FD_MODULE_PATTERNS: List[Tuple[str, str]] = [
    ("hyperdrive", "Frame Shift Drive"),
    ("frameshift", "Frame Shift Drive"),
    ("mainengines", "Thrusters"),
    ("_engine", "Thrusters"),
    ("thruster", "Thrusters"),
    ("powerplant", "Power Plant"),
    ("powerdistributor", "Power Distributor"),
    ("shieldbooster", "Shield Booster"),
    ("shieldgenerator", "Shield Generator"),
    ("hullreinforcement", "Hull Reinforcement Package"),
    ("armour", "Armour"),
    ("bulkhead", "Armour"),
    ("multicannon", "Multi-Cannon"),
    ("beamlaser", "Beam Laser"),
    ("pulselaser", "Pulse Laser"),
    ("railgun", "Rail Gun"),
    ("detailedsurfacescanner", "Detailed Surface Scanner"),
    ("surfacescanner", "Detailed Surface Scanner"),
    ("sensor", "Sensors"),
    ("radar", "Sensors"),
    ("lifesupport", "Life Support"),
    ("heatsink", "Heatsink Launcher"),
    ("hpt_scanjammer", "Scanner Scrambler"),
    ("scanjammer", "Scanner Scrambler"),
    ("hpt_manifestscanneutraliser", "Manifest Scan Neutraliser"),
    ("manifestscanneutraliser", "Manifest Scan Neutraliser"),
    ("int_silentrunning_mkii", "Emissions Sink Stabiliser"),
    ("silentrunning_mkii", "Emissions Sink Stabiliser"),
    ("int_largecargorack", "Large Cargo Rack (Mk II)"),
    ("largecargorack", "Large Cargo Rack (Mk II)"),
]

_BLUEPRINT_TOKEN_MAP: Dict[str, str] = {
    "fsd_longrange": "Increased Range",
    "increasedrange": "Increased Range",
    "increasedfsdrange": "Increased Range",
    "fsd_fastboot": "Faster Boot",
    "fasterboot": "Faster Boot",
    "fasterfsdbootsequence": "Faster Boot",
    "fsd_shielded": "Shielded",
    "engine_dirty": "Dirty",
    "dirty": "Dirty",
    "dirtydrivetuning": "Dirty",
    "engine_clean": "Clean",
    "engine_tuned": "Clean",
    "clean": "Clean",
    "cleandrivetuning": "Clean",
    "engine_reinforced": "Strengthened",
    "strengthened": "Strengthened",
    "drivestrengthening": "Strengthened",
    "powerplant_armoured": "Armoured",
    "armoured": "Armoured",
    "armored": "Armoured",
    "powerplant_boosted": "Overcharged",
    "overchargedpowerplant": "Overcharged",
    "powerplant_stealth": "Low Emissions",
    "powerplant_lowemissions": "Low Emissions",
    "lowemissions": "Low Emissions",
    "powerdistributor_highfrequency": "Charge Enhanced",
    "chargeenhanced": "Charge Enhanced",
    "powerdistributor_priorityengines": "Engine",
    "enginefocused": "Engine",
    "powerdistributor_priorityweapons": "Weapon",
    "weaponfocused": "Weapon",
    "powerdistributor_prioritysystems": "System",
    "systemfocused": "System",
    "shieldgenerator_reinforced": "Reinforced",
    "reinforced": "Reinforced",
    "shieldgenerator_thermic": "Thermal",
    "thermalresistant": "Thermal",
    "thermal": "Thermal",
    "shieldgenerator_optimised": "Enhanced Low Power",
    "enhancedlowpower": "Enhanced Low Power",
    "shieldbooster_heavyduty": "Heavy Duty",
    "shieldbooster_resistive": "Resistance",
    "resistanceaugmented": "Resistance",
    "armour_heavyduty": "Heavy Duty",
    "hullreinforcement_heavyduty": "Heavy Duty",
    "heavyduty": "Heavy Duty",
    "weapon_overcharged": "Overcharged",
    "overcharged": "Overcharged",
    "weapon_efficient": "Efficient",
    "efficient": "Efficient",
    "efficientweapon": "Efficient",
    "weapon_longrange": "Long Range",
    "longrange": "Long Range",
    "longrangeweapon": "Long Range",
    "sensor_expanded": "Expanded Probe Radius",
    "expandedproberadius": "Expanded Probe Radius",
    "sensor_lightweight": "Lightweight",
    "lifesupport_lightweight": "Lightweight",
    "lightweight": "Lightweight",
    "heatsinklauncher_ammocapacity": "Ammo Capacity",
    "ammocapacity": "Ammo Capacity",
}

_EXPERIMENTAL_TOKEN_MAP: Dict[str, str] = {
    "special_fsd_heavy": "Mass Manager",
    "massmanager": "Mass Manager",
    "special_fsd_fuelcapacity": "Deep Charge",
    "deepcharge": "Deep Charge",
    "special_engine_overloaded": "Drag Drives",
    "dragdrives": "Drag Drives",
    "special_engine_haulage": "Drive Distributors",
    "drivedistributors": "Drive Distributors",
    "special_powerplant_cooled": "Thermal Spread",
    "special_engine_cooled": "Thermal Spread",
    "special_fsd_cooled": "Thermal Spread",
    "thermalspread": "Thermal Spread",
    "special_powerplant_highcharge": "Monstered",
    "monstered": "Monstered",
    "special_powerdistributor_fast": "Super Conduits",
    "superconduits": "Super Conduits",
    "special_powerdistributor_capacity": "Cluster Capacitors",
    "clustercapacitors": "Cluster Capacitors",
    "special_shield_toughened": "Hi-Cap",
    "hicap": "Hi-Cap",
    "special_shield_regenerative": "Fast Charge",
    "fastcharge": "Fast Charge",
    "special_shield_efficient": "Lo-Draw",
    "lodraw": "Lo-Draw",
    "special_shieldbooster_heavy": "Super Capacitors",
    "supercapacitors": "Super Capacitors",
    "special_shieldbooster_thermic": "Thermo Block",
    "thermoblock": "Thermo Block",
    "special_armour_chunky": "Deep Plating",
    "special_hullreinforcement_chunky": "Deep Plating",
    "deepplating": "Deep Plating",
    "special_corrosive_shell": "Corrosive Shell",
    "corrosiveshell": "Corrosive Shell",
    "special_incendiary_rounds": "Incendiary Rounds",
    "incendiaryrounds": "Incendiary Rounds",
    "special_auto_loader": "Auto Loader",
    "autoloader": "Auto Loader",
    "special_oversized": "Oversized",
    "oversized": "Oversized",
    "special_thermal_vent": "Thermal Vent",
    "thermalvent": "Thermal Vent",
    "special_super_penetrator": "Super Penetrator",
    "superpenetrator": "Super Penetrator",
    "special_feedback_cascade": "Feedback Cascade",
    "feedbackcascade": "Feedback Cascade",
}


def _map_canonical_module(raw_mod: str, slot: str = "") -> str:
    blob = f"{raw_mod} {slot}".strip().lower()
    comp = re.sub(r"[^a-z0-9_]+", "", blob)
    for pat, canon in _FD_MODULE_PATTERNS:
        if pat in comp or pat in blob:
            return canon
    return ""


def _map_canonical_blueprint(raw_bp: str, canon_module: str = "") -> str:
    s = str(raw_bp or "").strip()
    if not s:
        return ""
    low_under = s.lower()
    if low_under in _BLUEPRINT_TOKEN_MAP:
        return _BLUEPRINT_TOKEN_MAP[low_under]
    if low_under.startswith("misc_lightweight") or ("lightweight" in low_under and canon_module in ("Sensors", "Life Support")):
        return "Lightweight"
    if "ammocapacity" in _norm_key(s) or ("ammo" in low_under and canon_module == "Heatsink Launcher"):
        return "Ammo Capacity"
    nk = _norm_key(s)
    if nk in _BLUEPRINT_TOKEN_MAP:
        return _BLUEPRINT_TOKEN_MAP[nk]
    return ""


def _map_canonical_experimental(raw_exp: str) -> str:
    s = str(raw_exp or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in _EXPERIMENTAL_TOKEN_MAP:
        return _EXPERIMENTAL_TOKEN_MAP[low]
    nk = _norm_key(s)
    if nk in _EXPERIMENTAL_TOKEN_MAP:
        return _EXPERIMENTAL_TOKEN_MAP[nk]
    for exp_key, rec in EXPERIMENTAL_EFFECTS.items():
        if _norm_key(exp_key) == nk or _norm_key(rec.get("label")) == nk:
            return str(rec["label"])
    return ""


def _extract_installed_map(current_loadout: Optional[List[Dict[str, Any]]]) -> Dict[str, Tuple[int, str]]:
    """Builds slot/module lookup from live `Loadout` modules: key -> (installed_level, canon_exp)."""
    out: Dict[str, Tuple[int, str]] = {}
    for mod in (current_loadout or []):
        if not isinstance(mod, dict):
            continue
        eng = mod.get("Engineering") if isinstance(mod.get("Engineering"), dict) else None
        if not eng:
            continue
        lvl = int(eng.get("Level") or 0)
        exp = _map_canonical_experimental(str(eng.get("ExperimentalEffect") or ""))
        slot = str(mod.get("Slot") or "").strip().lower()
        c_mod = _map_canonical_module(str(mod.get("Item") or ""), slot)
        c_bp = _map_canonical_blueprint(str(eng.get("BlueprintName") or ""), c_mod)
        if slot:
            out[f"slot:{slot}"] = (lvl, exp)
        if c_mod and c_bp:
            pair_k = f"mod:{c_mod.lower()}::{c_bp.lower()}"
            prev = out.get(pair_k)
            if prev is None or lvl > prev[0]:
                out[pair_k] = (lvl, exp)
    return out


_SHIP_DISPLAY_NAME_MAP: Dict[str, str] = {
    "mediumsmuggler01": "Copperhead",
    "medsmuggler1": "Copperhead",
    "explorer_nx": "Caspian Explorer",
    "caspian": "Caspian Explorer",
    "smallcombat01_nx": "Kestrel Mark II",
    "mediumtransport01": "Lynx Highliner",
    "lakonminer": "Type-11 Prospector",
    "python_nx": "Python Mark II",
    "panthermkii": "Panther Clipper",
    "pantherlx": "Panther Clipper",
    "panther_clipper": "Panther Clipper",
    "cobramkv": "Cobra Mark V",
    "cobramkiii": "Cobra Mark III",
    "cobra_mkiii": "Cobra Mark III",
    "cobramkiv": "Cobra Mark IV",
    "krait_mkii": "Krait Mark II",
    "krait_light": "Krait Phantom",
    "federation_corvette": "Federal Corvette",
    "empire_trader": "Imperial Clipper",
    "cutter": "Imperial Cutter",
    "diamondbackxl": "Diamondback Explorer",
    "diamondback": "Diamondback Scout",
    "asp": "Asp Explorer",
    "anaconda": "Anaconda",
    "mandalay": "Mandalay",
    "corsair": "Corsair",
    "type7": "Type-7 Transporter",
    "type8": "Type-8 Transporter",
    "type9": "Type-9 Heavy",
    "type9_military": "Type-10 Defender",
    "ferdelance": "Fer-de-Lance",
    "mamba": "Mamba",
    "vulture": "Vulture",
    "python": "Python",
}


def _normalize_ship_display_name(raw_name: Any) -> str:
    s = str(raw_name or "").strip()
    if not s:
        return "Unknown Ship"
    return _SHIP_DISPLAY_NAME_MAP.get(s.lower(), s)


def parse_ship_build_json(
    raw_json: Any,
    current_loadout: Optional[List[Dict[str, Any]]] = None,
    diff_against_active_ship: bool = False,
) -> Dict[str, Any]:
    """
    Parses EDSY, SLEF, Journal Loadout, or Coriolis JSON builds into normalized
    `shopping_list` entries plus transparent unmapped warnings.
    """
    if isinstance(raw_json, str):
        txt = raw_json.strip()
        if not txt:
            return {"success": False, "error": "Build JSON input is empty."}
        try:
            doc = json.loads(txt)
        except Exception as exc:
            return {"success": False, "error": f"Invalid JSON: {exc}"}
    else:
        doc = raw_json

    if isinstance(doc, list):
        if len(doc) == 1 and isinstance(doc[0], dict):
            doc = doc[0]
        else:
            return {"success": False, "error": "Unsupported JSON array structure (expected SLEF 1-element wrapper)."}

    if not isinstance(doc, dict):
        return {"success": False, "error": "Build JSON must decode to a JSON object."}

    # Unwrap SLEF `{ "header": ..., "data": { "Modules": [...] } }`
    if isinstance(doc.get("data"), dict) and isinstance(doc["data"].get("Modules"), list):
        doc = doc["data"]

    raw_entries: List[Dict[str, Any]] = []
    source_format = ""
    ship_name = ""

    if isinstance(doc.get("Modules"), list):
        source_format = "edsy"
        ship_name = _normalize_ship_display_name(doc.get("ShipName") or doc.get("Ship") or "Unknown Ship")
        for m in doc["Modules"]:
            if not isinstance(m, dict):
                continue
            eng = m.get("Engineering")
            if not isinstance(eng, dict) or not eng.get("BlueprintName"):
                continue
            raw_entries.append({
                "slot": str(m.get("Slot") or "").strip(),
                "raw_module": str(m.get("Item") or m.get("Slot") or "").strip(),
                "raw_blueprint": str(eng.get("BlueprintName") or "").strip(),
                "raw_blueprint_alt": str(eng.get("BlueprintLocalised") or "").strip(),
                "grade": int(eng.get("Level") or 5),
                "raw_exp": str(eng.get("ExperimentalEffect") or "").strip(),
            })
    elif isinstance(doc.get("components"), dict):
        source_format = "coriolis"
        ship_name = _normalize_ship_display_name(doc.get("name") or doc.get("ship") or "Unknown Ship")
        comps = doc["components"]

        def _collect_coriolis(slot_label: str, obj: Any) -> None:
            if not isinstance(obj, dict):
                return
            bp = obj.get("blueprint")
            if not isinstance(bp, dict):
                return
            bp_raw = str(bp.get("fdname") or bp.get("name") or "").strip()
            bp_alt = str(bp.get("name") or "").strip()
            if not bp_raw:
                return
            spec = bp.get("special") if isinstance(bp.get("special"), dict) else {}
            exp_raw = str(spec.get("edname") or spec.get("name") or "").strip()
            mod_raw = str(obj.get("group") or obj.get("name") or slot_label).strip()
            raw_entries.append({
                "slot": slot_label,
                "raw_module": mod_raw,
                "raw_blueprint": bp_raw,
                "raw_blueprint_alt": bp_alt,
                "grade": int(bp.get("grade") or 5),
                "raw_exp": exp_raw,
            })

        std = comps.get("standard")
        if isinstance(std, dict):
            for sk, sv in std.items():
                _collect_coriolis(str(sk), sv)
        for sec in ("hardpoints", "utility", "internal"):
            arr = comps.get(sec)
            if isinstance(arr, list):
                for idx, cv in enumerate(arr):
                    _collect_coriolis(f"{sec}_{idx}", cv)
    else:
        return {
            "success": False,
            "error": "Unrecognized ship build JSON (expected EDSY/SLEF 'Modules' or Coriolis 'components').",
        }

    installed_map = _extract_installed_map(current_loadout) if diff_against_active_ship else {}
    matched_items: List[Dict[str, Any]] = []
    skipped_unmapped: List[Dict[str, Any]] = []
    already_installed_count = 0

    for entry in raw_entries:
        slot = entry["slot"]
        raw_mod = entry["raw_module"]
        raw_bp = entry["raw_blueprint"]
        g_to = max(1, min(5, int(entry["grade"] or 5)))
        raw_exp = entry["raw_exp"]

        c_mod = _map_canonical_module(raw_mod, slot)
        c_bp = _map_canonical_blueprint(raw_bp, c_mod) or _map_canonical_blueprint(str(entry.get("raw_blueprint_alt") or ""), c_mod)

        if not c_mod or not c_bp or (c_mod.lower(), c_bp.lower()) not in _SHIP_RECIPES:
            skipped_unmapped.append({
                "slot": slot,
                "raw_module": raw_mod,
                "raw_blueprint": raw_bp,
                "grade": g_to,
                "reason": "Unsupported module or blueprint in recipe catalog.",
            })
            continue

        c_exp = _map_canonical_experimental(raw_exp) if raw_exp else ""
        g_from = 1

        if diff_against_active_ship and installed_map:
            inst = installed_map.get(f"slot:{slot.lower()}") or installed_map.get(f"mod:{c_mod.lower()}::{c_bp.lower()}")
            if inst is not None:
                inst_lvl, inst_exp = inst
                if inst_lvl >= g_to and (not c_exp or inst_exp == c_exp):
                    already_installed_count += 1
                    continue
                if 0 < inst_lvl < g_to:
                    g_from = inst_lvl + 1

        matched_items.append({
            "slot": slot,
            "module_name": c_mod,
            "blueprint_name": c_bp,
            "grade_from": g_from,
            "grade_to": g_to,
            "experimental_effect": c_exp,
            "category": "ship",
        })

    return {
        "success": True,
        "ship_name": ship_name or "Unknown Ship",
        "source_format": source_format,
        "matched_items": matched_items,
        "skipped_unmapped": skipped_unmapped,
        "already_installed_count": already_installed_count,
    }
