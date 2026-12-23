"""
Elite Dangerous Cargo Value & Contraband Classifier.

Categorizes items from `Cargo.json` / telemetry snapshots into clear commentary tiers:
  1. `contraband_stolen` - Stolen goods or illicit contraband (narcotics, slaves, onionhead, etc.)
  2. `alien_xeno`        - Thargoid & Guardian items (Meta-Alloys, Sensors, Relics, Cores, etc.)
  3. `rare_goods`        - Iconic rare commodities (Lavian Brandy, Hutton Mug, Soontill Relics, etc.)
  4. `high_value`        - Deep-core / core mining jackpots (Low Temperature Diamonds, Void Opals, Painite, Platinum, etc.)
  5. `medium_value`      - Solid trade metals & high-tech goods (Gold, Silver, Palladium, Tritium, etc.)
  6. `low_value`         - Common staples & bulk ores (Fruit and Vegetables, Grain, Hydrogen Fuel, Bauxite, etc.)
  7. `null_utility`      - Limpets / drones, Scrap, Biowaste (mundane utility consumables, zero trade excitement)

Produces structured analysis plus concise LLM tone guidance for Ship Crew & Fleet Carrier chatter.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple


TIER_PRECEDENCE: Tuple[str, ...] = (
    "contraband_stolen",
    "alien_xeno",
    "rare_goods",
    "high_value",
    "medium_value",
    "low_value",
    "null_utility",
)

TIER_RANK: Dict[str, int] = {t: idx for idx, t in enumerate(TIER_PRECEDENCE)}

NOTABLE_TIERS = frozenset({"contraband_stolen", "alien_xeno", "rare_goods", "high_value"})


def _norm_key(raw_name: Any) -> str:
    s = str(raw_name or "").strip().lower()
    if s.startswith("$") and ";" in s:
        s = s.split("$", 1)[-1].split(";", 1)[0]
    s = re.sub(r"_name$", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _norm_set(names: Iterable[str]) -> frozenset[str]:
    return frozenset(_norm_key(n) for n in names if _norm_key(n))


LIMPET_ITEMS = _norm_set(
    (
        "drones",
        "limpet",
        "limpets",
        "drone",
    )
)

NULL_UTILITY_ITEMS = _norm_set(
    (
        "drones",
        "limpet",
        "limpets",
        "drone",
        "scrap",
        "biowaste",
    )
)


def is_limpet_item(raw_name: Any) -> bool:
    """Returns True if `raw_name` refers to a limpet / drone utility consumable."""
    return _norm_key(raw_name) in LIMPET_ITEMS

LOW_VALUE_ITEMS = _norm_set(
    (
        "fruit and vegetables",
        "fruitandvegetables",
        "grain",
        "water",
        "hydrogen fuel",
        "hydrogenfuel",
        "algae",
        "animal meat",
        "animalmeat",
        "coffee",
        "fish",
        "food cartridges",
        "foodcartridges",
        "synthetic meat",
        "syntheticmeat",
        "tea",
        "mineral oil",
        "mineraloil",
        "bauxite",
        "bertrandite",
        "coltan",
        "gallite",
        "indite",
        "lepidolite",
        "rutile",
        "uraninite",
        "methane clathrate",
        "methanol monohydrate crystals",
        "water purifiers",
        "waterpurifiers",
        "clothing",
        "consumer technology",
        "domestic appliances",
        "pesticides",
        "polymers",
        "textiles",
        "leather",
        "natural fabrics",
        "synthetic fabrics",
        "explosives",
        "hydrogen peroxide",
        "liquid oxygen",
        "mineral extractors",
        "crop harvesters",
        "atmospheric processors",
        "geological equipment",
        "skimmer components",
        "thermal cooling units",
    )
)

MEDIUM_VALUE_ITEMS = _norm_set(
    (
        "gold",
        "silver",
        "palladium",
        "beryllium",
        "superconductors",
        "semiconductors",
        "resonating separators",
        "resonatingseparators",
        "tritium",
        "tantalum",
        "titanium",
        "cobalt",
        "indium",
        "gallium",
        "germanium",
        "lithium",
        "praseodymium",
        "samarium",
        "thorium",
        "uranium",
        "performance enhancers",
        "progenitor cells",
        "advanced medicines",
        "auto-fabricators",
        "autofabricators",
        "computer components",
        "robotics",
        "medical diagnostic equipment",
        "power generators",
        "structural regulators",
        "land enrichment systems",
        "imperial shielding",
        "military grade fabrics",
        "insulating membrane",
        "cmm composite",
        "ceramic composites",
        "hn shock mount",
        "magnetic emitter coil",
        "reinforced mounting plate",
        "power transfer bus",
        "radiation baffle",
        "telemetry suite",
    )
)

HIGH_VALUE_ITEMS = _norm_set(
    (
        "low temperature diamonds",
        "lowtemperaturediamond",
        "lowtemperaturediamonds",
        "void opals",
        "voidopals",
        "opal",
        "alexandrite",
        "musgravite",
        "monazite",
        "painite",
        "platinum",
        "osmium",
        "benitoite",
        "grandidierite",
        "rhodplumsite",
        "serendibite",
        "bromellite",
        "taaffeite",
        "jadeite",
        "rhodochrosite",
        "alexandrite",
    )
)

RARE_GOODS_ITEMS = _norm_set(
    (
        "lavian brandy",
        "lavianbrandy",
        "hutton mug",
        "the hutton mug",
        "centauri mega gin",
        "centaurimegagin",
        "sothis crystalline gold",
        "leestian evil juice",
        "kamitra cigars",
        "fujin tea",
        "soontill relics",
        "soontillrelics",
        "kongga ale",
        "azure milk",
        "diso ma corn",
        "esuseku caviar",
        "leathery eggs",
        "waters of shintara",
        "witchhaul kobe beef",
        "eranin pearl whisky",
        "indibourbon",
        "indi bourbon",
        "chi eridani marine paste",
        "hr 7221 wheat",
        "tanmark tranquil tea",
        "altairian skin",
        "vega slimweed",
        "zeessze ant grub glue",
        "aepyornis egg",
        "hip 10175 bush meat",
        "jaques quinentian still",
        "okinura white",
        "terra mater blood bores",
        "void extract coffee",
    )
)

ALIEN_XENO_ITEMS = _norm_set(
    (
        "meta-alloys",
        "meta alloys",
        "metaalloys",
        "thargoid sensor",
        "unknown artefact",
        "thargoid probe",
        "unknown probe",
        "thargoid link",
        "thargoid heart",
        "thargoid resin",
        "thargoid biological matter",
        "thargoid technology samples",
        "thargoid tissue sample",
        "thargoid basilisk tissue sample",
        "thargoid cyclops tissue sample",
        "thargoid medusa tissue sample",
        "thargoid hydra tissue sample",
        "thargoid scout tissue sample",
        "thargoid biostorage capsule",
        "guardian relic",
        "ancient relic",
        "guardian orb",
        "ancient orb",
        "guardian casket",
        "ancient casket",
        "guardian totem",
        "ancient totem",
        "guardian urn",
        "ancient urn",
        "guardian tablet",
        "ancient tablet",
        "ancient key",
        "unclassified relic",
        "coral sap",
        "caustic tissue sample",
    )
)

ALIEN_XENO_SUBSTRINGS = (
    "thargoid",
    "guardian",
    "metaalloy",
    "unclassifiedrelic",
    "ancientkey",
    "ancientrelic",
    "unknownartefact",
)

CONTRABAND_ITEMS = _norm_set(
    (
        "narcotics",
        "basic narcotics",
        "slaves",
        "imperial slaves",
        "onionhead",
        "onionhead alpha strain",
        "onionhead beta strain",
        "onionhead gamma strain",
        "lucan onionhead",
        "bootleg liquor",
        "battle weapons",
        "personal weapons",
        "nerve agents",
        "landmines",
        "toxic waste",
        "hafnium 178",
        "antiquities",
        "assassination plans",
        "encrypted data storage",
        "experimental chemicals",
        "military intelligence",
        "military plans",
        "prototype tech",
        "rebel transmissions",
        "sap 8 core container",
        "scientific research",
        "scientific samples",
        "technical blueprints",
        "unstable data core",
        "black box",
        "hostage",
        "occupied escape pod",
        "illegal",
    )
)


def _display_name_for_item(raw_name: str) -> str:
    clean = str(raw_name or "").strip()
    if not clean:
        return "Cargo"
    if _norm_key(clean) == "drones":
        return "Limpet"
    if _norm_key(clean) == "lowtemperaturediamond":
        return "Low Temperature Diamonds"
    if _norm_key(clean) == "metaalloys":
        return "Meta-Alloys"
    return clean


def classify_cargo_item(name: str, count: int = 1, stolen: int = 0) -> Dict[str, Any]:
    """Classifies a single Elite Dangerous cargo commodity into one of 7 value/risk tiers."""
    disp = _display_name_for_item(name)
    norm = _norm_key(name)
    try:
        qty = max(0, int(count or 0))
    except (TypeError, ValueError):
        qty = 0
    try:
        stolen_qty = max(0, int(stolen or 0))
    except (TypeError, ValueError):
        stolen_qty = 0

    is_stolen = stolen_qty > 0
    if is_stolen or norm in CONTRABAND_ITEMS:
        tier = "contraband_stolen"
    elif norm in ALIEN_XENO_ITEMS or any(sub in norm for sub in ALIEN_XENO_SUBSTRINGS):
        tier = "alien_xeno"
    elif norm in RARE_GOODS_ITEMS:
        tier = "rare_goods"
    elif norm in HIGH_VALUE_ITEMS:
        tier = "high_value"
    elif norm in MEDIUM_VALUE_ITEMS:
        tier = "medium_value"
    elif norm in NULL_UTILITY_ITEMS:
        tier = "null_utility"
    elif norm in LOW_VALUE_ITEMS:
        tier = "low_value"
    else:
        tier = "low_value"

    return {
        "name": disp,
        "count": qty,
        "stolen": stolen_qty,
        "tier": tier,
    }


def _normalize_manifest_items(cargo_items: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if isinstance(cargo_items, list):
        for entry in cargo_items:
            if not isinstance(entry, dict):
                continue
            raw_name = str(
                entry.get("name")
                or entry.get("Name_Localised")
                or entry.get("Name")
                or ""
            ).strip()
            if not raw_name:
                continue
            raw_count = entry.get("count") if entry.get("count") is not None else entry.get("Count")
            raw_stolen = entry.get("stolen") if entry.get("stolen") is not None else entry.get("Stolen", 0)
            classified = classify_cargo_item(raw_name, count=raw_count or 0, stolen=raw_stolen or 0)
            if classified["count"] > 0:
                out.append(classified)
    elif isinstance(cargo_items, dict):
        for k, v in cargo_items.items():
            classified = classify_cargo_item(str(k), count=v or 0, stolen=0)
            if classified["count"] > 0:
                out.append(classified)
    return out


def analyze_cargo_manifest(
    cargo_items: Any = None,
    cargo_count: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Analyzes a ship's cargo manifest and generates tier metadata plus tailored
    commentary directives for ship crew and Fleet Carrier comms.
    """
    items = _normalize_manifest_items(cargo_items)
    try:
        explicit_count = int(cargo_count) if cargo_count is not None else None
    except (TypeError, ValueError):
        explicit_count = None

    items_total = sum(it["count"] for it in items)
    total_tons = explicit_count if (explicit_count is not None and explicit_count > 0) else items_total
    if explicit_count == 0 and not items:
        total_tons = 0

    if not items and total_tons <= 0:
        return {
            "total_tons": 0,
            "highest_tier": "empty",
            "has_notable_cargo": False,
            "has_only_null_utility": False,
            "has_stolen_or_contraband": False,
            "has_alien": False,
            "items": [],
            "commentary_items": [],
            "commentary_tons": 0,
            "ignored_utility_only": False,
            "suppress_cargo_commentary": False,
            "summary_text": "empty (0t)",
            "prompt_guidance": "Hold is empty (0t). Do not invent cargo or repeat worn-out empty-hold jokes.",
            "carrier_context_line": "",
        }

    if not items and total_tons > 0:
        return {
            "total_tons": total_tons,
            "highest_tier": "low_value",
            "has_notable_cargo": False,
            "has_only_null_utility": False,
            "has_stolen_or_contraband": False,
            "has_alien": False,
            "items": [],
            "commentary_items": [],
            "commentary_tons": total_tons,
            "ignored_utility_only": False,
            "suppress_cargo_commentary": False,
            "summary_text": f"{total_tons}t unspecified cargo",
            "prompt_guidance": f"Ship holds {total_tons}t of unspecified cargo; do not exaggerate its value.",
            "carrier_context_line": f"Commander has {total_tons}t cargo onboard (type unspecified — keep any mention casual, not dramatic)",
        }

    sorted_items = sorted(items, key=lambda x: (TIER_RANK.get(x["tier"], 99), -x["count"]))
    commentary_items = [
        it
        for it in sorted_items
        if not (is_limpet_item(it["name"]) and it.get("stolen", 0) == 0)
    ]
    commentary_tons = sum(it["count"] for it in commentary_items)
    ignored_utility_only = bool(sorted_items) and not commentary_items

    if ignored_utility_only:
        return {
            "total_tons": total_tons,
            "highest_tier": "null_utility",
            "has_notable_cargo": False,
            "has_only_null_utility": True,
            "has_stolen_or_contraband": False,
            "has_alien": False,
            "items": sorted_items,
            "commentary_items": [],
            "commentary_tons": 0,
            "ignored_utility_only": True,
            "suppress_cargo_commentary": True,
            "summary_text": "",
            "prompt_guidance": "",
            "carrier_context_line": "",
        }

    highest = commentary_items[0]
    highest_tier = highest["tier"]
    tiers_present = {it["tier"] for it in commentary_items}

    has_stolen = "contraband_stolen" in tiers_present
    has_alien = "alien_xeno" in tiers_present
    has_notable = highest_tier in NOTABLE_TIERS
    has_only_null = tiers_present == {"null_utility"}

    summary_text = ", ".join(
        f"{it['name']} x{it['count']}" + (" [STOLEN]" if it["stolen"] > 0 else "")
        for it in commentary_items[:6]
    )

    if highest_tier == "contraband_stolen":
        h_name = highest["name"]
        tag = "stolen goods" if highest["stolen"] > 0 else "hot contraband"
        prompt_guidance = (
            f"CARGO ALERT ({tag.upper()} — {h_name}): Keep voices low and cautious around security/customs; "
            f"this cargo is hot/illicit and risky to carry."
        )
        carrier_line = (
            f"Commander is hauling {commentary_tons}t including HOT {tag} ({summary_text}) — keep customs quiet, "
            f"watch who is docked on pad security, and react cautiously about stowing it discreetly"
        )
    elif highest_tier == "alien_xeno":
        h_name = highest["name"]
        prompt_guidance = (
            f"XENO CARGO ({h_name}): React with awe or nervous caution — Thargoid/Guardian material attracts "
            f"unwanted alien attention and corrosive/xeno containment concern."
        )
        carrier_line = (
            f"Commander is bringing aboard XENO / ALIEN cargo ({summary_text}) — sound startled or uneasy "
            f"(e.g. wondering where on Earth they found {h_name} and warning about Thargoid attention if brought aboard)"
        )
    elif highest_tier == "rare_goods":
        h_name = highest["name"]
        prompt_guidance = (
            f"RARE GOODS ({h_name}): React with appreciation or connoisseur curiosity about this iconic exotic specialty haul."
        )
        carrier_line = (
            f"Commander is carrying exotic RARE GOODS ({summary_text}) — sound delighted or curious about {h_name} (great crew morale find!)"
        )
    elif highest_tier == "high_value":
        h_name = highest["name"]
        prompt_guidance = (
            f"HIGH-VALUE JACKPOT ({h_name}): Treat this as prime, high-profit treasure worth protecting from pirates."
        )
        carrier_line = (
            f"Commander just hauled in HIGH-VALUE treasure ({summary_text}) — be genuinely impressed about {h_name} hitting the jackpot"
        )
    elif highest_tier == "medium_value":
        prompt_guidance = (
            f"Respectable commercial trade cargo ({summary_text}) — solid honest credits, no need for over-the-top amazement."
        )
        carrier_line = (
            f"Commander has {commentary_tons}t of solid commercial cargo ({summary_text}) — treat as a routine, respectable trade run"
        )
    elif has_only_null:
        prompt_guidance = (
            f"UTILITY / NULL-VALUE HOLD ONLY ({summary_text}): Mundane low-value utility cargo, NOT treasure. "
            f"Do NOT act excited about cargo."
        )
        carrier_line = (
            f"Commander's hold only contains {summary_text} (mundane utility cargo, zero trade excitement) — "
            f"do NOT act eager to see cargo."
        )
    else:
        prompt_guidance = (
            f"LOW-VALUE BULK STAPLES ({summary_text}): Mundane low-margin commodities, NOT exciting or worth boasting about."
        )
        carrier_line = (
            f"Commander's hold only has low-value staples ({summary_text}) — do NOT act excited about cargo; treat as ordinary bulk supply or skip mentioning it"
        )

    return {
        "total_tons": total_tons,
        "highest_tier": highest_tier,
        "has_notable_cargo": has_notable,
        "has_only_null_utility": has_only_null,
        "has_stolen_or_contraband": has_stolen,
        "has_alien": has_alien,
        "items": sorted_items,
        "commentary_items": commentary_items,
        "commentary_tons": commentary_tons,
        "ignored_utility_only": False,
        "suppress_cargo_commentary": False,
        "summary_text": summary_text,
        "prompt_guidance": prompt_guidance,
        "carrier_context_line": carrier_line,
    }
