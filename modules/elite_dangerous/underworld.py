"""
Elite Dangerous 4.5.0.0 Underworld, Contraband, Smuggling Corridors & Shadow Run Circuit.

Provides:
- Contraband & Piracy cargo reference catalog (`CONTRABAND_CATALOG`)
- Live hold (`Cargo.json`) + Criminal Market (`Market.json` `IllegalElsewhere`) analyzer
- HTTPS-only Spansh `/api/systems/search`, `/api/stations/search`, and
  `/api/stations/field_values/services` finders merged with local `history.db`
- Permanent-NPC station filtering (Fleet/Squadron Carriers, Megaships, Rescue Ships excluded)
- Explicit Lawful vs. Criminal security normalization & batch system security lookup
- Upgraded 2-leg Smuggling Run (`A -> B`) planner with prohibition & profit estimation
- Multi-hop `Shadow Run` smuggling circuit + self-contained active run tracker
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from core.logger import get_logger
from core.version import APP_VERSION

logger = get_logger("EDUnderworld")

SPANSH_SYSTEMS_SEARCH_URL = "https://spansh.co.uk/api/systems/search"
SPANSH_STATIONS_SEARCH_URL = "https://spansh.co.uk/api/stations/search"
SPANSH_SERVICES_VALUES_URL = "https://spansh.co.uk/api/stations/field_values/services"
SPANSH_STATION_GOV_VALUES_URL = "https://spansh.co.uk/api/stations/field_values/government"
SPANSH_SYSTEM_GOV_VALUES_URL = "https://spansh.co.uk/api/systems/field_values/government"

VERIFIED_45_CUTOFF = "2026-12-09T00:00:00Z"
CACHE_TTL_SEC = 300.0
FAILURE_RETRY_SEC = 20.0

DEFAULT_JOURNAL_DIR = os.path.expandvars(
    r"%USERPROFILE%\Saved Games\Frontier Developments\Elite Dangerous"
)

_PAD_RANK: Dict[str, int] = {"S": 1, "M": 2, "L": 3}
_TIER_ORDER: Dict[str, int] = {"high": 0, "medium": 1, "low": 2}

EXCLUDED_STATION_TYPE_TOKENS: Tuple[str, ...] = (
    "fleet carrier",
    "fleetcarrier",
    "drake-class carrier",
    "squadron carrier",
    "squadroncarrier",
    "mega ship",
    "megaship",
    "rescue ship",
    "rescueship",
)

PERMANENT_NPC_STATION_TYPES: List[str] = [
    "Coriolis Starport",
    "Orbis Starport",
    "Ocellus Starport",
    "Dodec Starport",
    "Outpost",
    "Asteroid base",
    "Planetary Outpost",
    "Planetary Port",
]

BLACK_MARKET_CLOSING_POWERS: FrozenSet[str] = frozenset({
    "arissa lavigny-duval",
    "jerome archer",
    "pranav antal",
    "zachary hudson",
})

_CARRIER_CALLSIGN_RE = re.compile(r"\b[A-Z0-9]{3}-[A-Z0-9]{3}\b")

CONTRABAND_CATALOG: List[Dict[str, str]] = [
    # High Return
    {
        "name": "Imperial Slaves",
        "internal_key": "imperialslaves",
        "return_tier": "high",
        "category": "Contraband",
        "notes": "Illegal in most non-Empire jurisdictions; strong lawful Black Market margin.",
    },
    {
        "name": "Slaves",
        "internal_key": "slaves",
        "return_tier": "high",
        "category": "Contraband",
        "notes": "Widely prohibited outside Criminal/Anarchy ports; high smuggling payout.",
    },
    {
        "name": "Battle Weapons",
        "internal_key": "battleweapons",
        "return_tier": "high",
        "category": "Weapons",
        "notes": "Heavy military contraband restricted in most Democracy/Corporate systems.",
    },
    {
        "name": "Personal Weapons",
        "internal_key": "personalweapons",
        "return_tier": "high",
        "category": "Weapons",
        "notes": "Commonly banned in High/Medium security stations; steady Black Market demand.",
    },
    {
        "name": "Low Temperature Diamonds",
        "internal_key": "lowtemperaturediamond",
        "return_tier": "high",
        "category": "Pirated Valuables",
        "notes": "Top-tier piracy haul from NPC mining/hauler holds; fence at Black Markets.",
    },
    {
        "name": "Platinum",
        "internal_key": "platinum",
        "return_tier": "high",
        "category": "Pirated Valuables",
        "notes": "High-value metallic cargo; stolen tons retain solid Black Market value.",
    },
    {
        "name": "Void Opals",
        "internal_key": "opal",
        "return_tier": "high",
        "category": "Pirated Valuables",
        "notes": "Ultra-high value deep-core mineral; prioritize silent docking when stolen.",
    },
    {
        "name": "Painite",
        "internal_key": "painite",
        "return_tier": "high",
        "category": "Pirated Valuables",
        "notes": "Lucrative pirated mineral cargo with reliable Industrial/High Tech demand.",
    },
    {
        "name": "Alexandrite",
        "internal_key": "alexandrite",
        "return_tier": "high",
        "category": "Pirated Valuables",
        "notes": "High-value core mineral commonly carried by deep-space mining NPCs.",
    },
    {
        "name": "Bromellite",
        "internal_key": "bromellite",
        "return_tier": "high",
        "category": "Pirated Valuables",
        "notes": "High-demand icy-ring mineral prized by pirates and Bill Turner unlock runs.",
    },
    # Medium Return
    {
        "name": "Narcotics",
        "internal_key": "basicnarcotics",
        "return_tier": "medium",
        "category": "Narcotics & Stimulants",
        "notes": "Classic Criminal-port export; banned in nearly all Lawful jurisdictions.",
    },
    {
        "name": "Combat Stabilisers",
        "internal_key": "combatstabilisers",
        "return_tier": "medium",
        "category": "Narcotics & Stimulants",
        "notes": "Restricted combat med-stimulant; solid mid-tier Black Market profit.",
    },
    {
        "name": "Landmines",
        "internal_key": "landmines",
        "return_tier": "medium",
        "category": "Weapons",
        "notes": "Restricted ordnance prohibited across Federation and Alliance stations.",
    },
    {
        "name": "Nerve Agents",
        "internal_key": "nerveagents",
        "return_tier": "medium",
        "category": "Weapons",
        "notes": "Illegal chemical cargo; verify pad and scan neutraliser before approach.",
    },
    {
        "name": "Reactive Armour",
        "internal_key": "reactivearmour",
        "return_tier": "medium",
        "category": "Weapons",
        "notes": "Restricted military plating with moderate smuggling spread.",
    },
    {
        "name": "Progenitor Cells",
        "internal_key": "progenitorcells",
        "return_tier": "medium",
        "category": "Narcotics & Stimulants",
        "notes": "Controlled medical tech; illegal in select Dictatorship/Theocracy ports.",
    },
    # Low Return
    {
        "name": "Tobacco",
        "internal_key": "tobacco",
        "return_tier": "low",
        "category": "Narcotics & Stimulants",
        "notes": "Cheap Criminal-port staple; banned in select religious/strict stations.",
    },
    {
        "name": "Liquor",
        "internal_key": "liquor",
        "return_tier": "low",
        "category": "Narcotics & Stimulants",
        "notes": "Low-margin contraband in dry/religious jurisdictions.",
    },
    {
        "name": "Wine",
        "internal_key": "wine",
        "return_tier": "low",
        "category": "Narcotics & Stimulants",
        "notes": "Low unit value; useful mostly for mission/BGS smuggling volume.",
    },
    {
        "name": "Beer",
        "internal_key": "beer",
        "return_tier": "low",
        "category": "Narcotics & Stimulants",
        "notes": "Bulk low-value legal/dry-world contraband.",
    },
    {
        "name": "Bootleg Liquor",
        "internal_key": "bootlegliquor",
        "return_tier": "low",
        "category": "Contraband",
        "notes": "Illicit brew produced in Anarchy/Criminal stations; low per-ton margin.",
    },
    {
        "name": "Onionhead / Rare Contraband",
        "internal_key": "onionhead",
        "return_tier": "low",
        "category": "Narcotics & Stimulants",
        "notes": "Rare/small-lot psychoactive contraband (Onionhead Alpha/Beta/Gamma).",
    },
]

_DEFAULT_BUY_PRICES: Dict[str, int] = {
    "imperialslaves": 14500,
    "slaves": 11800,
    "battleweapons": 7200,
    "personalweapons": 4400,
    "basicnarcotics": 8200,
    "combatstabilisers": 5400,
    "landmines": 4200,
    "nerveagents": 5800,
    "reactivearmour": 2400,
    "progenitorcells": 6500,
    "tobacco": 4200,
    "liquor": 950,
    "wine": 420,
    "beer": 260,
    "bootlegliquor": 1200,
}

_CATALOG_BY_KEY: Dict[str, Dict[str, str]] = {
    entry["internal_key"]: entry for entry in CONTRABAND_CATALOG
}
_CATALOG_BY_NAME: Dict[str, Dict[str, str]] = {
    entry["name"].lower(): entry for entry in CONTRABAND_CATALOG
}


def _clean_commodity_key(raw_name: Any) -> str:
    s = str(raw_name or "").strip().lower()
    if s.startswith("$") and s.endswith(";"):
        s = s[1:-1]
    if s.endswith("_name"):
        s = s[:-5]
    return re.sub(r"[^a-z0-9]+", "", s)


def _lookup_catalog_entry(raw_name: Any, localised_name: Any = "") -> Optional[Dict[str, str]]:
    key = _clean_commodity_key(raw_name)
    if key in _CATALOG_BY_KEY:
        return _CATALOG_BY_KEY[key]
    if key == "narcotics":
        return _CATALOG_BY_KEY["basicnarcotics"]
    for k_cat, entry in _CATALOG_BY_KEY.items():
        if k_cat and key.startswith(k_cat):
            return entry
    loc_low = str(localised_name or raw_name or "").strip().lower()
    if loc_low in _CATALOG_BY_NAME:
        return _CATALOG_BY_NAME[loc_low]
    loc_key = _clean_commodity_key(loc_low)
    if loc_key in _CATALOG_BY_KEY:
        return _CATALOG_BY_KEY[loc_key]
    if "onionhead" in key or "onionhead" in loc_low:
        return _CATALOG_BY_KEY["onionhead"]
    return None


def _classify_market_tier(entry: Optional[Dict[str, str]], mean_price: int, buy_price: int) -> str:
    if entry and entry.get("return_tier") in _TIER_ORDER:
        return entry["return_tier"]
    ref_price = max(int(mean_price or 0), int(buy_price or 0))
    if ref_price >= 5000:
        return "high"
    if ref_price >= 1500:
        return "medium"
    return "low"


def _normalize_iso_ts(raw_ts: Any) -> str:
    s = str(raw_ts or "").strip()
    if not s:
        return ""
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    if s.endswith("+00"):
        s = s[:-3] + "Z"
    elif s.endswith("+00:00"):
        s = s[:-6] + "Z"
    return s


def _is_verified_45(updated_at: Any) -> bool:
    norm = _normalize_iso_ts(updated_at)
    return bool(norm and norm >= VERIFIED_45_CUTOFF)


def _normalize_pad(
    raw_pad: Any,
    station_type: str = "",
    has_large_pad: Any = None,
    large_pads: Any = None,
    medium_pads: Any = None,
    small_pads: Any = None,
) -> str:
    lp = _safe_int(large_pads, 0) if large_pads is not None else 0
    mp = _safe_int(medium_pads, 0) if medium_pads is not None else 0
    sp = _safe_int(small_pads, 0) if small_pads is not None else 0
    if lp > 0 or (isinstance(has_large_pad, bool) and has_large_pad):
        return "L"
    if mp > 0:
        return "M"
    st_low = str(station_type or "").strip().lower()
    if ("settlement" in st_low or "odyssey" in st_low) and lp <= 0 and mp <= 0:
        return "S"
    p = str(raw_pad or "").strip().upper()
    if p in ("L", "LARGE"):
        return "L"
    if p in ("M", "MEDIUM"):
        return "M"
    if p in ("S", "SMALL"):
        return "S"
    if sp > 0:
        return "S"
    if any(t in st_low for t in ("coriolis", "orbis", "ocellus", "dodec", "asteroid", "planetary port", "planetary outpost")):
        return "L"
    if "outpost" in st_low:
        return "M"
    return "M"


def _has_confirmed_bm_service(st: Dict[str, Any]) -> bool:
    svcs = st.get("services") or []
    return any(str(s or "").strip().lower() == "black market" for s in svcs)


def _extract_power_name(raw_power: Any) -> str:
    if isinstance(raw_power, (list, tuple)):
        return ", ".join(str(p).strip() for p in raw_power if str(p or "").strip())
    return str(raw_power or "").strip()


def _is_bm_closed_by_power_or_lockdown(st: Dict[str, Any]) -> bool:
    """
    Checks Powerplay Black Market closures (Arissa Lavigny-Duval, Jerome Archer,
    Pranav Antal, Zachary Hudson) and Lockdown state, allowing an override only when
    `verified_45` is True AND `"Black Market"` is explicitly confirmed in post-4.5 `services`.
    """
    if bool(st.get("verified_45")) and _has_confirmed_bm_service(st):
        return False
    power_txt = str(st.get("controlling_power") or "").strip().lower()
    power_state = str(st.get("power_state") or "").strip().lower()
    sys_state = str(st.get("system_state") or "").strip().lower()
    if power_txt and any(p in power_txt for p in BLACK_MARKET_CLOSING_POWERS):
        return True
    if "lockdown" in power_state or "lockdown" in sys_state:
        return True
    return False


def _pad_fits(station_pad: str, min_pad: str) -> bool:
    req = _PAD_RANK.get(str(min_pad or "M").strip().upper(), 2)
    have = _PAD_RANK.get(str(station_pad or "M").strip().upper(), 2)
    return have >= req


def is_excluded_station(name: Any, station_type: Any = "") -> bool:
    """
    Hard exclusion for Fleet Carriers, Squadron Carriers, Megaships, and Rescue Ships.
    Never shows transient / carrier stations in any Underworld finder or planner.
    """
    st_name = str(name or "").strip()
    st_type = str(station_type or "").strip()
    st_type_low = st_type.lower()
    if any(tok in st_type_low for tok in EXCLUDED_STATION_TYPE_TOKENS):
        return True
    if st_name and _CARRIER_CALLSIGN_RE.search(st_name):
        return True
    if st_name.lower().startswith("rescue ship"):
        return True
    return False


def normalize_security_info(security: Any, government: Any = "") -> Tuple[str, str, bool]:
    """
    Explicitly normalizes Lawful vs Criminal security tokens.
    Returns `(display_label, canonical_tier_key, is_criminal_sec)`.
    NEVER coerces a Lawful security string or empty unknown string into Criminal.
    """
    sec = str(security or "").strip()
    gov = str(government or "").strip()
    sec_low = sec.lower()
    gov_low = gov.lower()

    if "high_criminal" in sec_low or "high criminal" in sec_low:
        return "High Criminal", "high_criminal", True
    if "medium_criminal" in sec_low or "medium criminal" in sec_low:
        return "Medium Criminal", "medium_criminal", True
    if "low_criminal" in sec_low or "low criminal" in sec_low:
        return "Low Criminal", "low_criminal", True
    if "criminal" in sec_low:
        return sec, "medium_criminal", True

    if "$system_security_high" in sec_low or sec_low in ("high", "high security"):
        return "High Security", "high_security", False
    if "$system_security_medium" in sec_low or sec_low in ("medium", "medium security"):
        return "Medium Security", "medium_security", False
    if "$system_security_low" in sec_low or sec_low in ("low", "low security"):
        return "Low Security", "low_security", False

    if "anarchy" in sec_low or "lawless" in sec_low or "$system_security_anarchy" in sec_low:
        return "Anarchy (Pre-4.5)", "anarchy", True

    if not sec_low and ("anarchy" in gov_low or "criminal" in gov_low):
        return "Anarchy (Pre-4.5)", "anarchy", True

    return (sec or "Unknown"), "unknown", False


def _normalize_security_tier(security: Any, government: Any = "") -> Tuple[str, str]:
    """
    Backwards-compatible criminal tier helper returning `(display_label, short_tier)`
    where `short_tier` is `'high'`, `'medium'`, `'low'`, `'anarchy'`, or `'other'`.
    """
    disp, canon, _is_crim = normalize_security_info(security, government)
    short_map = {
        "high_criminal": "high",
        "medium_criminal": "medium",
        "low_criminal": "low",
        "anarchy": "anarchy",
    }
    return disp, short_map.get(canon, "other")


def _enforcer_risk_note(tier_key: str) -> str:
    if tier_key == "high":
        return "Heavy Enforcer patrols & cargo scans — clears Pilots' Fed Bounties (PFBs) at Record Cleaner."
    if tier_key == "medium":
        return "Moderate Enforcer patrols — scan neutraliser recommended."
    if tier_key == "low":
        return "Light Enforcer presence; low security checkpoint risk."
    if tier_key == "anarchy":
        return "Pre-4.5 Anarchy tag (security tier unverified since 4.5.0.0)."
    return "Lawful system security — watch for System Authority cargo scans."


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _euclidean_ly(pos_a: Any, pos_b: Any) -> Optional[float]:
    if not (isinstance(pos_a, (list, tuple)) and len(pos_a) == 3):
        return None
    if not (isinstance(pos_b, (list, tuple)) and len(pos_b) == 3):
        return None
    try:
        dx = float(pos_a[0]) - float(pos_b[0])
        dy = float(pos_a[1]) - float(pos_b[1])
        dz = float(pos_a[2]) - float(pos_b[2])
        return round(math.sqrt(dx * dx + dy * dy + dz * dz), 2)
    except (TypeError, ValueError):
        return None


def _format_cr_short(amount: int) -> str:
    n = max(0, int(amount or 0))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if n >= 1_000:
        return f"{int(round(n / 1_000))}k"
    return f"{n}"


def _format_profit_range(low: int, high: int, cargo_tons: int) -> str:
    if high <= 0:
        return "Est. margin varies"
    return f"Est. {_format_cr_short(low)}–{_format_cr_short(high)} Cr @ {int(max(1, cargo_tons))}t"


def _compute_drop_risk(drop_security: Any, drop_station_type: Any) -> str:
    sec_low = str(drop_security or "").strip().lower()
    st_low = str(drop_station_type or "").strip().lower()
    if "low" in sec_low or "outpost" in st_low or "settlement" in st_low:
        return "low"
    if "high" in sec_low:
        return "high"
    return "medium"


def _validate_spansh_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ("spansh.co.uk", "www.spansh.co.uk"):
        raise ValueError(f"Blocked non-Spansh HTTPS URL: {url}")


def _default_spansh_post(url: str, payload: Dict[str, Any], timeout_sec: float = 6.0) -> Any:
    _validate_spansh_url(url)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": f"Soleneth/{APP_VERSION} (EDUnderworld)",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=max(2.0, min(15.0, float(timeout_sec)))) as resp:
        raw = resp.read(6_000_000).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _default_spansh_get(url: str, timeout_sec: float = 6.0) -> Any:
    _validate_spansh_url(url)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"Soleneth/{APP_VERSION} (EDUnderworld)",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=max(2.0, min(15.0, float(timeout_sec)))) as resp:
        raw = resp.read(4_000_000).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def read_live_cargo_and_market(
    journal_dir: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Reads `Cargo.json` and `Market.json` safely without throwing."""
    base_dir = os.path.expandvars(str(journal_dir or DEFAULT_JOURNAL_DIR))
    cargo_items: List[Dict[str, Any]] = []
    market_items: List[Dict[str, Any]] = []
    market_meta: Dict[str, Any] = {}

    cargo_path = os.path.join(base_dir, "Cargo.json")
    if os.path.isfile(cargo_path) and os.path.getsize(cargo_path) <= 1_000_000:
        try:
            with open(cargo_path, "r", encoding="utf-8", errors="replace") as fh:
                cdata = json.load(fh)
            if isinstance(cdata, dict) and isinstance(cdata.get("Inventory"), list):
                cargo_items = [it for it in cdata["Inventory"] if isinstance(it, dict)]
        except Exception:
            pass

    market_path = os.path.join(base_dir, "Market.json")
    if os.path.isfile(market_path) and os.path.getsize(market_path) <= 4_000_000:
        try:
            with open(market_path, "r", encoding="utf-8", errors="replace") as fh:
                mdata = json.load(fh)
            if isinstance(mdata, dict):
                market_meta = {
                    "market_id": mdata.get("MarketID"),
                    "station_name": str(mdata.get("StationName") or "").strip(),
                    "station_type": str(mdata.get("StationType") or "").strip(),
                    "star_system": str(mdata.get("StarSystem") or "").strip(),
                    "timestamp": str(mdata.get("timestamp") or "").strip(),
                }
                if isinstance(mdata.get("Items"), list):
                    market_items = [it for it in mdata["Items"] if isinstance(it, dict)]
        except Exception:
            pass

    return cargo_items, market_items, market_meta


def build_live_contraband_snapshot(
    cargo_items: Optional[List[Dict[str, Any]]] = None,
    market_items: Optional[List[Dict[str, Any]]] = None,
    market_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Analyzes active `Cargo.json` inventory for stolen/contraband cargo and live
    `Market.json` stock where `IllegalElsewhere == True` (4.5.0.0 Criminal ports).
    """
    hold_flagged: List[Dict[str, Any]] = []
    stolen_tons = 0
    total_hold_tons = 0

    for item in (cargo_items or []):
        if not isinstance(item, dict):
            continue
        cnt = max(0, _safe_int(item.get("Count"), 0))
        stolen = max(0, _safe_int(item.get("Stolen"), 0))
        total_hold_tons += cnt
        stolen_tons += stolen
        raw_name = str(item.get("Name") or "").strip()
        loc_name = str(item.get("Name_Localised") or raw_name).strip()
        cat_entry = _lookup_catalog_entry(raw_name, loc_name)
        if stolen > 0 or cat_entry is not None:
            tier = (cat_entry or {}).get("return_tier") or "medium"
            hold_flagged.append({
                "name": loc_name or raw_name,
                "internal_key": _clean_commodity_key(raw_name),
                "count": cnt,
                "stolen": stolen,
                "is_stolen": stolen > 0,
                "is_catalog_contraband": cat_entry is not None,
                "return_tier": tier,
                "category": (cat_entry or {}).get("category") or ("Stolen Cargo" if stolen > 0 else "Contraband"),
                "mission_id": item.get("MissionID"),
            })

    hold_flagged.sort(
        key=lambda x: (
            0 if x["is_stolen"] else 1,
            _TIER_ORDER.get(x["return_tier"], 9),
            -int(x["count"]),
            x["name"].lower(),
        )
    )

    sold_here: List[Dict[str, Any]] = []
    for item in (market_items or []):
        if not isinstance(item, dict):
            continue
        if not bool(item.get("IllegalElsewhere")):
            continue
        stock = max(0, _safe_int(item.get("Stock"), 0))
        if stock <= 0:
            continue
        raw_name = str(item.get("Name") or "").strip()
        loc_name = str(item.get("Name_Localised") or raw_name).strip()
        buy_price = max(0, _safe_int(item.get("BuyPrice"), 0))
        mean_price = max(0, _safe_int(item.get("MeanPrice"), 0))
        cat_entry = _lookup_catalog_entry(raw_name, loc_name)
        tier = _classify_market_tier(cat_entry, mean_price, buy_price)
        sold_here.append({
            "name": loc_name or raw_name,
            "internal_key": _clean_commodity_key(raw_name),
            "category": str(item.get("Category_Localised") or (cat_entry or {}).get("category") or "Contraband").strip(),
            "return_tier": tier,
            "buy_price": buy_price,
            "mean_price": mean_price,
            "stock": stock,
            "illegal_elsewhere": True,
        })

    sold_here.sort(
        key=lambda x: (
            _TIER_ORDER.get(x["return_tier"], 9),
            -int(x["mean_price"]),
            -int(x["stock"]),
            x["name"].lower(),
        )
    )

    return {
        "total_hold_tons": total_hold_tons,
        "stolen_tons": stolen_tons,
        "hold_flagged": hold_flagged,
        "contraband_sold_here": sold_here,
        "market_meta": dict(market_meta or {}),
    }


def _match_contraband_and_profit(
    source_rec: Dict[str, Any],
    drop_rec: Dict[str, Any],
    cargo_capacity: int = 256,
) -> Dict[str, Any]:
    """
    Cross-references stocked contraband commodities at `source_rec` against
    `prohibited_commodities` at `drop_rec` and computes an honest estimated profit range.
    """
    cap = max(1, int(cargo_capacity or 256))
    raw_market = source_rec.get("market") if isinstance(source_rec.get("market"), list) else []
    raw_prohib = drop_rec.get("prohibited_commodities") if isinstance(drop_rec.get("prohibited_commodities"), list) else []

    prohib_names_low: Set[str] = set()
    prohib_keys: Set[str] = set()
    prohib_display: List[str] = []
    for p in raw_prohib:
        pname = str(p.get("name") if isinstance(p, dict) else p or "").strip()
        if pname:
            prohib_names_low.add(pname.lower())
            prohib_keys.add(_clean_commodity_key(pname))
            prohib_display.append(pname)

    candidates: List[Dict[str, Any]] = []
    for row in raw_market:
        if not isinstance(row, dict):
            continue
        cname = str(row.get("commodity") or row.get("name") or "").strip()
        if not cname:
            continue
        stock = max(0, _safe_int(row.get("supply") if row.get("supply") is not None else row.get("stock"), 0))
        buy_price = max(0, _safe_int(row.get("buy_price") if row.get("buy_price") is not None else row.get("BuyPrice"), 0))
        if stock <= 0 or buy_price <= 0:
            continue
        cat_entry = _lookup_catalog_entry(cname, cname)
        cat_text = str(row.get("category") or "").lower()
        is_contraband = (
            cat_entry is not None
            or bool(row.get("illegal_elsewhere"))
            or any(tok in cat_text for tok in ("weapons", "slaves", "narcotic", "drug"))
        )
        if not is_contraband:
            continue
        ckey = _clean_commodity_key(cname)
        tier = _classify_market_tier(cat_entry, _safe_int(row.get("sell_price") or row.get("mean_price"), buy_price), buy_price)
        confirmed = (cname.lower() in prohib_names_low) or (ckey in prohib_keys)
        candidates.append({
            "name": cname,
            "internal_key": ckey,
            "buy_price": buy_price,
            "stock": stock,
            "return_tier": tier,
            "prohibited_confirmed": confirmed,
            "prohibition_label": "Prohibited Confirmed" if confirmed else "Verify prohibition",
            "from_live_market": True,
        })

    def _profit_for_cand(c: Dict[str, Any]) -> Tuple[int, int, int]:
        bp = max(200, int(c.get("buy_price") or 1000))
        tier = c.get("return_tier") or "medium"
        if tier == "high":
            m_low = max(1600, int(round(bp * 0.22)))
            m_high = max(2900, int(round(bp * 0.38)))
        elif tier == "medium":
            m_low = max(900, int(round(bp * 0.18)))
            m_high = max(1750, int(round(bp * 0.32)))
        else:
            m_low = max(350, int(round(bp * 0.12)))
            m_high = max(750, int(round(bp * 0.24)))
        stock_v = int(c.get("stock") or 0)
        tons = min(cap, stock_v) if stock_v > 0 else cap
        tons = max(1, tons)
        return (m_low * tons, m_high * tons, tons)

    best: Optional[Dict[str, Any]] = None
    if candidates:
        for c in candidates:
            low, high, tons = _profit_for_cand(c)
            c["est_profit_low"] = low
            c["est_profit_high"] = high
            c["hauled_tons"] = tons
        candidates.sort(
            key=lambda c: (
                0 if c["prohibited_confirmed"] else 1,
                -int((c["est_profit_low"] + c["est_profit_high"]) // 2),
                _TIER_ORDER.get(c["return_tier"], 9),
                c["name"].lower(),
            )
        )
        best = candidates[0]
    else:
        # Fallback when Spansh omits market array on Criminal outpost/port
        matched_entry: Optional[Dict[str, str]] = None
        for pd in prohib_display:
            ce = _lookup_catalog_entry(pd, pd)
            if ce is not None:
                matched_entry = ce
                break
        if matched_entry is None and prohib_display:
            matched_entry = {
                "name": prohib_display[0],
                "internal_key": _clean_commodity_key(prohib_display[0]),
                "return_tier": "medium",
            }
        if matched_entry is None:
            matched_entry = _CATALOG_BY_KEY["battleweapons"]
            confirmed = False
        else:
            confirmed = True
        ikey = matched_entry["internal_key"]
        bp = _DEFAULT_BUY_PRICES.get(ikey, 5500)
        best = {
            "name": matched_entry["name"],
            "internal_key": ikey,
            "buy_price": bp,
            "stock": 0,
            "return_tier": matched_entry.get("return_tier", "medium"),
            "prohibited_confirmed": confirmed,
            "prohibition_label": "Prohibited Confirmed" if confirmed else "Verify prohibition",
            "from_live_market": False,
        }
        low, high, tons = _profit_for_cand(best)
        best["est_profit_low"] = low
        best["est_profit_high"] = high
        best["hauled_tons"] = tons

    est_low = int(best["est_profit_low"])
    est_high = int(best["est_profit_high"])
    tons = int(best["hauled_tons"])
    return {
        "recommended_cargo": best,
        "prohibited_confirmed": bool(best["prohibited_confirmed"]),
        "prohibition_label": str(best["prohibition_label"]),
        "est_profit_low": est_low,
        "est_profit_high": est_high,
        "est_profit_label": _format_profit_range(est_low, est_high, tons),
        "hauled_tons": tons,
    }


def _match_legal_backhaul(
    from_lawful_rec: Dict[str, Any],
    to_criminal_rec: Dict[str, Any],
    cargo_capacity: int = 256,
) -> Dict[str, Any]:
    """
    Inspects `from_lawful_rec.get("market")` for stocked non-contraband legal commodities
    to carry as a legal backhaul to `to_criminal_rec`, preferring items with demand at
    `to_criminal_rec` or otherwise the highest-margin/highest-value stocked legal export.
    """
    cap = max(1, int(cargo_capacity or 256))
    raw_from = from_lawful_rec.get("market") if isinstance(from_lawful_rec, dict) and isinstance(from_lawful_rec.get("market"), list) else []
    raw_to = to_criminal_rec.get("market") if isinstance(to_criminal_rec, dict) and isinstance(to_criminal_rec.get("market"), list) else []

    to_demand_map: Dict[str, Dict[str, int]] = {}
    for row in raw_to:
        if not isinstance(row, dict):
            continue
        cname = str(row.get("commodity") or row.get("name") or "").strip()
        if not cname:
            continue
        demand = max(0, _safe_int(row.get("demand"), 0))
        sell_price = max(0, _safe_int(row.get("sell_price") if row.get("sell_price") is not None else row.get("SellPrice"), 0))
        if demand > 0 or sell_price > 0:
            to_demand_map[cname.lower()] = {"demand": demand, "sell_price": sell_price}
            to_demand_map[_clean_commodity_key(cname)] = {"demand": demand, "sell_price": sell_price}

    candidates: List[Dict[str, Any]] = []
    for row in raw_from:
        if not isinstance(row, dict):
            continue
        cname = str(row.get("commodity") or row.get("name") or "").strip()
        if not cname:
            continue
        stock = max(0, _safe_int(row.get("supply") if row.get("supply") is not None else row.get("stock"), 0))
        buy_price = max(0, _safe_int(row.get("buy_price") if row.get("buy_price") is not None else row.get("BuyPrice"), 0))
        if stock <= 0 or buy_price <= 0:
            continue
        cat_entry = _lookup_catalog_entry(cname, cname)
        cat_text = str(row.get("category") or "").lower()
        is_contraband = (
            cat_entry is not None
            or bool(row.get("illegal_elsewhere"))
            or any(tok in cat_text for tok in ("weapons", "slaves", "narcotic", "drug"))
        )
        if is_contraband:
            continue

        ckey = _clean_commodity_key(cname)
        dem_info = to_demand_map.get(cname.lower()) or to_demand_map.get(ckey)
        dem_qty = int(dem_info.get("demand", 0)) if dem_info else 0
        dem_sell = int(dem_info.get("sell_price", 0)) if dem_info else 0
        has_demand = bool(dem_info and dem_qty > 0 and dem_sell > buy_price)
        tons = max(1, min(cap, stock))
        if has_demand:
            raw_margin = dem_sell - buy_price
            max_unit_margin = max(12_000, min(35_000, int(round(buy_price * 0.65))))
            unit_margin = min(raw_margin, max_unit_margin)
            est_low = max(250, int(round(unit_margin * 0.85))) * tons
            est_high = max(est_low, int(round(unit_margin * 1.1)) * tons)
        else:
            mean_p = max(0, _safe_int(row.get("mean_price") or row.get("sell_price"), 0))
            raw_fb = max(250, int(round(max(mean_p - buy_price, buy_price * 0.14))))
            max_fb_margin = max(6_000, min(18_000, int(round(buy_price * 0.35))))
            base_margin = min(raw_fb, max_fb_margin)
            est_low = base_margin * tons
            est_high = max(est_low, min(int(round(base_margin * 1.5)), max_fb_margin) * tons)

        candidates.append({
            "name": cname,
            "buy_price": buy_price,
            "stock": stock,
            "has_demand": has_demand,
            "est_profit_low": est_low,
            "est_profit_high": est_high,
            "est_profit_label": _format_profit_range(est_low, est_high, tons),
            "from_live_market": True,
        })

    if candidates:
        candidates.sort(
            key=lambda c: (
                0 if c["has_demand"] else 1,
                -int((c["est_profit_low"] + c["est_profit_high"]) // 2),
                -int(c["buy_price"]),
                c["name"].lower(),
            )
        )
        best = candidates[0]
        return {
            "name": best["name"],
            "buy_price": best["buy_price"],
            "est_profit_low": best["est_profit_low"],
            "est_profit_high": best["est_profit_high"],
            "est_profit_label": best["est_profit_label"],
            "from_live_market": True,
        }

    return {
        "name": "Legal Backhaul (Check Market)",
        "buy_price": 0,
        "est_profit_low": 0,
        "est_profit_high": 0,
        "est_profit_label": "Check local market",
        "from_live_market": False,
    }


class UnderworldManager:
    """Thread-safe Spansh + local history.db query, corridor & Shadow Run planner."""

    def __init__(
        self,
        journal_indexer: Any = None,
        systems_fetcher: Optional[Callable[[Dict[str, Any], float], Any]] = None,
        stations_fetcher: Optional[Callable[[Dict[str, Any], float], Any]] = None,
        services_values_fetcher: Optional[Callable[[float], Any]] = None,
    ) -> None:
        self.journal_indexer = journal_indexer
        self._has_custom_fetchers = bool(systems_fetcher or stations_fetcher or services_values_fetcher)
        self._systems_fetcher = systems_fetcher or (
            lambda payload, timeout_sec: _default_spansh_post(SPANSH_SYSTEMS_SEARCH_URL, payload, timeout_sec)
        )
        self._stations_fetcher = stations_fetcher or (
            lambda payload, timeout_sec: _default_spansh_post(SPANSH_STATIONS_SEARCH_URL, payload, timeout_sec)
        )
        self._services_values_fetcher = services_values_fetcher or (
            lambda timeout_sec: _default_spansh_get(SPANSH_SERVICES_VALUES_URL, timeout_sec)
        )
        self._lock = threading.RLock()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._services_cache: Optional[Dict[str, Any]] = None
        self._gov_cache: Dict[str, Dict[str, Any]] = {}
        self._sys_sec_cache: Dict[str, Dict[str, Any]] = {}
        self._active_run: Optional[Dict[str, Any]] = None

    def _get_cached(self, key: str) -> Optional[Any]:
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(key)
            if entry and (now - float(entry.get("ts") or 0.0)) < CACHE_TTL_SEC:
                return entry.get("data")
        return None

    def _set_cached(self, key: str, data: Any) -> None:
        with self._lock:
            self._cache[key] = {"ts": time.monotonic(), "data": data}

    def _get_local_places(self, reference_pos: Any = None, limit: int = 50) -> Dict[str, List[Dict[str, Any]]]:
        if self.journal_indexer is not None and hasattr(self.journal_indexer, "get_local_underworld_places"):
            try:
                res = self.journal_indexer.get_local_underworld_places(reference_pos=reference_pos, limit=limit)
                if isinstance(res, dict):
                    return res
            except Exception as exc:
                logger.debug("[UNDERWORLD] local_places query failed: %s", exc)
        return {"criminal_systems": [], "criminal_ports": [], "black_markets": [], "record_cleaners": []}

    def _resolve_cleaner_service_names(self) -> List[str]:
        now = time.monotonic()
        with self._lock:
            if self._services_cache and (now - float(self._services_cache.get("ts") or 0.0)) < CACHE_TTL_SEC * 4:
                return list(self._services_cache.get("names") or [])

        matched: List[str] = []
        try:
            raw = self._services_values_fetcher(6.0)
            vals = raw.get("values") if isinstance(raw, dict) else []
            entries: Iterable[Any]
            if isinstance(vals, dict):
                entries = vals.get("name") if isinstance(vals.get("name"), list) else []
            elif isinstance(vals, list):
                entries = vals
            else:
                entries = []
            for entry in entries:
                name = str(entry.get("name") if isinstance(entry, dict) else entry or "").strip()
                low = name.lower()
                if name and any(tok in low for tok in ("underworld", "cleaner", "record")):
                    if name not in matched:
                        matched.append(name)
        except Exception as exc:
            logger.debug("[UNDERWORLD] Spansh services field_values failed: %s", exc)

        with self._lock:
            self._services_cache = {"ts": time.monotonic(), "names": list(matched)}
        return matched

    def _resolve_criminal_government_values(self, scope: str = "station") -> List[str]:
        """
        Validates `"Anarchy"` / `"Criminal"` against Spansh `field_values/government`
        (cached 20 min). Falls back to `["Anarchy"]` if offline or mocked so invalid
        enums never trigger HTTP 400.
        """
        now = time.monotonic()
        with self._lock:
            cached = self._gov_cache.get(scope)
            if cached and (now - float(cached.get("ts") or 0.0)) < CACHE_TTL_SEC * 4:
                return list(cached.get("values") or ["Anarchy"])

        allowed = ["Anarchy"]
        if not self._has_custom_fetchers:
            url = SPANSH_SYSTEM_GOV_VALUES_URL if scope == "system" else SPANSH_STATION_GOV_VALUES_URL
            try:
                raw = _default_spansh_get(url, 6.0)
                vals = raw.get("values") if isinstance(raw, dict) else []
                entries: Iterable[Any]
                if isinstance(vals, dict):
                    entries = vals.get("name") if isinstance(vals.get("name"), list) else []
                elif isinstance(vals, list):
                    entries = vals
                else:
                    entries = []
                names = [str(e.get("name") if isinstance(e, dict) else e or "").strip() for e in entries]
                picked = [c for c in ("Anarchy", "Criminal") if c in names]
                if picked:
                    allowed = picked
            except Exception as exc:
                logger.debug("[UNDERWORLD] Spansh %s government field_values failed: %s", scope, exc)

        with self._lock:
            self._gov_cache[scope] = {"ts": time.monotonic(), "values": list(allowed)}
        return list(allowed)

    @staticmethod
    def _build_station_record(st: Dict[str, Any], source: str = "spansh") -> Dict[str, Any]:
        name = str(st.get("name") or st.get("station_name") or "").strip()
        sys_name = str(st.get("system_name") or st.get("system") or "").strip()
        raw_type = str(st.get("type") or st.get("station_type") or "Station").strip()
        max_pad = _normalize_pad(
            st.get("max_landing_pad_size") or st.get("max_pad"),
            station_type=raw_type,
            has_large_pad=st.get("has_large_pad"),
            large_pads=st.get("large_pads"),
            medium_pads=st.get("medium_pads"),
            small_pads=st.get("small_pads"),
        )
        upd = _normalize_iso_ts(st.get("updated_at"))
        dist_ly = _safe_float(st.get("distance") if st.get("distance") is not None else st.get("distance_ly"))
        dist_ls = _safe_float(st.get("distance_to_arrival") if st.get("distance_to_arrival") is not None else st.get("distance_ls"))
        gov = str(st.get("government") or "").strip()
        sys_gov = str(st.get("system_government") or "").strip()
        sys_sec_raw = str(st.get("system_security") or st.get("security") or "").strip()
        prim_econ = str(st.get("primary_economy") or st.get("economy") or "").strip()
        sec_econ = str(st.get("secondary_economy") or "").strip()
        econ = f"{prim_econ} / {sec_econ}" if (prim_econ and sec_econ and sec_econ.lower() != "none") else (prim_econ or sec_econ)

        raw_svcs = st.get("services")
        svcs: List[str] = []
        if isinstance(raw_svcs, list):
            for s in raw_svcs:
                sn = str(s.get("name") if isinstance(s, dict) else s or "").strip()
                if sn:
                    svcs.append(sn)

        raw_prohib = st.get("prohibited_commodities")
        prohibited: List[str] = []
        if isinstance(raw_prohib, list):
            for p in raw_prohib:
                pn = str(p.get("name") if isinstance(p, dict) else p or "").strip()
                if pn:
                    prohibited.append(pn)

        raw_mkt = st.get("market")
        market_rows = [m for m in raw_mkt if isinstance(m, dict)] if isinstance(raw_mkt, list) else []

        sec_disp, canon_tier, is_crim_sec = normalize_security_info(sys_sec_raw, sys_gov or gov)
        _, short_tier = _normalize_security_tier(sys_sec_raw, sys_gov or gov)
        clears_pfb = bool(st.get("clears_pfb")) or (canon_tier == "high_criminal")
        if clears_pfb:
            sec_badge = "High Criminal — Clears Pilots' Fed Bounties (PFBs)"
        elif canon_tier in ("medium_criminal", "low_criminal", "anarchy"):
            sec_badge = sec_disp
        elif canon_tier in ("high_security", "medium_security", "low_security"):
            sec_badge = sec_disp
        else:
            sec_badge = str(st.get("security_badge") or "").strip() or (sec_disp if sec_disp != "Unknown" else "Unknown")

        coords = None
        if st.get("system_x") is not None and st.get("system_y") is not None and st.get("system_z") is not None:
            try:
                coords = [float(st["system_x"]), float(st["system_y"]), float(st["system_z"])]
            except (TypeError, ValueError):
                coords = None

        return {
            "name": name,
            "system": sys_name,
            "type": raw_type,
            "government": gov,
            "system_government": sys_gov,
            "system_security": sec_disp,
            "security_canon": canon_tier,
            "security_tier": short_tier,
            "is_criminal_security": is_crim_sec,
            "security_badge": sec_badge,
            "clears_pfb": clears_pfb,
            "allegiance": str(st.get("allegiance") or st.get("system_allegiance") or "").strip(),
            "faction": str(st.get("controlling_minor_faction") or st.get("faction") or "").strip(),
            "economy": econ,
            "max_pad": max_pad,
            "distance_ly": round(dist_ly, 2) if dist_ly is not None else None,
            "distance_ls": int(round(dist_ls)) if dist_ls is not None else None,
            "services": svcs,
            "prohibited_commodities": prohibited,
            "market": market_rows,
            "updated_at": upd,
            "verified_45": bool(st.get("verified_45")) or _is_verified_45(upd),
            "coords": coords,
            "controlling_power": _extract_power_name(st.get("controlling_power") or st.get("power")),
            "power_state": str(st.get("power_state") or "").strip(),
            "system_state": str(st.get("controlling_minor_faction_state") or st.get("state") or "").strip(),
            "source": source,
            "cleaner_status": str(st.get("cleaner_status") or "").strip(),
            "cleaner_status_label": str(st.get("cleaner_status_label") or "").strip(),
        }

    def _enrich_stations_with_system_security(self, stations: List[Dict[str, Any]]) -> None:
        """
        Spansh `/api/stations/search` omits `system_security`. Batch-fetches security
        & system government via local `history.db` + 1 fast `/api/systems/search` POST
        for any station whose `system_security` is missing or Unknown.
        """
        if not stations:
            return
        need_names: List[str] = []
        seen_low: Set[str] = set()
        now = time.monotonic()

        with self._lock:
            for st in stations:
                sys_n = str(st.get("system") or "").strip()
                if not sys_n:
                    continue
                cur_sec = str(st.get("system_security") or "").strip()
                has_power = bool(st.get("controlling_power") or st.get("power_state"))
                if (
                    cur_sec
                    and cur_sec != "Unknown"
                    and st.get("security_canon") not in ("unknown", "anarchy")
                    and has_power
                ):
                    continue
                low = sys_n.lower()
                c_hit = self._sys_sec_cache.get(low)
                if c_hit and (now - float(c_hit.get("ts") or 0.0)) < CACHE_TTL_SEC:
                    continue
                if low not in seen_low:
                    seen_low.add(low)
                    need_names.append(sys_n)

        if need_names and self.journal_indexer is not None and hasattr(self.journal_indexer, "get_systems_security_map"):
            try:
                local_map = self.journal_indexer.get_systems_security_map(need_names)
                ts_now = time.monotonic()
                with self._lock:
                    for k_low, val in (local_map or {}).items():
                        if val.get("security") and k_low not in self._sys_sec_cache:
                            self._sys_sec_cache[k_low] = {
                                "ts": ts_now,
                                "security": val.get("security") or "",
                                "government": val.get("government") or "",
                                "controlling_power": "",
                                "power_state": "",
                                "system_state": "",
                            }
                need_names = [
                    n for n in need_names
                    if not (local_map or {}).get(n.lower(), {}).get("security")
                ]
            except Exception as exc:
                logger.debug("[UNDERWORLD] local systems security lookup failed: %s", exc)

        if need_names:
            for i in range(0, len(need_names), 50):
                chunk = need_names[i : i + 50]
                payload = {
                    "filters": {"name": {"value": chunk}},
                    "size": len(chunk),
                    "page": 0,
                }
                try:
                    raw = self._systems_fetcher(payload, 6.0)
                    ts_now = time.monotonic()
                    rows = (raw.get("results") if isinstance(raw, dict) else []) or []
                    wanted = {c.lower() for c in chunk}
                    with self._lock:
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            sname = str(row.get("name") or "").strip().lower()
                            if sname and sname in wanted:
                                prev_local = self._sys_sec_cache.get(sname) or {}
                                self._sys_sec_cache[sname] = {
                                    "ts": ts_now,
                                    "security": str(row.get("security") or prev_local.get("security") or "").strip(),
                                    "government": str(row.get("government") or prev_local.get("government") or "").strip(),
                                    "controlling_power": _extract_power_name(row.get("controlling_power") or row.get("power")),
                                    "power_state": str(row.get("power_state") or "").strip(),
                                    "system_state": str(row.get("controlling_minor_faction_state") or row.get("state") or "").strip(),
                                }
                except Exception as exc:
                    logger.debug("[UNDERWORLD] batch systems security fetch failed: %s", exc)

        with self._lock:
            for st in stations:
                sys_low = str(st.get("system") or "").strip().lower()
                meta = self._sys_sec_cache.get(sys_low)
                if not meta:
                    continue
                if meta.get("controlling_power") and not st.get("controlling_power"):
                    st["controlling_power"] = meta["controlling_power"]
                if meta.get("power_state") and not st.get("power_state"):
                    st["power_state"] = meta["power_state"]
                if meta.get("system_state") and not st.get("system_state"):
                    st["system_state"] = meta["system_state"]
                sys_sec_raw = meta.get("security") or ""
                sys_gov_raw = meta.get("government") or st.get("system_government") or ""
                if not sys_sec_raw and not sys_gov_raw:
                    continue
                # Preserve specific High Criminal local metadata if already present
                if st.get("security_canon") == "high_criminal" and not sys_sec_raw:
                    continue
                sec_disp, canon_tier, is_crim_sec = normalize_security_info(
                    sys_sec_raw or st.get("system_security"),
                    sys_gov_raw or st.get("government"),
                )
                _, short_tier = _normalize_security_tier(sys_sec_raw or sec_disp, sys_gov_raw or st.get("government"))
                st["system_government"] = sys_gov_raw or st.get("system_government") or ""
                st["system_security"] = sec_disp
                st["security_canon"] = canon_tier
                st["security_tier"] = short_tier
                st["is_criminal_security"] = is_crim_sec
                if canon_tier == "high_criminal":
                    st["clears_pfb"] = True
                    st["security_badge"] = "High Criminal — Clears Pilots' Fed Bounties (PFBs)"
                elif not st.get("clears_pfb"):
                    st["security_badge"] = sec_disp
                    if is_crim_sec is False:
                        st["clears_pfb"] = False

    def find_criminal_systems(
        self,
        reference_system: str,
        radius_ly: float = 60.0,
        security_filter: str = "all",
        reference_pos: Any = None,
    ) -> Dict[str, Any]:
        """Finds nearby Criminal / Anarchy star systems via Spansh + local history.db."""
        ref_sys = str(reference_system or "").strip()
        rad = max(5.0, min(250.0, float(radius_ly or 60.0)))
        sec_f = str(security_filter or "all").strip().lower()
        cache_key = f"crim_sys:{ref_sys.lower()}:{rad:.0f}"

        merged = self._get_cached(cache_key)
        spansh_error = ""
        if merged is None:
            by_name: Dict[str, Dict[str, Any]] = {}
            if ref_sys and ref_sys.lower() not in ("unknown", "—", "none"):
                gov_vals = self._resolve_criminal_government_values("system")
                payload = {
                    "filters": {
                        "government": {"value": gov_vals},
                        "distance": {"min": "0", "max": str(int(round(rad)))},
                    },
                    "sort": [{"distance": {"direction": "asc"}}],
                    "size": 50,
                    "page": 0,
                    "reference_system": ref_sys,
                }
                try:
                    raw = self._systems_fetcher(payload, 6.0)
                    for row in (raw.get("results") if isinstance(raw, dict) else []) or []:
                        if not isinstance(row, dict):
                            continue
                        sname = str(row.get("name") or "").strip()
                        if not sname:
                            continue
                        sec_disp, sec_tier = _normalize_security_tier(row.get("security"), row.get("government"))
                        upd = _normalize_iso_ts(row.get("updated_at"))
                        dist_ly = _safe_float(row.get("distance"))
                        by_name[sname.lower()] = {
                            "name": sname,
                            "security": sec_disp,
                            "security_tier": sec_tier,
                            "government": str(row.get("government") or "").strip(),
                            "allegiance": str(row.get("allegiance") or "").strip(),
                            "controlling_faction": str(row.get("controlling_minor_faction") or "").strip(),
                            "economy": str(row.get("primary_economy") or "").strip(),
                            "population": _safe_int(row.get("population"), 0),
                            "distance_ly": round(dist_ly, 2) if dist_ly is not None else None,
                            "updated_at": upd,
                            "verified_45": _is_verified_45(upd),
                            "enforcer_risk": _enforcer_risk_note(sec_tier),
                            "source": "Spansh",
                        }
                except Exception as exc:
                    spansh_error = str(exc)
                    logger.warning("[UNDERWORLD] find_criminal_systems Spansh error: %s", exc)

            local = self._get_local_places(reference_pos=reference_pos, limit=60)
            for ls in local.get("criminal_systems") or []:
                sname = str(ls.get("name") or "").strip()
                if not sname:
                    continue
                dist_ly = ls.get("distance_ly")
                if isinstance(dist_ly, (int, float)) and dist_ly > rad:
                    continue
                sec_disp, sec_tier = _normalize_security_tier(ls.get("security"), ls.get("government"))
                prev = by_name.get(sname.lower())
                if prev:
                    if sec_tier in ("high", "medium", "low"):
                        prev["security"] = sec_disp
                        prev["security_tier"] = sec_tier
                        prev["enforcer_risk"] = _enforcer_risk_note(sec_tier)
                    if ls.get("verified_45"):
                        prev["verified_45"] = True
                    if prev.get("distance_ly") is None and dist_ly is not None:
                        prev["distance_ly"] = dist_ly
                    prev["source"] = "Spansh + Local"
                else:
                    by_name[sname.lower()] = {
                        "name": sname,
                        "security": sec_disp,
                        "security_tier": sec_tier,
                        "government": str(ls.get("government") or "").strip(),
                        "allegiance": str(ls.get("allegiance") or "").strip(),
                        "controlling_faction": str(ls.get("controlling_faction") or "").strip(),
                        "economy": str(ls.get("economy") or "").strip(),
                        "population": 0,
                        "distance_ly": dist_ly,
                        "updated_at": str(ls.get("updated_at") or "").strip(),
                        "verified_45": bool(ls.get("verified_45")),
                        "enforcer_risk": _enforcer_risk_note(sec_tier),
                        "source": "Local Cache",
                    }

            merged = sorted(
                by_name.values(),
                key=lambda x: (
                    0 if isinstance(x.get("distance_ly"), (int, float)) else 1,
                    float(x["distance_ly"]) if isinstance(x.get("distance_ly"), (int, float)) else 9e9,
                    x["name"].lower(),
                ),
            )
            if not spansh_error:
                self._set_cached(cache_key, merged)

        if sec_f in ("high", "medium", "low"):
            filtered = [s for s in merged if s.get("security_tier") == sec_f]
        else:
            filtered = list(merged)

        return {
            "success": True,
            "reference_system": ref_sys or "Unknown",
            "radius_ly": rad,
            "security_filter": sec_f,
            "systems": filtered[:40],
            "total": len(filtered),
            "warning": spansh_error or "",
        }

    def find_lawful_black_markets(
        self,
        reference_system: str,
        radius_ly: float = 60.0,
        min_pad: str = "M",
        verified_only: bool = False,
        reference_pos: Any = None,
    ) -> Dict[str, Any]:
        """
        Finds nearby permanent-NPC Lawful-jurisdiction Black Markets
        (excludes Anarchy/Criminal systems and excludes all carriers/megaships/rescue ships).
        """
        ref_sys = str(reference_system or "").strip()
        rad = max(5.0, min(250.0, float(radius_ly or 60.0)))
        pad_req = _normalize_pad(min_pad)
        cache_key = f"lawful_bm:{ref_sys.lower()}:{rad:.0f}"

        merged = self._get_cached(cache_key)
        spansh_error = ""
        if merged is None:
            by_key: Dict[str, Dict[str, Any]] = {}
            if ref_sys and ref_sys.lower() not in ("unknown", "—", "none"):
                payload = {
                    "filters": {
                        "services": [{"name": "Black Market"}],
                        "type": {"value": PERMANENT_NPC_STATION_TYPES},
                        "distance": {"min": "0", "max": str(int(round(rad)))},
                    },
                    "sort": [{"distance": {"direction": "asc"}}],
                    "size": 80,
                    "page": 0,
                    "reference_system": ref_sys,
                }
                try:
                    raw = self._stations_fetcher(payload, 6.0)
                    raw_rows = (raw.get("results") if isinstance(raw, dict) else []) or []
                    built: List[Dict[str, Any]] = []
                    for row in raw_rows:
                        if not isinstance(row, dict):
                            continue
                        rec = self._build_station_record(row, source="Spansh")
                        if not rec["name"] or not rec["system"]:
                            continue
                        if is_excluded_station(rec["name"], rec["type"]):
                            continue
                        if not _has_confirmed_bm_service(rec):
                            continue
                        built.append(rec)
                    self._enrich_stations_with_system_security(built)
                    for rec in built:
                        if rec.get("is_criminal_security"):
                            continue
                        gov_blob = f"{rec['government']} {rec['system_government']} {rec['system_security']}".lower()
                        if "anarchy" in gov_blob or "criminal" in gov_blob:
                            continue
                        if _is_bm_closed_by_power_or_lockdown(rec):
                            continue
                        rec["bm_status_label"] = "Verified 4.5 BM" if rec.get("verified_45") else "Unverified Pre-4.5 BM"
                        skey = f"{rec['system'].lower()}::{rec['name'].lower()}"
                        by_key[skey] = rec
                except Exception as exc:
                    spansh_error = str(exc)
                    logger.warning("[UNDERWORLD] find_lawful_black_markets Spansh error: %s", exc)

            local = self._get_local_places(reference_pos=reference_pos, limit=60)
            for ls in local.get("black_markets") or []:
                rec = self._build_station_record(ls, source="Local Cache")
                if not rec["name"] or not rec["system"] or is_excluded_station(rec["name"], rec["type"]):
                    continue
                if isinstance(rec.get("distance_ly"), (int, float)) and rec["distance_ly"] > rad:
                    continue
                if rec.get("is_criminal_security"):
                    continue
                gov_blob = f"{rec['government']} {rec['system_government']} {rec['system_security']}".lower()
                if "anarchy" in gov_blob or "criminal" in gov_blob:
                    continue
                if _is_bm_closed_by_power_or_lockdown(rec):
                    continue
                rec["bm_status_label"] = "Verified 4.5 BM" if rec.get("verified_45") else "Unverified Pre-4.5 BM"
                skey = f"{rec['system'].lower()}::{rec['name'].lower()}"
                if skey in by_key:
                    if rec["verified_45"]:
                        by_key[skey]["verified_45"] = True
                        by_key[skey]["bm_status_label"] = "Verified 4.5 BM"
                    by_key[skey]["source"] = "Spansh + Local"
                else:
                    by_key[skey] = rec

            merged = sorted(
                by_key.values(),
                key=lambda x: (
                    0 if isinstance(x.get("distance_ly"), (int, float)) else 1,
                    float(x["distance_ly"]) if isinstance(x.get("distance_ly"), (int, float)) else 9e9,
                    int(x["distance_ls"]) if isinstance(x.get("distance_ls"), (int, float)) else 9e9,
                    x["name"].lower(),
                ),
            )
            if not spansh_error:
                self._set_cached(cache_key, merged)

        filtered = [
            st for st in merged
            if _pad_fits(st.get("max_pad", "M"), pad_req)
            and (not verified_only or bool(st.get("verified_45")))
        ]

        return {
            "success": True,
            "reference_system": ref_sys or "Unknown",
            "radius_ly": rad,
            "min_pad": pad_req,
            "verified_only": bool(verified_only),
            "stations": filtered[:35],
            "total": len(filtered),
            "warning": spansh_error or "",
        }

    def find_record_cleaners(
        self,
        reference_system: str,
        radius_ly: float = 80.0,
        min_pad: str = "M",
        high_criminal_only: bool = False,
        reference_pos: Any = None,
    ) -> Dict[str, Any]:
        """
        Finds Record Cleaners (`UnderworldContact` / Spansh service match) merging
        Spansh `/api/stations/search` + local `history.db`, pinning confirmed hits
        at top and backfilling permanent Medium/High Criminal NPC starports as
        `Candidate Cleaner` when confirmed hits < 5.
        """
        ref_sys = str(reference_system or "").strip()
        rad = max(5.0, min(300.0, float(radius_ly or 80.0)))
        pad_req = _normalize_pad(min_pad)
        cache_key = f"record_cleaners:{ref_sys.lower()}:{rad:.0f}:{pad_req}"

        cleaner_svcs = self._resolve_cleaner_service_names()
        merged = self._get_cached(cache_key)
        spansh_error = ""

        if merged is None:
            by_key: Dict[str, Dict[str, Any]] = {}
            spansh_rows: List[Dict[str, Any]] = []

            if cleaner_svcs and ref_sys and ref_sys.lower() not in ("unknown", "—", "none"):
                payload = {
                    "filters": {
                        "services": [{"name": s} for s in cleaner_svcs[:4]],
                        "type": {"value": PERMANENT_NPC_STATION_TYPES},
                        "distance": {"min": "0", "max": str(int(round(rad)))},
                    },
                    "sort": [{"distance": {"direction": "asc"}}],
                    "size": 80,
                    "page": 0,
                    "reference_system": ref_sys,
                }
                try:
                    raw = self._stations_fetcher(payload, 6.0)
                    for row in (raw.get("results") if isinstance(raw, dict) else []) or []:
                        if not isinstance(row, dict):
                            continue
                        rec = self._build_station_record(row, source="Spansh")
                        if not rec["name"] or not rec["system"] or is_excluded_station(rec["name"], rec["type"]):
                            continue
                        rec["cleaner_status"] = "confirmed"
                        rec["cleaner_status_label"] = "Confirmed Cleaner"
                        spansh_rows.append(rec)
                except Exception as exc:
                    spansh_error = str(exc)
                    logger.warning("[UNDERWORLD] find_record_cleaners Spansh error: %s", exc)

            if spansh_rows:
                self._enrich_stations_with_system_security(spansh_rows)
                for rec in spansh_rows:
                    skey = f"{rec['system'].lower()}::{rec['name'].lower()}"
                    by_key[skey] = rec

            # Always merge local history.db Record Cleaners (e.g., Marusek Hub in LP 45-128)
            local = self._get_local_places(reference_pos=reference_pos, limit=60)
            for ls in local.get("record_cleaners") or []:
                rec = self._build_station_record(ls, source="Local Cache")
                if not rec["name"] or not rec["system"] or is_excluded_station(rec["name"], rec["type"]):
                    continue
                if isinstance(rec.get("distance_ly"), (int, float)) and rec["distance_ly"] > rad:
                    continue
                rec["cleaner_status"] = "confirmed"
                rec["cleaner_status_label"] = "Confirmed Cleaner"
                skey = f"{rec['system'].lower()}::{rec['name'].lower()}"
                if skey in by_key:
                    prev = by_key[skey]
                    if rec["clears_pfb"]:
                        prev["clears_pfb"] = True
                        prev["security_badge"] = "High Criminal — Clears Pilots' Fed Bounties (PFBs)"
                        prev["security_tier"] = "high"
                        prev["security_canon"] = "high_criminal"
                    if rec["system_security"] and rec["system_security"] != "Unknown":
                        prev["system_security"] = rec["system_security"]
                    if rec["verified_45"]:
                        prev["verified_45"] = True
                    if prev.get("distance_ly") is None and rec.get("distance_ly") is not None:
                        prev["distance_ly"] = rec["distance_ly"]
                    prev["cleaner_status"] = "confirmed"
                    prev["cleaner_status_label"] = "Confirmed Cleaner"
                    prev["source"] = "Spansh + Local"
                else:
                    by_key[skey] = rec

            confirmed_fitting = sum(
                1 for st in by_key.values() if _pad_fits(st.get("max_pad", "M"), pad_req)
            )
            if confirmed_fitting < 5:
                cand_pool, cand_err = self._find_criminal_markets_with_status(
                    ref_sys,
                    radius_ly=rad,
                    min_pad=pad_req,
                    reference_pos=reference_pos,
                    require_market=False,
                )
                if cand_err and not spansh_error:
                    spansh_error = cand_err
                self._enrich_stations_with_system_security(cand_pool)
                added = 0
                for cand in cand_pool:
                    skey = f"{cand['system'].lower()}::{cand['name'].lower()}"
                    if skey in by_key:
                        continue
                    canon = cand.get("security_canon") or "unknown"
                    gov_blob = f"{cand.get('government') or ''} {cand.get('system_government') or ''}".lower()
                    if canon not in ("high_criminal", "medium_criminal", "anarchy") and "anarchy" not in gov_blob and "criminal" not in gov_blob:
                        continue
                    c_copy = dict(cand)
                    c_copy["cleaner_status"] = "candidate"
                    if canon == "high_criminal":
                        c_copy["clears_pfb"] = True
                        c_copy["cleaner_status_label"] = "Candidate Cleaner — High Criminal"
                        c_copy["security_badge"] = "High Criminal — Clears Pilots' Fed Bounties (PFBs)"
                    elif canon == "medium_criminal":
                        c_copy["cleaner_status_label"] = "Candidate Cleaner — Med Criminal"
                        c_copy["security_badge"] = "Medium Criminal"
                    else:
                        c_copy["cleaner_status_label"] = "Candidate Cleaner — Anarchy"
                        c_copy["security_badge"] = c_copy.get("system_security") or "Anarchy (Pre-4.5)"
                    by_key[skey] = c_copy
                    added += 1
                    if len(by_key) >= 15:
                        break

            merged = sorted(
                by_key.values(),
                key=lambda x: (
                    0 if x.get("cleaner_status") == "confirmed" else 1,
                    0 if x.get("clears_pfb") else 1,
                    0 if isinstance(x.get("distance_ly"), (int, float)) else 1,
                    float(x["distance_ly"]) if isinstance(x.get("distance_ly"), (int, float)) else 9e9,
                    x["name"].lower(),
                ),
            )
            if not spansh_error:
                self._set_cached(cache_key, merged)

        filtered = [
            st for st in merged
            if _pad_fits(st.get("max_pad", "M"), pad_req)
            and (not high_criminal_only or bool(st.get("clears_pfb")))
        ]
        # Keep all confirmed hits + backfill up to 15 total when candidates are included
        confirmed_rows = [st for st in filtered if st.get("cleaner_status") == "confirmed"]
        candidate_rows = [st for st in filtered if st.get("cleaner_status") != "confirmed"]
        capped_rows = confirmed_rows + candidate_rows[: max(0, 15 - len(confirmed_rows))]

        return {
            "success": True,
            "reference_system": ref_sys or "Unknown",
            "radius_ly": rad,
            "min_pad": pad_req,
            "high_criminal_only": bool(high_criminal_only),
            "spansh_cleaner_services": cleaner_svcs,
            "stations": capped_rows[:35],
            "total": len(capped_rows),
            "warning": spansh_error or "",
        }

    def _find_criminal_markets(
        self,
        reference_system: str,
        radius_ly: float = 40.0,
        min_pad: str = "M",
        reference_pos: Any = None,
        require_market: bool = True,
    ) -> List[Dict[str, Any]]:
        rows, _err = self._find_criminal_markets_with_status(
            reference_system,
            radius_ly=radius_ly,
            min_pad=min_pad,
            reference_pos=reference_pos,
            require_market=require_market,
        )
        return rows

    def _find_criminal_markets_with_status(
        self,
        reference_system: str,
        radius_ly: float = 40.0,
        min_pad: str = "M",
        reference_pos: Any = None,
        require_market: bool = True,
    ) -> Tuple[List[Dict[str, Any]], str]:
        ref_sys = str(reference_system or "").strip()
        rad = max(5.0, min(250.0, float(radius_ly or 40.0)))
        pad_req = _normalize_pad(min_pad)
        cache_key = f"crim_mkts:{ref_sys.lower()}:{rad:.0f}:{'m' if require_market else 'any'}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return [s for s in cached if _pad_fits(s.get("max_pad", "M"), pad_req)], ""

        spansh_error = ""
        by_key: Dict[str, Dict[str, Any]] = {}
        if ref_sys and ref_sys.lower() not in ("unknown", "—", "none"):
            gov_vals = self._resolve_criminal_government_values("station")
            filters: Dict[str, Any] = {
                "government": {"value": gov_vals},
                "type": {"value": PERMANENT_NPC_STATION_TYPES},
                "distance": {"min": "0", "max": str(int(round(rad)))},
            }
            if require_market:
                filters["has_market"] = {"value": True}
            payload = {
                "filters": filters,
                "sort": [{"distance": {"direction": "asc"}}],
                "size": 80,
                "page": 0,
                "reference_system": ref_sys,
            }
            try:
                raw = self._stations_fetcher(payload, 6.0)
                built: List[Dict[str, Any]] = []
                for row in (raw.get("results") if isinstance(raw, dict) else []) or []:
                    if not isinstance(row, dict):
                        continue
                    rec = self._build_station_record(row, source="Spansh")
                    if not rec["name"] or not rec["system"] or is_excluded_station(rec["name"], rec["type"]):
                        continue
                    built.append(rec)
                self._enrich_stations_with_system_security(built)
                for rec in built:
                    by_key[f"{rec['system'].lower()}::{rec['name'].lower()}"] = rec
            except Exception as exc:
                spansh_error = str(exc)
                logger.warning("[UNDERWORLD] _find_criminal_markets Spansh error: %s", exc)

        local = self._get_local_places(reference_pos=reference_pos, limit=40)
        for ls in local.get("criminal_ports") or []:
            if require_market and not ls.get("has_criminal_market") and not ls.get("is_criminal_port"):
                continue
            rec = self._build_station_record(ls, source="Local Cache")
            if not rec["name"] or not rec["system"] or is_excluded_station(rec["name"], rec["type"]):
                continue
            if isinstance(rec.get("distance_ly"), (int, float)) and rec["distance_ly"] > rad:
                continue
            skey = f"{rec['system'].lower()}::{rec['name'].lower()}"
            if skey in by_key:
                if rec["verified_45"]:
                    by_key[skey]["verified_45"] = True
                if rec.get("clears_pfb"):
                    by_key[skey]["clears_pfb"] = True
                    by_key[skey]["security_canon"] = "high_criminal"
                by_key[skey]["source"] = "Spansh + Local"
            else:
                by_key[skey] = rec

        out = sorted(
            by_key.values(),
            key=lambda x: (
                0 if x.get("verified_45") else 1,
                0 if isinstance(x.get("distance_ly"), (int, float)) else 1,
                float(x["distance_ly"]) if isinstance(x.get("distance_ly"), (int, float)) else 9e9,
                x["name"].lower(),
            ),
        )
        if not spansh_error:
            self._set_cached(cache_key, out)
        return [s for s in out if _pad_fits(s.get("max_pad", "M"), pad_req)], spansh_error

    def plan_smuggling_corridor(
        self,
        reference_system: str,
        jump_range_ly: float = 50.0,
        cargo_capacity: int = 256,
        min_pad: str = "M",
        max_source_ly: float = 40.0,
        max_drop_ly: float = 45.0,
        current_station: str = "",
        current_station_is_criminal: bool = False,
        reference_pos: Any = None,
    ) -> Dict[str, Any]:
        """
        Plans 2-leg smuggling corridors (`Smuggling Run A -> B`):
          Leg A: Criminal Commodities Market (or currently docked Criminal port)
          Leg B: Nearby Lawful Black Market matching source contraband & estimating profit/risk
        """
        ref_sys = str(reference_system or "").strip()
        jr = max(5.0, float(jump_range_ly or 50.0))
        cap = max(1, int(cargo_capacity or 256))
        pad_req = _normalize_pad(min_pad)
        src_rad = max(5.0, float(max_source_ly or 40.0))
        drop_rad = max(float(max_drop_ly or 45.0), min(180.0, jr * 2.0))

        sources: List[Dict[str, Any]] = []
        if current_station_is_criminal and current_station and ref_sys and not is_excluded_station(current_station, ""):
            sources.append({
                "name": str(current_station).strip(),
                "system": ref_sys,
                "type": "Docked Criminal Port",
                "max_pad": pad_req,
                "distance_ly": 0.0,
                "distance_ls": 0,
                "verified_45": True,
                "coords": reference_pos if isinstance(reference_pos, list) else None,
                "market": [],
                "source": "Docked Now",
            })

        warnings: List[str] = []
        crim_mkts, crim_err = self._find_criminal_markets_with_status(
            ref_sys,
            radius_ly=src_rad,
            min_pad=pad_req,
            reference_pos=reference_pos,
        )
        if crim_err:
            warnings.append(crim_err)
        effective_src_rad = src_rad
        if not crim_mkts and not current_station_is_criminal and not crim_err:
            expanded_rad = min(250.0, max(80.0, src_rad * 2.0))
            if expanded_rad > src_rad:
                crim_mkts, exp_err = self._find_criminal_markets_with_status(
                    ref_sys,
                    radius_ly=expanded_rad,
                    min_pad=pad_req,
                    reference_pos=reference_pos,
                )
                if exp_err:
                    warnings.append(exp_err)
                elif crim_mkts:
                    effective_src_rad = expanded_rad
                    warnings.append(f"Expanded source search from {src_rad:.0f} LY to {expanded_rad:.0f} LY.")

        seen_src = {f"{s['system'].lower()}::{s['name'].lower()}" for s in sources}
        for cm in crim_mkts:
            if is_excluded_station(cm.get("name"), cm.get("type")):
                continue
            skey = f"{cm['system'].lower()}::{cm['name'].lower()}"
            if skey not in seen_src:
                seen_src.add(skey)
                sources.append(cm)
            elif not sources[0].get("market") and cm.get("market"):
                sources[0]["market"] = cm.get("market")

        if not sources:
            return {
                "success": True,
                "reference_system": ref_sys or "Unknown",
                "jump_range_ly": round(jr, 2),
                "cargo_capacity": cap,
                "min_pad": pad_req,
                "corridors": [],
                "total": 0,
                "warning": "; ".join(w for w in warnings if w),
                "message": f"No Criminal commodity ports found within {effective_src_rad:.0f} LY of {ref_sys or 'current system'}.",
            }

        bm_candidates: List[Dict[str, Any]] = []
        seen_bm: Set[str] = set()
        query_roots: List[str] = []
        for s in sources[:3]:
            if s["system"] and s["system"].lower() not in [q.lower() for q in query_roots]:
                query_roots.append(s["system"])
        if ref_sys and ref_sys.lower() not in [q.lower() for q in query_roots]:
            query_roots.append(ref_sys)

        for root_sys in query_roots[:2]:
            bm_res = self.find_lawful_black_markets(
                root_sys,
                radius_ly=drop_rad,
                min_pad=pad_req,
                verified_only=False,
                reference_pos=reference_pos,
            )
            if bm_res.get("warning"):
                warnings.append(str(bm_res["warning"]))
            for bm in bm_res.get("stations") or []:
                if is_excluded_station(bm.get("name"), bm.get("type")):
                    continue
                bkey = f"{bm['system'].lower()}::{bm['name'].lower()}"
                if bkey not in seen_bm:
                    seen_bm.add(bkey)
                    bm_candidates.append({**bm, "_queried_from": root_sys.lower()})

        corridors: List[Dict[str, Any]] = []
        for src in sources[:6]:
            leg_a_ly = float(src.get("distance_ly") or 0.0)
            est_jumps_a = 0 if leg_a_ly <= 0.01 else max(1, int(math.ceil(leg_a_ly / jr)))
            for bm in bm_candidates:
                if bm["system"].lower() == src["system"].lower():
                    continue
                if bm.get("_queried_from") == src["system"].lower() and isinstance(bm.get("distance_ly"), (int, float)):
                    leg_b_ly = float(bm["distance_ly"])
                else:
                    eu = _euclidean_ly(src.get("coords"), bm.get("coords"))
                    if eu is not None:
                        leg_b_ly = eu
                    elif isinstance(bm.get("distance_ly"), (int, float)):
                        leg_b_ly = float(bm["distance_ly"])
                    else:
                        continue
                if leg_b_ly > drop_rad:
                    continue
                est_jumps_b = max(1, int(math.ceil(leg_b_ly / jr)))
                total_jumps = est_jumps_a + est_jumps_b
                verified_both = bool(bm.get("verified_45"))
                dist_ls_drop = bm.get("distance_ls")
                ls_penalty = (float(dist_ls_drop) / 2000.0) if isinstance(dist_ls_drop, (int, float)) else 1.5

                match_info = _match_contraband_and_profit(src, bm, cargo_capacity=cap)
                drop_sec = bm.get("system_security") or "Unknown"
                drop_stype = bm.get("type") or "Station"
                risk_level = _compute_drop_risk(drop_sec, drop_stype)
                profit_mid = (match_info["est_profit_low"] + match_info["est_profit_high"]) / 2.0
                profit_bonus = min(40.0, profit_mid / 25000.0)
                confirm_bonus = 55.0 if match_info["prohibited_confirmed"] else 0.0
                ver_bonus = 45.0 if verified_both else 0.0
                prohib_mismatch_pen = 120.0 if (bm.get("prohibited_commodities") and not match_info["prohibited_confirmed"]) else 0.0
                risk_pen = 6.0 if risk_level == "high" else (2.0 if risk_level == "medium" else 0.0)

                score = (
                    (total_jumps * 8.0)
                    + (leg_a_ly * 0.2)
                    + (leg_b_ly * 0.25)
                    + ls_penalty
                    + risk_pen
                    + prohib_mismatch_pen
                    - confirm_bonus
                    - profit_bonus
                    - ver_bonus
                )
                corridors.append({
                    "source_system": src["system"],
                    "source_station": src["name"],
                    "source_type": src.get("type") or "Station",
                    "source_pad": src.get("max_pad", pad_req),
                    "source_distance_ls": src.get("distance_ls"),
                    "source_verified_45": bool(src.get("verified_45")),
                    "source_origin": src.get("source", "Spansh"),
                    "drop_system": bm["system"],
                    "drop_station": bm["name"],
                    "drop_station_type": drop_stype,
                    "drop_pad": bm.get("max_pad", pad_req),
                    "drop_verified_45": bool(bm.get("verified_45")),
                    "bm_status_label": "Verified 4.5 BM" if verified_both else "Unverified Pre-4.5 BM",
                    "drop_distance_ls": dist_ls_drop,
                    "drop_government": bm.get("system_government") or bm.get("government") or "",
                    "drop_security": drop_sec,
                    "risk_level": risk_level,
                    "recommended_cargo": match_info["recommended_cargo"],
                    "prohibited_confirmed": match_info["prohibited_confirmed"],
                    "prohibition_label": match_info["prohibition_label"],
                    "est_profit_low": match_info["est_profit_low"],
                    "est_profit_high": match_info["est_profit_high"],
                    "est_profit_label": match_info["est_profit_label"],
                    "leg_a_ly": round(leg_a_ly, 2),
                    "leg_b_ly": round(leg_b_ly, 2),
                    "total_ly": round(leg_a_ly + leg_b_ly, 2),
                    "est_jumps_a": est_jumps_a,
                    "est_jumps_b": est_jumps_b,
                    "total_jumps": total_jumps,
                    "verified_45": verified_both,
                    "_score": round(score, 2),
                })

        corridors.sort(key=lambda c: (c["_score"], c["total_jumps"], c["total_ly"]))
        dedup_corridors: List[Dict[str, Any]] = []
        seen_pairs: Set[Tuple[str, str, str, str]] = set()
        for c in corridors:
            pk = (c["source_system"].lower(), c["source_station"].lower(), c["drop_system"].lower(), c["drop_station"].lower())
            if pk in seen_pairs:
                continue
            seen_pairs.add(pk)
            clean_c = {k: v for k, v in c.items() if k != "_score"}
            dedup_corridors.append(clean_c)
            if len(dedup_corridors) >= 12:
                break

        return {
            "success": True,
            "reference_system": ref_sys or "Unknown",
            "jump_range_ly": round(jr, 2),
            "cargo_capacity": cap,
            "min_pad": pad_req,
            "corridors": dedup_corridors,
            "total": len(dedup_corridors),
            "warning": "; ".join(dict.fromkeys(w for w in warnings if w)),
        }

    def plan_shadow_run(
        self,
        reference_system: str,
        hops: int = 5,
        jump_range_ly: float = 50.0,
        cargo_capacity: int = 256,
        min_pad: str = "M",
        max_leg_ly: float = 45.0,
        exclude_station_keys: Optional[Iterable[str]] = None,
        reference_pos: Any = None,
    ) -> Dict[str, Any]:
        """
        Plans a multi-hop pure smuggling circuit (`Shadow Run`), where each Hop is a
        complete `Criminal Market (Buy) -> Lawful Black Market (Sell)` pair using
        non-repeating stations. Keeps Spansh queries fast and bounded across hops.
        """
        ref_sys = str(reference_system or "").strip()
        req_hops = max(2, min(20, int(hops or 5)))
        jr = max(5.0, float(jump_range_ly or 50.0))
        cap = max(1, int(cargo_capacity or 256))
        pad_req = _normalize_pad(min_pad)
        leg_cap = max(10.0, min(180.0, float(max_leg_ly or 45.0)))
        pool_rad = max(leg_cap * 1.8, jr * 2.5, 80.0)

        used_stations: Set[str] = {
            str(k or "").strip().lower() for k in (exclude_station_keys or []) if str(k or "").strip()
        }

        def _stn_key(st: Dict[str, Any]) -> str:
            return f"{str(st.get('system') or '').strip().lower()}::{str(st.get('name') or '').strip().lower()}"

        crim_pool: Dict[str, Dict[str, Any]] = {}
        bm_pool: Dict[str, Dict[str, Any]] = {}
        frontier_queries = 0
        warnings: List[str] = []

        def _refresh_pools(anchor_sys: str, anchor_pos: Any = None) -> None:
            nonlocal frontier_queries
            if frontier_queries >= 4 or not anchor_sys or anchor_sys.lower() in ("unknown", "—", "none"):
                return
            frontier_queries += 1
            crim_rows, c_err = self._find_criminal_markets_with_status(anchor_sys, radius_ly=pool_rad, min_pad=pad_req, reference_pos=anchor_pos)
            if c_err:
                warnings.append(c_err)
            for cm in crim_rows:
                if is_excluded_station(cm.get("name"), cm.get("type")):
                    continue
                crim_pool.setdefault(_stn_key(cm), cm)
            bm_res = self.find_lawful_black_markets(anchor_sys, radius_ly=pool_rad, min_pad=pad_req, verified_only=False, reference_pos=anchor_pos)
            if bm_res.get("warning"):
                warnings.append(str(bm_res["warning"]))
            for bm in (bm_res.get("stations") or []):
                if is_excluded_station(bm.get("name"), bm.get("type")):
                    continue
                bm_pool.setdefault(_stn_key(bm), bm)

        _refresh_pools(ref_sys, reference_pos)

        frontier_sys = ref_sys
        frontier_pos = reference_pos if isinstance(reference_pos, list) else None
        prev_drop_rec: Optional[Dict[str, Any]] = None
        hop_list: List[Dict[str, Any]] = []
        total_ly = 0.0
        sum_low = 0
        sum_high = 0

        for h_idx in range(1, req_hops + 1):
            unused_crim = [s for k, s in crim_pool.items() if k not in used_stations]
            unused_bm = [s for k, s in bm_pool.items() if k not in used_stations]
            if (len(unused_crim) < 2 or len(unused_bm) < 2) and frontier_queries < 4:
                _refresh_pools(frontier_sys, frontier_pos)
                unused_crim = [s for k, s in crim_pool.items() if k not in used_stations]
                unused_bm = [s for k, s in bm_pool.items() if k not in used_stations]

            if not unused_crim or not unused_bm:
                break

            # Rank candidate sources closest to frontier_pos / frontier_sys
            def _dist_to_frontier(st: Dict[str, Any]) -> float:
                if str(st.get("system") or "").strip().lower() == frontier_sys.lower():
                    return 0.0
                eu = _euclidean_ly(frontier_pos, st.get("coords"))
                if eu is not None:
                    return eu
                dl = st.get("distance_ly")
                return float(dl) if isinstance(dl, (int, float)) else 35.0

            unused_crim.sort(key=lambda s: (_dist_to_frontier(s), 0 if s.get("verified_45") else 1, s["name"].lower()))

            verified_unused_bm = [
                b for b in unused_bm
                if b.get("verified_45") and (_has_confirmed_bm_service(b) or str(b.get("source") or "").startswith("Local"))
            ]
            bm_search_pool = verified_unused_bm if verified_unused_bm else unused_bm

            best_pair: Optional[Tuple[float, Dict[str, Any], Dict[str, Any], Dict[str, Any], float, float]] = None
            for src in unused_crim[:8]:
                d_to_src = _dist_to_frontier(src)
                for bm in bm_search_pool:
                    if bm["system"].lower() == src["system"].lower():
                        continue
                    eu_leg = _euclidean_ly(src.get("coords"), bm.get("coords"))
                    if eu_leg is not None:
                        leg_dist = eu_leg
                    elif isinstance(bm.get("distance_ly"), (int, float)) and isinstance(src.get("distance_ly"), (int, float)):
                        leg_dist = max(5.0, abs(float(bm["distance_ly"]) - float(src["distance_ly"])) + 12.0)
                    elif isinstance(bm.get("distance_ly"), (int, float)):
                        leg_dist = float(bm["distance_ly"])
                    else:
                        leg_dist = 20.0
                    # Allow soft cap fallback if nothing fits strictly inside leg_cap
                    over_cap_pen = max(0.0, leg_dist - leg_cap) * 3.0
                    match_info = _match_contraband_and_profit(src, bm, cargo_capacity=cap)
                    drop_sec = bm.get("system_security") or "Unknown"
                    risk_lvl = _compute_drop_risk(drop_sec, bm.get("type"))
                    mid_p = (match_info["est_profit_low"] + match_info["est_profit_high"]) / 2.0
                    ls_pen = (float(bm["distance_ls"]) / 2500.0) if isinstance(bm.get("distance_ls"), (int, float)) else 1.2
                    prohib_mismatch_pen = 120.0 if (bm.get("prohibited_commodities") and not match_info["prohibited_confirmed"]) else 0.0
                    score = (
                        (d_to_src * 0.45)
                        + (leg_dist * 0.55)
                        + over_cap_pen
                        + ls_pen
                        + prohib_mismatch_pen
                        - (55.0 if match_info["prohibited_confirmed"] else 0.0)
                        - min(35.0, mid_p / 25000.0)
                        - (45.0 if bm.get("verified_45") else 0.0)
                    )
                    if best_pair is None or score < best_pair[0]:
                        best_pair = (score, src, bm, match_info, d_to_src, leg_dist)

            if best_pair is None and bm_search_pool is verified_unused_bm and len(unused_bm) > len(verified_unused_bm):
                for src in unused_crim[:8]:
                    d_to_src = _dist_to_frontier(src)
                    for bm in unused_bm:
                        if bm["system"].lower() == src["system"].lower():
                            continue
                        eu_leg = _euclidean_ly(src.get("coords"), bm.get("coords"))
                        leg_dist = eu_leg if eu_leg is not None else (float(bm["distance_ly"]) if isinstance(bm.get("distance_ly"), (int, float)) else 20.0)
                        match_info = _match_contraband_and_profit(src, bm, cargo_capacity=cap)
                        prohib_mismatch_pen = 120.0 if (bm.get("prohibited_commodities") and not match_info["prohibited_confirmed"]) else 0.0
                        score = (d_to_src * 0.45) + (leg_dist * 0.55) + prohib_mismatch_pen - (55.0 if match_info["prohibited_confirmed"] else 0.0)
                        if best_pair is None or score < best_pair[0]:
                            best_pair = (score, src, bm, match_info, d_to_src, leg_dist)

            if best_pair is None:
                break

            _, src, bm, match_info, d_to_src, leg_dist = best_pair
            used_stations.add(_stn_key(src))
            used_stations.add(_stn_key(bm))

            hop_ly = round((d_to_src if d_to_src > 0 else 0.0) + leg_dist, 2)
            jumps_a = 0 if d_to_src <= 0.01 else max(1, int(math.ceil(d_to_src / jr)))
            jumps_b = max(1, int(math.ceil(leg_dist / jr)))
            drop_sec = bm.get("system_security") or "Unknown"
            drop_stype = bm.get("type") or "Station"
            risk_lvl = _compute_drop_risk(drop_sec, drop_stype)

            if hop_list and prev_drop_rec is not None:
                legal_bh = _match_legal_backhaul(prev_drop_rec, src, cargo_capacity=cap)
                hop_list[-1]["legal_backhaul"] = legal_bh
                sum_low += int(legal_bh.get("est_profit_low") or 0)
                sum_high += int(legal_bh.get("est_profit_high") or 0)

            hop_list.append({
                "hop_index": len(hop_list) + 1,
                "source_system": src["system"],
                "source_station": src["name"],
                "source_type": src.get("type") or "Station",
                "source_pad": src.get("max_pad", pad_req),
                "source_ls": src.get("distance_ls"),
                "drop_system": bm["system"],
                "drop_station": bm["name"],
                "drop_station_type": drop_stype,
                "drop_pad": bm.get("max_pad", pad_req),
                "drop_ls": bm.get("distance_ls"),
                "drop_security": drop_sec,
                "risk_level": risk_lvl,
                "verified_45": bool(bm.get("verified_45")),
                "bm_status_label": "Verified 4.5 BM" if bool(bm.get("verified_45")) else "Unverified Pre-4.5 BM",
                "leg_ly": round(leg_dist, 2),
                "approach_ly": round(d_to_src, 2),
                "hop_total_ly": hop_ly,
                "jumps": jumps_a + jumps_b,
                "recommended_cargo": match_info["recommended_cargo"],
                "prohibited_confirmed": match_info["prohibited_confirmed"],
                "prohibition_label": match_info["prohibition_label"],
                "est_profit_low": match_info["est_profit_low"],
                "est_profit_high": match_info["est_profit_high"],
                "est_profit_label": match_info["est_profit_label"],
            })
            total_ly += hop_ly
            sum_low += int(match_info["est_profit_low"])
            sum_high += int(match_info["est_profit_high"])
            frontier_sys = bm["system"]
            frontier_pos = bm.get("coords") or frontier_pos
            prev_drop_rec = bm

        if not hop_list:
            warn_txt = "; ".join(dict.fromkeys(w for w in warnings if w))
            return {
                "success": False,
                "run_type": "shadow_run",
                "reference_system": ref_sys or "Unknown",
                "requested_hops": req_hops,
                "total_hops": 0,
                "total_stops": 0,
                "total_ly": 0.0,
                "cargo_capacity": cap,
                "jump_range_ly": round(jr, 2),
                "min_pad": pad_req,
                "max_leg_ly": leg_cap,
                "total_est_profit_low": 0,
                "total_est_profit_high": 0,
                "total_est_profit_label": "Est. margin varies",
                "hops": [],
                "warning": warn_txt,
                "error": warn_txt or f"Insufficient Criminal Market -> Lawful Black Market pairs near {ref_sys or 'current system'}.",
            }

        return {
            "success": True,
            "run_type": "shadow_run",
            "reference_system": ref_sys or "Unknown",
            "requested_hops": req_hops,
            "total_hops": len(hop_list),
            "total_stops": len(hop_list) * 2,
            "total_ly": round(total_ly, 1),
            "cargo_capacity": cap,
            "jump_range_ly": round(jr, 2),
            "min_pad": pad_req,
            "max_leg_ly": leg_cap,
            "total_est_profit_low": sum_low,
            "total_est_profit_high": sum_high,
            "total_est_profit_label": _format_profit_range(sum_low, sum_high, cap),
            "hops": hop_list,
            "warning": "; ".join(dict.fromkeys(w for w in warnings if w)),
        }

    # ------------------------------------------------------------------
    # Self-Contained Active Smuggling Run / Shadow Run Tracker
    # ------------------------------------------------------------------

    @staticmethod
    def _flatten_hops_to_legs(hops: List[Dict[str, Any]], start_stop_idx: int = 1) -> List[Dict[str, Any]]:
        legs: List[Dict[str, Any]] = []
        stop_counter = start_stop_idx
        prev_backhaul_name = ""
        total_hops = len(hops)
        for idx, h in enumerate(hops):
            h_idx = int(h.get("hop_index") or 1)
            rc = h.get("recommended_cargo") if isinstance(h.get("recommended_cargo"), dict) else {}
            cargo_name = str(rc.get("name") or h.get("cargo_hint") or "Contraband").strip()
            buy_cr = int(rc.get("buy_price") or 0)
            cargo_hint = f"{cargo_name} ({buy_cr:,} Cr)" if buy_cr > 0 else cargo_name
            profit_lbl = str(h.get("est_profit_label") or "")
            risk_lvl = str(h.get("risk_level") or "medium")
            src_sys = str(h.get("source_system") or "").strip()
            src_stn = str(h.get("source_station") or "").strip()
            drop_sys = str(h.get("drop_system") or "").strip()
            drop_stn = str(h.get("drop_station") or "").strip()
            leg_ly = h.get("leg_ly")
            next_hop = hops[idx + 1] if idx + 1 < total_hops else None

            src_sell_hint = f"Sell {prev_backhaul_name}" if prev_backhaul_name else ""
            src_buy_hint = f"Buy {cargo_name}"
            legs.append({
                "stop_index": stop_counter,
                "hop_index": h_idx,
                "action": "buy",
                "leg_type": "illegal",
                "system": src_sys,
                "station": src_stn,
                "pad": str(h.get("source_pad") or "M").strip(),
                "distance_ls": h.get("source_ls") if h.get("source_ls") is not None else h.get("source_distance_ls"),
                "distance_ly": float(leg_ly) if isinstance(leg_ly, (int, float)) else 0.0,
                "cargo_hint": cargo_hint,
                "sell_hint": src_sell_hint,
                "buy_hint": src_buy_hint,
                "destination_system": drop_sys,
                "destination_station": drop_stn,
                "est_profit_label": profit_lbl,
                "risk_level": "criminal",
                "drop_security": "",
                "prohibited_confirmed": bool(h.get("prohibited_confirmed")),
                "is_final_destination": False,
            })
            stop_counter += 1

            is_final = next_hop is None
            if not is_final:
                bh = h.get("legal_backhaul") if isinstance(h.get("legal_backhaul"), dict) else {}
                bh_name = str(bh.get("name") or "Legal Backhaul (Check Market)").strip()
                bh_profit_lbl = str(bh.get("est_profit_label") or "")
                next_src_sys = str(next_hop.get("source_system") or "").strip()
                next_src_stn = str(next_hop.get("source_station") or "").strip()
                app_ly = next_hop.get("approach_ly")
                drop_leg_type = "legal"
                drop_sell_hint = f"Sell {cargo_name} (Black Market)"
                drop_buy_hint = f"Buy {bh_name}"
                drop_dest_sys = next_src_sys
                drop_dest_stn = next_src_stn
                drop_dist_ly = float(app_ly) if isinstance(app_ly, (int, float)) else 0.0
                drop_profit_lbl = f"{profit_lbl} | Backhaul: {bh_profit_lbl}" if (profit_lbl and bh_profit_lbl) else (profit_lbl or bh_profit_lbl)
                prev_backhaul_name = bh_name
            else:
                drop_leg_type = "final_sell"
                drop_sell_hint = f"Sell {cargo_name} (Black Market)"
                drop_buy_hint = ""
                drop_dest_sys = ""
                drop_dest_stn = ""
                drop_dist_ly = 0.0
                drop_profit_lbl = profit_lbl
                prev_backhaul_name = ""

            legs.append({
                "stop_index": stop_counter,
                "hop_index": h_idx,
                "action": "sell",
                "leg_type": drop_leg_type,
                "system": drop_sys,
                "station": drop_stn,
                "pad": str(h.get("drop_pad") or "M").strip(),
                "distance_ls": h.get("drop_ls") if h.get("drop_ls") is not None else h.get("drop_distance_ls"),
                "distance_ly": drop_dist_ly,
                "cargo_hint": f"Sell {cargo_name} (Black Market)",
                "sell_hint": drop_sell_hint,
                "buy_hint": drop_buy_hint,
                "destination_system": drop_dest_sys,
                "destination_station": drop_dest_stn,
                "est_profit_label": drop_profit_lbl,
                "risk_level": risk_lvl,
                "drop_security": str(h.get("drop_security") or "").strip(),
                "prohibited_confirmed": bool(h.get("prohibited_confirmed")),
                "is_final_destination": is_final,
            })
            stop_counter += 1
        return legs

    def _snapshot_active_run_locked(self) -> Optional[Dict[str, Any]]:
        if not self._active_run:
            return None
        r = copy.deepcopy(self._active_run)
        legs = r.get("legs") or []
        idx = max(0, min(len(legs), int(r.get("current_leg_index") or 0)))
        completed = idx >= len(legs)
        current_leg = legs[idx] if not completed else None
        next_leg = legs[idx + 1] if (idx + 1) < len(legs) else None
        r["active"] = True
        r["completed"] = completed
        r["current_leg_index"] = idx
        r["current_leg"] = current_leg
        r["next_leg"] = next_leg
        r["total_stops"] = len(legs)
        return r

    def get_active_run(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._snapshot_active_run_locked()

    def start_run(
        self,
        run_payload: Dict[str, Any],
        current_system: str = "",
        current_station: str = "",
        docked: bool = False,
    ) -> Dict[str, Any]:
        """Starts a single `A -> B` smuggling run or multi-hop `Shadow Run`."""
        payload = run_payload if isinstance(run_payload, dict) else {}
        if isinstance(payload.get("hops"), list) and payload["hops"]:
            hops = [dict(h) for h in payload["hops"] if isinstance(h, dict)]
            run_type = "shadow_run"
        elif payload.get("source_system") and payload.get("drop_system"):
            hops = [{**payload, "hop_index": 1}]
            run_type = "smuggling_run"
        else:
            return {"success": False, "error": "Invalid corridor or Shadow Run payload."}

        legs = self._flatten_hops_to_legs(hops, start_stop_idx=1)
        if not legs:
            return {"success": False, "error": "Run contains no navigable stops."}

        visited: Set[str] = set()
        sum_low = 0
        sum_high = 0
        for h in hops:
            if h.get("source_system") and h.get("source_station"):
                visited.add(f"{h['source_system'].strip().lower()}::{h['source_station'].strip().lower()}")
            if h.get("drop_system") and h.get("drop_station"):
                visited.add(f"{h['drop_system'].strip().lower()}::{h['drop_station'].strip().lower()}")
            sum_low += int(h.get("est_profit_low") or 0)
            sum_high += int(h.get("est_profit_high") or 0)

        start_idx = 0
        cur_sys_low = str(current_system or "").strip().lower()
        cur_stn_low = str(current_station or "").strip().lower()
        leg0 = legs[0]
        if (
            leg0["action"] == "buy"
            and cur_sys_low
            and cur_sys_low == leg0["system"].lower()
            and (not cur_stn_low or cur_stn_low == leg0["station"].lower())
        ):
            if docked or len(legs) > 1:
                start_idx = 1

        cap = int(payload.get("cargo_capacity") or 256)
        jr = float(payload.get("jump_range_ly") or 50.0)
        min_pad = _normalize_pad(payload.get("min_pad") or hops[0].get("source_pad") or "M")
        max_leg_ly = float(payload.get("max_leg_ly") or 45.0)
        profit_lbl = str(payload.get("total_est_profit_label") or "").strip() or _format_profit_range(sum_low, sum_high, cap)

        with self._lock:
            self._active_run = {
                "run_type": run_type,
                "total_hops": len(hops),
                "total_stops": len(legs),
                "current_leg_index": start_idx,
                "hops": hops,
                "legs": legs,
                "visited_station_keys": sorted(visited),
                "cargo_capacity": cap,
                "jump_range_ly": jr,
                "min_pad": min_pad,
                "max_leg_ly": max_leg_ly,
                "total_est_profit_low": sum_low,
                "total_est_profit_high": sum_high,
                "total_est_profit_label": profit_lbl,
                "last_auto_stop": -1,
            }
            snap = self._snapshot_active_run_locked()

        target_sys = snap["current_leg"]["system"] if (snap and snap.get("current_leg")) else ""
        return {"success": True, "active_smuggling_run": snap, "target_system": target_sys}

    def advance_run(self, delta: int = 1) -> Dict[str, Any]:
        with self._lock:
            if not self._active_run:
                return {"success": False, "error": "No active smuggling run."}
            legs = self._active_run.get("legs") or []
            cur = int(self._active_run.get("current_leg_index") or 0)
            nxt = max(0, min(len(legs), cur + int(delta or 1)))
            self._active_run["current_leg_index"] = nxt
            snap = self._snapshot_active_run_locked()
        target_sys = snap["current_leg"]["system"] if (snap and snap.get("current_leg")) else ""
        return {"success": True, "active_smuggling_run": snap, "target_system": target_sys}

    def continue_shadow_run(self, extra_hops: int = 5, current_system: str = "") -> Dict[str, Any]:
        with self._lock:
            if not self._active_run:
                return {"success": False, "error": "No active smuggling run to extend."}
            hops_existing = list(self._active_run.get("hops") or [])
            visited = list(self._active_run.get("visited_station_keys") or [])
            anchor_sys = (
                str(hops_existing[-1].get("drop_system") or "").strip()
                if hops_existing
                else str(current_system or "").strip()
            )
            jr = float(self._active_run.get("jump_range_ly") or 50.0)
            cap = int(self._active_run.get("cargo_capacity") or 256)
            pad_req = str(self._active_run.get("min_pad") or "M")
            max_leg = float(self._active_run.get("max_leg_ly") or 45.0)

        add_res = self.plan_shadow_run(
            anchor_sys or current_system or "Sol",
            hops=max(2, min(20, int(extra_hops or 5))),
            jump_range_ly=jr,
            cargo_capacity=cap,
            min_pad=pad_req,
            max_leg_ly=max_leg,
            exclude_station_keys=visited,
        )
        new_hops = add_res.get("hops") or []
        if not add_res.get("success") or not new_hops:
            return {"success": False, "error": add_res.get("error") or "No additional unused smuggling hops found."}

        with self._lock:
            if not self._active_run:
                return {"success": False, "error": "Run was cleared."}
            base_hop_count = len(self._active_run.get("hops") or [])
            base_stop_count = len(self._active_run.get("legs") or [])
            renumbered: List[Dict[str, Any]] = []
            visited_set = set(self._active_run.get("visited_station_keys") or [])
            for idx, h in enumerate(new_hops, 1):
                hc = dict(h)
                hc["hop_index"] = base_hop_count + idx
                renumbered.append(hc)
                if hc.get("source_system") and hc.get("source_station"):
                    visited_set.add(f"{hc['source_system'].strip().lower()}::{hc['source_station'].strip().lower()}")
                if hc.get("drop_system") and hc.get("drop_station"):
                    visited_set.add(f"{hc['drop_system'].strip().lower()}::{hc['drop_station'].strip().lower()}")

            new_legs = self._flatten_hops_to_legs(renumbered, start_stop_idx=base_stop_count + 1)
            self._active_run["run_type"] = "shadow_run"
            self._active_run["hops"].extend(renumbered)
            self._active_run["legs"].extend(new_legs)
            self._active_run["total_hops"] = len(self._active_run["hops"])
            self._active_run["total_stops"] = len(self._active_run["legs"])
            self._active_run["visited_station_keys"] = sorted(visited_set)
            sum_low = int(self._active_run.get("total_est_profit_low") or 0) + int(add_res.get("total_est_profit_low") or 0)
            sum_high = int(self._active_run.get("total_est_profit_high") or 0) + int(add_res.get("total_est_profit_high") or 0)
            self._active_run["total_est_profit_low"] = sum_low
            self._active_run["total_est_profit_high"] = sum_high
            self._active_run["total_est_profit_label"] = _format_profit_range(sum_low, sum_high, cap)
            snap = self._snapshot_active_run_locked()

        target_sys = snap["current_leg"]["system"] if (snap and snap.get("current_leg")) else ""
        return {"success": True, "active_smuggling_run": snap, "added_hops": len(renumbered), "target_system": target_sys}

    def clear_run(self) -> Dict[str, Any]:
        with self._lock:
            self._active_run = None
        return {"success": True, "active_smuggling_run": None}

    def handle_live_event(self, event_type: str, raw_event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Auto-advances `active_smuggling_run` when live `FSDJump` or `Docked` matches
        the active leg's target system/station and returns next target system to copy.
        """
        if event_type not in ("FSDJump", "Docked") or not isinstance(raw_event, dict):
            return None
        ev_sys = str(raw_event.get("StarSystem") or "").strip().lower()
        ev_stn = str(raw_event.get("StationName") or "").strip().lower()

        with self._lock:
            if not self._active_run:
                return None
            legs = self._active_run.get("legs") or []
            idx = int(self._active_run.get("current_leg_index") or 0)
            if idx >= len(legs):
                return None
            leg = legs[idx]
            stop_idx = int(leg.get("stop_index") or (idx + 1))
            if self._active_run.get("last_auto_stop") == stop_idx:
                return None

            run_type = str(self._active_run.get("run_type") or "").strip().lower()
            leg_station = str(leg.get("station") or "").strip().lower()
            matched = False
            if event_type == "Docked":
                if ev_stn and ev_stn == leg_station:
                    if not ev_sys or ev_sys == str(leg.get("system") or "").strip().lower():
                        matched = True
            elif event_type == "FSDJump":
                if not (run_type == "shadow_run" and leg_station):
                    if ev_sys and ev_sys == str(leg.get("system") or "").strip().lower():
                        matched = True

            if not matched:
                return None

            self._active_run["last_auto_stop"] = stop_idx
            self._active_run["current_leg_index"] = min(len(legs), idx + 1)
            snap = self._snapshot_active_run_locked()
            next_sys = snap["current_leg"]["system"] if (snap and snap.get("current_leg")) else ""
            return {
                "advanced": True,
                "next_system": next_sys,
                "active_smuggling_run": snap,
            }


_ED_UNDERWORLD: Optional[UnderworldManager] = None


def get_ed_underworld_manager(journal_indexer: Any = None) -> UnderworldManager:
    global _ED_UNDERWORLD
    if _ED_UNDERWORLD is None:
        _ED_UNDERWORLD = UnderworldManager(journal_indexer=journal_indexer)
    elif journal_indexer is not None and _ED_UNDERWORLD.journal_indexer is None:
        _ED_UNDERWORLD.journal_indexer = journal_indexer
    return _ED_UNDERWORLD
