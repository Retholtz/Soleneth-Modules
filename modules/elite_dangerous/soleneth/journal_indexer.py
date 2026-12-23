"""
Elite Dangerous Incremental SQLite Journal Indexer.

Parses historical and live `Journal.*.log` files into a persistent SQLite
database in writable user data, provides tiny transient context bursts for
live telemetry (preventing LLM prompt bloat), and exposes read-only query
helpers for Commander history voice questions and UI bridge stats.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import glob
import json
import math
import os
import re
import sqlite3
import threading
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from core.logger import get_logger
from core.paths import user_data_path

logger = get_logger("EDJournalIndexer")

DEFAULT_JOURNAL_DIR = os.path.expandvars(
    r"%USERPROFILE%\Saved Games\Frontier Developments\Elite Dangerous"
)

INDEXED_EVENTS = frozenset(
    {
        "Location",
        "LoadGame",
        "Loadout",
        "FSDJump",
        "CarrierJump",
        "Docked",
        "ShipTargetted",
        "Bounty",
        "Scan",
        "SAAScanComplete",
        "ScanOrganic",
        "SellExplorationData",
        "MultiSellExplorationData",
        "SellOrganicData",
        "Died",
        "MissionCompleted",
        "Statistics",
        "Rank",
        "Progress",
    }
)


_STATS_EXTRACTION_SCHEMA: Dict[str, Tuple[str, ...]] = {
    "Exploration": (
        "Total_Hyperspace_Jumps",
        "Total_Hyperspace_Distance",
        "Systems_Visited",
        "Greatest_Distance_From_Start",
        "Exploration_Profits",
        "Planets_Scanned_To_Level_3",
        "Efficient_Scans",
        "Time_Played",
    ),
    "Exobiology": (
        "Organic_Genus_Encountered",
        "Organic_Species_Encountered",
        "Organic_Variant_Encountered",
        "Organic_Data_Profits",
        "Organic_Data",
        "First_Logged",
        "First_Logged_Profits",
        "Organic_Systems",
        "Organic_Planets",
    ),
    "Combat": (
        "Bounties_Claimed",
        "Bounty_Hunting_Profit",
        "Combat_Bonds",
        "Combat_Bond_Profits",
        "Assassinations",
    ),
    "Bank_Account": (
        "Current_Wealth",
        "Spent_On_Ships",
        "Spent_On_Outfitting",
        "Spent_On_Repairs",
        "Spent_On_Fuel",
        "Insurance_Claims",
    ),
    "Trading": (
        "Market_Profits",
        "Markets_Traded_With",
        "Resources_Traded",
    ),
    "Mining": (
        "Quantity_Mined",
        "Mining_Profits",
    ),
    "Crime": (
        "pfb_received",
        "pfb_total",
        "pfb_highest",
        "Total_Cleared_Unclaimed_Bounties",
        "Total_Cleared_Unclaimed_Crimes",
        "Payoff_shipscan_Count",
        "Payoff_shipscan_Total",
        "Payoff_contact_Count",
        "Payoff_contact_Total",
        "Payoff_underworld_Count",
        "Payoff_underworld_Total",
        "Piracy_Demands_Total",
        "Piracy_Demands_Trustworthy",
    ),
}

_ELITE_SUFFIX_RANKS = ("Elite", "Elite I", "Elite II", "Elite III", "Elite IV", "Elite V")

_RANK_NAMES: Dict[str, Tuple[str, ...]] = {
    "Combat": ("Harmless", "Mostly Harmless", "Novice", "Competent", "Expert", "Master", "Dangerous", "Deadly", *_ELITE_SUFFIX_RANKS),
    "Trade": ("Penniless", "Mostly Penniless", "Peddler", "Dealer", "Merchant", "Broker", "Entrepreneur", "Tycoon", *_ELITE_SUFFIX_RANKS),
    "Explore": ("Aimless", "Mostly Aimless", "Scout", "Surveyor", "Trailblazer", "Pathfinder", "Ranger", "Pioneer", *_ELITE_SUFFIX_RANKS),
    "Soldier": ("Defenceless", "Mostly Defenceless", "Rookie", "Soldier", "Gunslinger", "Warrior", "Gladiator", "Deadeye", *_ELITE_SUFFIX_RANKS),
    "Exobiologist": ("Directionless", "Mostly Directionless", "Compiler", "Collector", "Cataloguer", "Taxonomist", "Ecologist", "Geneticist", *_ELITE_SUFFIX_RANKS),
    "Federation": (
        "None", "Recruit", "Cadet", "Midshipman", "Petty Officer", "Chief Petty Officer",
        "Warrant Officer", "Ensign", "Lieutenant", "Lieutenant Commander", "Post Commander",
        "Post Captain", "Rear Admiral", "Vice Admiral", "Admiral",
    ),
    "Empire": (
        "None", "Outsider", "Serf", "Master", "Squire", "Knight",
        "Lord", "Baron", "Viscount", "Count", "Earl",
        "Marquis", "Duke", "Prince", "King",
    ),
    "CQC": ("Helpless", "Mostly Helpless", "Amateur", "Semi Professional", "Professional", "Champion", "Hero", "Legend", *_ELITE_SUFFIX_RANKS),
}

_RANK_ORDER: Tuple[Tuple[str, str], ...] = (
    ("Combat", "Combat"),
    ("Trade", "Trade"),
    ("Explore", "Explorer"),
    ("Exobiologist", "Exobiologist"),
    ("Soldier", "Mercenary"),
    ("Federation", "Federation Navy"),
    ("Empire", "Empire Navy"),
    ("CQC", "CQC"),
)


def _extract_month_ym(ts: str) -> str:
    raw = str(ts or "").strip()
    if len(raw) >= 7 and raw[4] == "-" and raw[:4].isdigit() and raw[5:7].isdigit():
        return raw[:7]
    return ""


def _resolve_rank_name(key: str, level: int) -> str:
    names = _RANK_NAMES.get(key) or ()
    idx = max(0, int(level))
    if not names:
        return f"Rank {idx}"
    if idx < len(names):
        return names[idx]
    return names[-1]


def _normalize_codex_statistics(ev: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    codex: Dict[str, Dict[str, Any]] = {}
    for section, keys in _STATS_EXTRACTION_SCHEMA.items():
        raw_sec = ev.get(section)
        if not isinstance(raw_sec, dict):
            codex[section] = {k: 0 for k in keys}
            continue
        sec_out: Dict[str, Any] = {}
        for k in keys:
            val = raw_sec.get(k, 0)
            if isinstance(val, bool):
                sec_out[k] = int(val)
            elif isinstance(val, (int, float)):
                sec_out[k] = val
            else:
                try:
                    num = float(val)
                    sec_out[k] = int(num) if num.is_integer() else num
                except (TypeError, ValueError):
                    sec_out[k] = 0
        codex[section] = sec_out
    return codex


def estimate_carto_body_breakdown(
    ev: Dict[str, Any],
    dss_mapped: bool = False,
    efficiency_bonus: bool = False,
    system_populated: bool = False,
) -> Dict[str, int]:
    """
    Deterministic itemized credit estimate for FSS / DSS cartographic body scans.
    Separates Discovery/FSS base, DSS surface mapping delta, efficiency bonus (+25%),
    First Discovered bonus (+1.6x, uninhabited only when WasDiscovered is False),
    and First Mapped bonus (+0.5x DSS, uninhabited only when WasMapped is False).
    """
    zero = {
        "base_fss_cr": 0,
        "dss_cr": 0,
        "efficiency_bonus_cr": 0,
        "first_discovered_bonus_cr": 0,
        "first_mapped_bonus_cr": 0,
        "total_cr": 0,
    }
    if not isinstance(ev, dict):
        return zero
    planet_cls = str(ev.get("PlanetClass") or "").strip().lower()
    star_type = str(ev.get("StarType") or "").strip().lower()
    tf_state = str(ev.get("TerraformState") or "").strip().lower()
    is_tf = "terraform" in tf_state

    if planet_cls:
        if "earthlike" in planet_cls or "earth-like" in planet_cls:
            fss_base, dss_base = 270_000, 1_125_000
        elif "ammonia" in planet_cls:
            fss_base, dss_base = 145_000, 600_000
        elif "water world" in planet_cls or "waterworld" in planet_cls:
            fss_base, dss_base = (270_000, 1_120_000) if is_tf else (100_000, 415_000)
        elif "high metal content" in planet_cls or planet_cls == "hmc":
            fss_base, dss_base = (165_000, 685_000) if is_tf else (14_000, 58_000)
        elif "rocky body" in planet_cls or planet_cls == "rocky":
            fss_base, dss_base = (130_000, 540_000) if is_tf else (2_000, 8_000)
        elif "metal rich" in planet_cls:
            fss_base, dss_base = 22_000, 90_000
        elif "class ii" in planet_cls:
            fss_base, dss_base = 28_000, 115_000
        else:
            fss_base, dss_base = 2_000, 8_000
    elif star_type:
        if star_type in ("n", "h", "supermassiveblackhole") or "neutron" in star_type or "black hole" in star_type:
            fss_base = dss_base = 22_000
        elif star_type.startswith("d") or "white dwarf" in star_type:
            fss_base = dss_base = 14_000
        else:
            fss_base = dss_base = 1_200
    else:
        return zero

    is_mapped_planet = bool(dss_mapped and planet_cls)
    dss_delta = max(0, dss_base - fss_base) if is_mapped_planet else 0
    active_base = dss_base if is_mapped_planet else fss_base
    eff_bonus_cr = int(round(dss_base * 0.25)) if (is_mapped_planet and efficiency_bonus) else 0
    fd_bonus_cr = int(round(active_base * 1.6)) if (not system_populated and ev.get("WasDiscovered") is False) else 0
    fm_bonus_cr = int(round(dss_base * 0.5)) if (is_mapped_planet and not system_populated and ev.get("WasMapped") is False) else 0
    total_cr = fss_base + dss_delta + eff_bonus_cr + fd_bonus_cr + fm_bonus_cr
    return {
        "base_fss_cr": int(fss_base),
        "dss_cr": int(dss_delta),
        "efficiency_bonus_cr": int(eff_bonus_cr),
        "first_discovered_bonus_cr": int(fd_bonus_cr),
        "first_mapped_bonus_cr": int(fm_bonus_cr),
        "total_cr": int(total_cr),
    }


def estimate_carto_body_value(
    ev: Dict[str, Any],
    dss_mapped: bool = False,
    efficiency_bonus: bool = False,
    system_populated: bool = False,
) -> int:
    """
    Deterministic lightweight estimate (in Cr) for FSS / DSS cartographic body scans.
    Applies First Discovery (2.6x) and First Mapped / Efficiency bonuses when eligible.
    """
    return estimate_carto_body_breakdown(
        ev,
        dss_mapped=dss_mapped,
        efficiency_bonus=efficiency_bonus,
        system_populated=system_populated,
    )["total_cr"]


def _estimate_exobio_payout(species: str, genus: str, was_footfalled: Optional[bool]) -> int:
    try:
        from .callouts import estimate_species_value
        base = int(estimate_species_value(species, genus))
    except Exception:
        base = 1_000_000
    if was_footfalled is False:
        return base * 5
    return base

_COMMIT_BATCH_SIZE = 1000

_CARRIER_CALLSIGN_RE = re.compile(r"\b[A-Za-z0-9]{3}-[A-Za-z0-9]{3}\b")
_SETTLEMENT_TYPES = ("settlement", "onfootsettlement", "planetarysettlement", "crateroutpost")
_STATION_SIGNAL_TYPES = (
    "outpost",
    "coriolis",
    "orbis",
    "ocellus",
    "asteroidbase",
    "megaship",
    "fleetcarrier",
    "settlement",
    "station",
)


def classify_ed_entity_type(station_type: str = "", name: str = "", default: str = "station") -> str:
    """
    Classifies an Elite Dangerous entity into `'carrier'`, `'settlement'`, `'station'`,
    or the provided `default`.
    """
    st_low = str(station_type or "").strip().lower()
    nm_str = str(name or "").strip()
    if "carrier" in st_low or "fleetcarrier" in st_low:
        return "carrier"
    if nm_str and _CARRIER_CALLSIGN_RE.search(nm_str) and not any(tok in st_low for tok in ("coriolis", "orbis", "ocellus", "outpost", "settlement")):
        return "carrier"
    if any(tok in st_low for tok in _SETTLEMENT_TYPES):
        return "settlement"
    return default


def default_history_db_path() -> str:
    """Returns the default writable SQLite database path in user data."""
    return user_data_path("data", "game_modules", "elite_dangerous", "history.db")


def _ordinal(n: int) -> str:
    val = int(n)
    if 10 <= (val % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(val % 10, "th")
    return f"{val}{suffix}"


def _parse_iso_ts(ts: str) -> Optional[datetime]:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _relative_age(prev_ts: str, curr_ts: str) -> str:
    prev_dt = _parse_iso_ts(prev_ts)
    if prev_dt is None:
        return "previously"
    curr_dt = _parse_iso_ts(curr_ts) or datetime.now(timezone.utc)
    delta_days = max(0, (curr_dt.date() - prev_dt.date()).days)
    if delta_days == 0:
        return "earlier today"
    if delta_days == 1:
        return "yesterday"
    if delta_days < 30:
        return f"{delta_days} days ago"
    months = delta_days // 30
    if months < 12:
        return "1 month ago" if months == 1 else f"{months} months ago"
    years = delta_days // 365
    return "1 year ago" if years == 1 else f"{years} years ago"


def _is_player_cmdr(pilot_raw: str, pilot_loc: str) -> bool:
    raw_l = str(pilot_raw or "").strip().lower()
    loc_l = str(pilot_loc or "").strip().lower()
    if raw_l.startswith("$cmdr_decorate"):
        return True
    if "cmdr " in raw_l or "cmdr " in loc_l:
        return True
    return False


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _derive_max_pad(landing_pads: Any, station_type: str = "") -> str:
    """Derives max landing pad ('L', 'M', 'S') from LandingPads dict or StationType."""
    if isinstance(landing_pads, dict) and landing_pads:
        if _safe_int(landing_pads.get("Large"), 0) > 0:
            return "L"
        if _safe_int(landing_pads.get("Medium"), 0) > 0:
            return "M"
        if _safe_int(landing_pads.get("Small"), 0) > 0:
            return "S"
    st_low = str(station_type or "").strip().lower()
    if any(
        tok in st_low
        for tok in ("coriolis", "orbis", "ocellus", "asteroid", "planetary port", "planetaryport", "craterport", "megaship", "carrier")
    ):
        return "L"
    if "outpost" in st_low:
        return "M"
    return ""


def _classify_station_underworld(
    gov_raw: Any,
    gov_loc: Any,
    services: Any,
) -> Tuple[int, int, int, int]:
    """
    Returns `(is_criminal_port, has_black_market, has_record_cleaner, has_criminal_market)`
    from journal `StationGovernment*` and `StationServices`.
    """
    gov_blob = f"{str(gov_raw or '').strip()} {str(gov_loc or '').strip()}".lower()
    is_criminal_port = 1 if ("anarchy" in gov_blob or "criminal" in gov_blob) else 0
    svc_list = [str(s or "").strip().lower() for s in (services or []) if str(s or "").strip()]
    has_black_market = 1 if any(s == "blackmarket" or "black market" in s for s in svc_list) else 0
    has_record_cleaner = 1 if any(
        s == "underworldcontact" or "cleaner" in s or "underworld" in s for s in svc_list
    ) else 0
    has_criminal_market = 1 if (is_criminal_port == 1 and "commodities" in svc_list) else 0
    return is_criminal_port, has_black_market, has_record_cleaner, has_criminal_market


def _normalize_security_label(sec_raw: Any, sec_loc: Any) -> str:
    """Normalizes Elite 4.5.0.0 SystemSecurity / SystemSecurity_Localised strings."""
    loc = str(sec_loc or "").strip()
    if loc:
        return loc
    raw = str(sec_raw or "").strip()
    raw_low = raw.lower()
    if not raw_low:
        return ""
    mapping = (
        ("high_criminal", "High Criminal"),
        ("medium_criminal", "Medium Criminal"),
        ("low_criminal", "Low Criminal"),
        ("security_high", "High Security"),
        ("security_medium", "Medium Security"),
        ("security_low", "Low Security"),
        ("anarchy", "Anarchy"),
        ("lawless", "Lawless"),
    )
    for tok, label in mapping:
        if tok in raw_low:
            return label
    return raw


def _serialize_star_pos(star_pos: Any) -> str:
    """Serializes a 3-element StarPos list into compact JSON, or returns ''."""
    if not isinstance(star_pos, (list, tuple)) or len(star_pos) != 3:
        return ""
    try:
        coords = [round(float(star_pos[0]), 5), round(float(star_pos[1]), 5), round(float(star_pos[2]), 5)]
        return json.dumps(coords, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


def _parse_star_pos(raw: Any) -> Optional[List[float]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 3:
        try:
            return [float(raw[0]), float(raw[1]), float(raw[2])]
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and len(parsed) == 3:
                return [float(parsed[0]), float(parsed[1]), float(parsed[2])]
        except Exception:
            return None
    return None


class JournalIndexer:
    """
    Thread-safe, incremental SQLite indexer for Elite Dangerous journal logs.
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        journal_dir: Optional[str] = None,
    ) -> None:
        self.db_path = db_path or default_history_db_path()
        resolved_dir = os.path.expandvars(str(journal_dir)) if journal_dir else DEFAULT_JOURNAL_DIR
        self.journal_dir = resolved_dir

        db_parent = os.path.dirname(os.path.abspath(self.db_path))
        if db_parent:
            os.makedirs(db_parent, exist_ok=True)

        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

        # In-memory operational state
        self._active_ship_id: Optional[int] = None
        self._current_system: str = ""
        self._system_populations: Dict[str, int] = {}
        self._last_targeted_npc: str = ""
        self._last_targeted_faction: str = ""
        self._last_targeted_stage: int = -1
        self._history_context: Dict[str, str] = {}

        self._seen_live_keys: Deque[Tuple[str, str]] = deque(maxlen=512)
        self._seen_live_set: Set[Tuple[str, str]] = set()
        self._catchup_watermark_ts: str = self._get_meta("last_event_ts", "") or ""

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _init_db(self) -> None:
        with self._lock:
            conn = self._require_conn()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS indexed_files (
                    filename TEXT PRIMARY KEY,
                    byte_offset INTEGER,
                    file_size INTEGER,
                    mtime REAL
                );
                CREATE TABLE IF NOT EXISTS systems (
                    name TEXT PRIMARY KEY,
                    visits INTEGER DEFAULT 0,
                    first_visit TEXT,
                    last_visit TEXT,
                    allegiance TEXT,
                    economy TEXT
                );
                CREATE TABLE IF NOT EXISTS stations (
                    station_key TEXT PRIMARY KEY,
                    station_name TEXT,
                    system_name TEXT,
                    station_type TEXT,
                    docks INTEGER DEFAULT 0,
                    first_dock TEXT,
                    last_dock TEXT
                );
                CREATE TABLE IF NOT EXISTS npcs (
                    pilot_name TEXT PRIMARY KEY,
                    encounters INTEGER DEFAULT 0,
                    kills INTEGER DEFAULT 0,
                    last_ship TEXT,
                    last_faction TEXT,
                    last_system TEXT,
                    last_seen TEXT,
                    total_bounty INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS ships (
                    ship_id INTEGER PRIMARY KEY,
                    ship_type TEXT,
                    ship_name TEXT,
                    ship_ident TEXT,
                    jumps INTEGER DEFAULT 0,
                    distance_ly REAL DEFAULT 0.0,
                    bounties_claimed INTEGER DEFAULT 0,
                    bounty_credits INTEGER DEFAULT 0,
                    last_used TEXT
                );
                CREATE TABLE IF NOT EXISTS exobiology (
                    species_key TEXT PRIMARY KEY,
                    genus TEXT,
                    species TEXT,
                    scans INTEGER DEFAULT 0,
                    first_scan TEXT,
                    last_scan TEXT,
                    last_system TEXT
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    system_name TEXT NOT NULL,
                    body_or_station TEXT DEFAULT '',
                    folder TEXT DEFAULT 'General',
                    notes TEXT DEFAULT '',
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS shopping_list (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    engineer_name TEXT DEFAULT '',
                    module_name TEXT NOT NULL,
                    blueprint_name TEXT NOT NULL,
                    grade_from INTEGER DEFAULT 1,
                    grade_to INTEGER DEFAULT 5,
                    experimental_effect TEXT DEFAULT '',
                    category TEXT DEFAULT 'ship',
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS unsold_bodies (
                    body_key TEXT PRIMARY KEY,
                    system_name TEXT DEFAULT '',
                    body_id INTEGER,
                    body_name TEXT DEFAULT '',
                    fss_cr INTEGER DEFAULT 0,
                    dss_added INTEGER DEFAULT 0,
                    was_footfalled INTEGER,
                    planet_class TEXT DEFAULT '',
                    terraform_state TEXT DEFAULT '',
                    was_discovered INTEGER,
                    was_mapped INTEGER,
                    system_populated INTEGER,
                    dss_cr INTEGER DEFAULT 0,
                    first_discovered_bonus_cr INTEGER DEFAULT 0,
                    first_mapped_bonus_cr INTEGER DEFAULT 0,
                    efficiency_bonus_cr INTEGER DEFAULT 0,
                    is_new_system INTEGER DEFAULT 0,
                    star_type TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS monthly_activity (
                    month_ym TEXT PRIMARY KEY,
                    jumps INTEGER DEFAULT 0,
                    distance_ly REAL DEFAULT 0.0,
                    docks INTEGER DEFAULT 0,
                    bounties INTEGER DEFAULT 0,
                    bounty_credits INTEGER DEFAULT 0,
                    exobio_scans INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS monthly_systems (
                    month_ym TEXT NOT NULL,
                    system_name TEXT NOT NULL,
                    visits INTEGER DEFAULT 0,
                    PRIMARY KEY (month_ym, system_name)
                );
                CREATE TABLE IF NOT EXISTS monthly_ships (
                    month_ym TEXT NOT NULL,
                    ship_label TEXT NOT NULL,
                    jumps INTEGER DEFAULT 0,
                    PRIMARY KEY (month_ym, ship_label)
                );
                CREATE TABLE IF NOT EXISTS entity_registry (
                    entity_key TEXT PRIMARY KEY,
                    entity_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    station_type TEXT DEFAULT '',
                    star_system TEXT DEFAULT '',
                    market_id INTEGER,
                    source_event TEXT DEFAULT '',
                    last_seen TEXT DEFAULT ''
                );
                """
            )
            conn.commit()
            self._ensure_table_columns(
                conn,
                "systems",
                (
                    ("security", "TEXT DEFAULT ''"),
                    ("government", "TEXT DEFAULT ''"),
                    ("controlling_faction", "TEXT DEFAULT ''"),
                    ("star_pos_json", "TEXT DEFAULT ''"),
                    ("updated_at", "TEXT DEFAULT ''"),
                ),
            )
            self._ensure_table_columns(
                conn,
                "stations",
                (
                    ("market_id", "INTEGER"),
                    ("government", "TEXT DEFAULT ''"),
                    ("faction", "TEXT DEFAULT ''"),
                    ("economy", "TEXT DEFAULT ''"),
                    ("dist_ls", "REAL"),
                    ("max_pad", "TEXT DEFAULT ''"),
                    ("services_json", "TEXT DEFAULT '[]'"),
                    ("has_black_market", "INTEGER DEFAULT 0"),
                    ("has_record_cleaner", "INTEGER DEFAULT 0"),
                    ("has_criminal_market", "INTEGER DEFAULT 0"),
                    ("is_criminal_port", "INTEGER DEFAULT 0"),
                    ("updated_at", "TEXT DEFAULT ''"),
                ),
            )
            self._ensure_table_columns(
                conn,
                "unsold_bodies",
                (
                    ("was_mapped", "INTEGER"),
                    ("system_populated", "INTEGER"),
                    ("dss_cr", "INTEGER DEFAULT 0"),
                    ("first_discovered_bonus_cr", "INTEGER DEFAULT 0"),
                    ("first_mapped_bonus_cr", "INTEGER DEFAULT 0"),
                    ("efficiency_bonus_cr", "INTEGER DEFAULT 0"),
                    ("is_new_system", "INTEGER DEFAULT 0"),
                ),
            )
            conn.commit()

    @staticmethod
    def _ensure_table_columns(
        conn: sqlite3.Connection,
        table_name: str,
        columns: Tuple[Tuple[str, str], ...],
    ) -> None:
        """Safely runs additive ALTER TABLE ADD COLUMN migrations for missing columns."""
        existing_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1]).strip().lower()
            for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        for col_name, col_ddl in columns:
            if col_name.lower() not in existing_cols:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}")

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("JournalIndexer database connection is closed.")
        return self._conn

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Starts background incremental journal catch-up in a daemon thread."""
        with self._lock:
            if self._conn is None:
                self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
                self._conn.row_factory = sqlite3.Row
                self._init_db()
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_catchup_bg,
                name="EDJournalIndexerCatchUp",
                daemon=True,
            )
            self._thread.start()

    def _run_catchup_bg(self) -> None:
        try:
            self.catch_up()
        except Exception as e:
            logger.debug("[ED_INDEXER] Background catch_up error: %s", e)

    def stop(self) -> None:
        """Signals background catch-up to stop and closes the SQLite connection."""
        self._stop_event.set()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)
        with self._lock:
            self._thread = None
            if self._conn is not None:
                try:
                    self._conn.commit()
                except Exception:
                    pass
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    # ------------------------------------------------------------------
    # Meta helpers (caller holds self._lock)
    # ------------------------------------------------------------------

    def _get_meta(self, key: str, default: str = "") -> str:
        conn = self._require_conn()
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row and row["value"] is not None else default

    def _set_meta(self, key: str, value: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def _incr_meta_int(self, key: str, delta: int = 1) -> int:
        curr = _safe_int(self._get_meta(key, "0"), 0)
        new_val = curr + int(delta)
        self._set_meta(key, str(new_val))
        return new_val

    def _incr_meta_float(self, key: str, delta: float) -> float:
        curr = _safe_float(self._get_meta(key, "0.0"), 0.0)
        new_val = round(curr + float(delta), 4)
        self._set_meta(key, str(new_val))
        return new_val

    def get_meta_value(self, key: str, default: str = "") -> str:
        with self._lock:
            if self._conn is None:
                return default
            return self._get_meta(key, default)

    def _upsert_entity_locked(
        self,
        name: str,
        entity_type: str,
        *,
        star_system: str = "",
        station_type: str = "",
        market_id: Optional[int] = None,
        source_event: str = "",
        timestamp: str = "",
    ) -> bool:
        """
        Upserts an entity in `entity_registry` (caller holds `self._lock`).
        Fixed structures (`station`, `settlement`, `carrier`) cannot be downgraded to `ship`.
        """
        clean_name = str(name or "").strip()
        if not clean_name or self._conn is None:
            return False
        etype = str(entity_type or "").strip().lower()
        if etype not in ("ship", "station", "settlement", "carrier"):
            etype = "station"
        key = clean_name.lower()
        st_type = str(station_type or "").strip()
        sys_name = str(star_system or "").strip()
        mid_val: Optional[int]
        try:
            mid_val = int(market_id) if market_id is not None else None
        except (TypeError, ValueError):
            mid_val = None
        src_ev = str(source_event or "").strip()
        ts_val = str(timestamp or "").strip()

        self._conn.execute(
            """
            INSERT INTO entity_registry (entity_key, entity_name, entity_type, station_type, star_system, market_id, source_event, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_key) DO UPDATE SET
                entity_name = CASE WHEN excluded.entity_name != '' THEN excluded.entity_name ELSE entity_registry.entity_name END,
                entity_type = CASE
                    WHEN entity_registry.entity_type IN ('station', 'settlement', 'carrier') AND excluded.entity_type = 'ship'
                        THEN entity_registry.entity_type
                    ELSE excluded.entity_type
                END,
                station_type = CASE WHEN excluded.station_type != '' THEN excluded.station_type ELSE entity_registry.station_type END,
                star_system = CASE WHEN excluded.star_system != '' THEN excluded.star_system ELSE entity_registry.star_system END,
                market_id = COALESCE(excluded.market_id, entity_registry.market_id),
                source_event = CASE WHEN excluded.source_event != '' THEN excluded.source_event ELSE entity_registry.source_event END,
                last_seen = CASE WHEN excluded.last_seen != '' THEN excluded.last_seen ELSE entity_registry.last_seen END
            """,
            (key, clean_name, etype, st_type, sys_name, mid_val, src_ev, ts_val),
        )
        return True

    def register_entity(
        self,
        name: str,
        entity_type: str,
        *,
        star_system: str = "",
        station_type: str = "",
        market_id: Optional[int] = None,
        source_event: str = "",
        timestamp: str = "",
    ) -> bool:
        """Persists an Elite Dangerous entity (`ship`, `station`, `settlement`, or `carrier`) to `entity_registry`."""
        with self._lock:
            if self._conn is None:
                return False
            changed = self._upsert_entity_locked(
                name,
                entity_type,
                star_system=star_system,
                station_type=station_type,
                market_id=market_id,
                source_event=source_event,
                timestamp=timestamp,
            )
            if changed:
                self._conn.commit()
            return changed

    def lookup_entity(self, name: str) -> Optional[Dict[str, Any]]:
        """
        Looks up an entity by name in `entity_registry`, falling back to historically indexed `stations`.
        Returns a dict with `entity_name`, `entity_type`, `station_type`, `star_system`, `market_id`, or None.
        """
        key = str(name or "").strip().lower()
        if not key:
            return None
        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute(
                "SELECT entity_name, entity_type, station_type, star_system, market_id, source_event, last_seen "
                "FROM entity_registry WHERE entity_key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                return dict(row)
            st_row = self._conn.execute(
                "SELECT station_name, system_name, station_type, last_dock "
                "FROM stations WHERE LOWER(station_name) = ? ORDER BY last_dock DESC LIMIT 1",
                (key,),
            ).fetchone()
            if st_row is not None:
                st_name = str(st_row["station_name"] or "").strip()
                st_type = str(st_row["station_type"] or "").strip()
                return {
                    "entity_name": st_name,
                    "entity_type": classify_ed_entity_type(st_type, st_name, default="station"),
                    "station_type": st_type,
                    "star_system": str(st_row["system_name"] or "").strip(),
                    "market_id": None,
                    "source_event": "stations_backfill",
                    "last_seen": str(st_row["last_dock"] or "").strip(),
                }
            return None

    def _register_entity_from_live_event_locked(self, ev_name: str, ev: Dict[str, Any], ts: str) -> bool:
        """Extracts and persists structure entities from live docking, signal, settlement, and carrier events."""
        sys_name = str(ev.get("StarSystem") or self._current_system or "").strip()
        if ev_name in ("Location", "FSDJump", "CarrierJump") and sys_name:
            self._current_system = sys_name

        if ev_name in ("DockingRequested", "DockingGranted", "Location"):
            st_name = str(ev.get("StationName") or "").strip()
            if st_name:
                st_type = str(ev.get("StationType") or "").strip()
                etype = classify_ed_entity_type(st_type, st_name, default="station")
                return self._upsert_entity_locked(
                    st_name,
                    etype,
                    star_system=sys_name,
                    station_type=st_type,
                    market_id=ev.get("MarketID"),
                    source_event=ev_name,
                    timestamp=ts,
                )
        elif ev_name == "ApproachSettlement":
            st_name = str(ev.get("Name") or ev.get("StationName") or "").strip()
            if st_name:
                return self._upsert_entity_locked(
                    st_name,
                    "settlement",
                    star_system=sys_name,
                    station_type="OnFootSettlement",
                    market_id=ev.get("MarketID"),
                    source_event=ev_name,
                    timestamp=ts,
                )
        elif ev_name == "SupercruiseExit":
            body_type = str(ev.get("BodyType") or "").strip()
            st_name = str(ev.get("StationName") or (ev.get("Body") if body_type.lower() == "station" else "") or "").strip()
            if st_name:
                st_type = str(ev.get("StationType") or body_type or "").strip()
                etype = classify_ed_entity_type(st_type, st_name, default="station")
                return self._upsert_entity_locked(
                    st_name,
                    etype,
                    star_system=sys_name,
                    station_type=st_type,
                    market_id=ev.get("MarketID"),
                    source_event=ev_name,
                    timestamp=ts,
                )
        elif ev_name == "FSSSignalDiscovered":
            sig_name = str(ev.get("SignalName") or ev.get("SignalName_Localised") or "").strip()
            sig_type = str(ev.get("SignalType") or "").strip()
            is_station = bool(ev.get("IsStation"))
            if sig_name and (is_station or any(tok in sig_type.lower() for tok in _STATION_SIGNAL_TYPES)):
                etype = classify_ed_entity_type(sig_type, sig_name, default="station")
                return self._upsert_entity_locked(
                    sig_name,
                    etype,
                    star_system=sys_name,
                    station_type=sig_type,
                    source_event=ev_name,
                    timestamp=ts,
                )
        elif ev_name == "CarrierStats":
            c_callsign = str(ev.get("Callsign") or "").strip()
            c_name = str(ev.get("Name") or "").strip()
            c_mid = ev.get("CarrierID") if ev.get("CarrierID") is not None else ev.get("MarketID")
            changed = False
            for ident in (c_callsign, c_name):
                if ident:
                    changed = self._upsert_entity_locked(
                        ident,
                        "carrier",
                        star_system=sys_name,
                        station_type="FleetCarrier",
                        market_id=c_mid,
                        source_event=ev_name,
                        timestamp=ts,
                    ) or changed
            return changed
        return False

    def set_meta_value(self, key: str, value: str) -> bool:
        with self._lock:
            if self._conn is None:
                return False
            self._set_meta(key, value)
            self._conn.commit()
            return True

    def get_unsold_data(self) -> Dict[str, int]:
        """Returns persisted unsold exploration & exobiology credit estimates with itemized breakdowns."""
        zero = {
            "unsold_exobio_cr": 0,
            "unsold_exobio_count": 0,
            "unsold_exobio_base_cr": 0,
            "unsold_exobio_ff_bonus_cr": 0,
            "unsold_exobio_ff_count": 0,
            "unsold_exobio_regular_count": 0,
            "unsold_carto_cr": 0,
            "unsold_carto_bodies": 0,
            "unsold_carto_fss_cr": 0,
            "unsold_carto_dss_cr": 0,
            "unsold_carto_efficiency_cr": 0,
            "unsold_carto_first_discovered_cr": 0,
            "unsold_carto_first_mapped_cr": 0,
            "unsold_carto_new_bodies": 0,
            "unsold_carto_established_bodies": 0,
            "unsold_total_cr": 0,
        }
        with self._lock:
            if self._conn is None:
                return zero
            exo_cr = max(0, _safe_int(self._get_meta("unsold_exobio_cr", "0"), 0))
            exo_cnt = max(0, _safe_int(self._get_meta("unsold_exobio_count", "0"), 0))
            exo_base = max(0, _safe_int(self._get_meta("unsold_exobio_base_cr", "0"), 0))
            exo_ff = max(0, _safe_int(self._get_meta("unsold_exobio_ff_bonus_cr", "0"), 0))
            exo_ff_cnt = max(0, _safe_int(self._get_meta("unsold_exobio_ff_count", "0"), 0))
            exo_reg_cnt = max(0, _safe_int(self._get_meta("unsold_exobio_regular_count", "0"), 0))
            carto_cr = max(0, _safe_int(self._get_meta("unsold_carto_cr", "0"), 0))
            carto_cnt = max(0, _safe_int(self._get_meta("unsold_carto_bodies", "0"), 0))
            carto_fss = max(0, _safe_int(self._get_meta("unsold_carto_fss_cr", "0"), 0))
            carto_dss = max(0, _safe_int(self._get_meta("unsold_carto_dss_cr", "0"), 0))
            carto_eff = max(0, _safe_int(self._get_meta("unsold_carto_efficiency_cr", "0"), 0))
            carto_fd = max(0, _safe_int(self._get_meta("unsold_carto_first_discovered_cr", "0"), 0))
            carto_fm = max(0, _safe_int(self._get_meta("unsold_carto_first_mapped_cr", "0"), 0))
            carto_new = max(0, _safe_int(self._get_meta("unsold_carto_new_bodies", "0"), 0))
            carto_est = max(0, _safe_int(self._get_meta("unsold_carto_established_bodies", "0"), 0))
            return {
                "unsold_exobio_cr": exo_cr,
                "unsold_exobio_count": exo_cnt,
                "unsold_exobio_base_cr": exo_base,
                "unsold_exobio_ff_bonus_cr": exo_ff,
                "unsold_exobio_ff_count": exo_ff_cnt,
                "unsold_exobio_regular_count": exo_reg_cnt,
                "unsold_carto_cr": carto_cr,
                "unsold_carto_bodies": carto_cnt,
                "unsold_carto_fss_cr": carto_fss,
                "unsold_carto_dss_cr": carto_dss,
                "unsold_carto_efficiency_cr": carto_eff,
                "unsold_carto_first_discovered_cr": carto_fd,
                "unsold_carto_first_mapped_cr": carto_fm,
                "unsold_carto_new_bodies": carto_new,
                "unsold_carto_established_bodies": carto_est,
                "unsold_total_cr": exo_cr + carto_cr,
            }

    # ------------------------------------------------------------------
    # Incremental Catch-Up
    # ------------------------------------------------------------------

    def catch_up(self) -> Dict[str, int]:
        """
        Incrementally parses new bytes from all `Journal.*.log` files in
        chronological order. Safe to call repeatedly.
        """
        if not self.journal_dir or not os.path.isdir(self.journal_dir):
            return {"files_scanned": 0, "events_indexed": 0}

        pattern = os.path.join(self.journal_dir, "Journal.*.log")
        files = sorted(glob.glob(pattern), key=lambda p: os.path.basename(p))
        self._backfill_monthly_rollups_if_needed(files)
        files_scanned = 0
        events_indexed = 0

        for filepath in files:
            if self._stop_event.is_set():
                break
            try:
                st = os.stat(filepath)
            except OSError:
                continue

            file_size = int(st.st_size)
            mtime = float(st.st_mtime)
            filename = os.path.basename(filepath)

            with self._lock:
                if self._conn is None:
                    break
                row = self._conn.execute(
                    "SELECT byte_offset FROM indexed_files WHERE filename = ?",
                    (filename,),
                ).fetchone()
                prev_offset = int(row["byte_offset"]) if row and row["byte_offset"] is not None else 0

            if prev_offset == file_size:
                continue
            if file_size < prev_offset:
                prev_offset = 0

            files_scanned += 1
            new_offset = prev_offset
            pending_in_batch = 0
            max_ts_seen = ""

            try:
                with open(filepath, "rb") as fh:
                    fh.seek(prev_offset)
                    while not self._stop_event.is_set():
                        line_start = fh.tell()
                        raw_line = fh.readline()
                        if not raw_line:
                            break
                        stripped = raw_line.strip()
                        if not stripped:
                            new_offset = fh.tell()
                            continue
                        try:
                            ev = json.loads(stripped.decode("utf-8", errors="replace"))
                        except Exception:
                            # If file is mid-write without newline, pause before partial line
                            if not raw_line.endswith(b"\n"):
                                fh.seek(line_start)
                                break
                            new_offset = fh.tell()
                            continue

                        new_offset = fh.tell()
                        if not isinstance(ev, dict):
                            continue

                        ev_name = str(ev.get("event") or "").strip()
                        ev_ts = str(ev.get("timestamp") or "").strip()
                        if ev_ts and ev_ts > max_ts_seen:
                            max_ts_seen = ev_ts

                        if ev_name == "Location" or ev_name in INDEXED_EVENTS:
                            with self._lock:
                                if self._conn is None:
                                    break
                                if self._apply_event(ev_name, ev, update_context=False):
                                    events_indexed += 1
                                pending_in_batch += 1
                                if pending_in_batch >= _COMMIT_BATCH_SIZE:
                                    self._conn.commit()
                                    pending_in_batch = 0
            except OSError as e:
                logger.debug("[ED_INDEXER] Failed reading %s: %s", filename, e)
                continue

            with self._lock:
                if self._conn is None:
                    break
                self._conn.execute(
                    "INSERT INTO indexed_files (filename, byte_offset, file_size, mtime) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(filename) DO UPDATE SET "
                    "byte_offset = excluded.byte_offset, "
                    "file_size = excluded.file_size, "
                    "mtime = excluded.mtime",
                    (filename, new_offset, file_size, mtime),
                )
                if max_ts_seen:
                    cur_wm = self._get_meta("last_event_ts", "")
                    if not cur_wm or max_ts_seen > cur_wm:
                        self._set_meta("last_event_ts", max_ts_seen)
                        self._catchup_watermark_ts = max_ts_seen
                self._conn.commit()

        self._backfill_frontier_snapshots_if_missing(files)
        return {"files_scanned": files_scanned, "events_indexed": events_indexed}

    def _backfill_monthly_rollups_if_needed(self, files: List[str]) -> None:
        """One-time safe backfill of monthly tables across already-indexed byte ranges."""
        with self._lock:
            if self._conn is None:
                return
            if self._get_meta("monthly_rollups_v1", "") == "1":
                return
            idx_rows = self._conn.execute("SELECT filename, byte_offset FROM indexed_files").fetchall()
            if not idx_rows:
                self._set_meta("monthly_rollups_v1", "1")
                self._conn.commit()
                return
            offset_map = {str(r["filename"]): int(r["byte_offset"] or 0) for r in idx_rows}

        saved_ship_id = self._active_ship_id
        ship_names: Dict[int, str] = {}
        with self._lock:
            if self._conn is not None:
                for sr in self._conn.execute("SELECT ship_id, ship_name, ship_type FROM ships").fetchall():
                    lbl = str(sr["ship_name"] or sr["ship_type"] or "").strip()
                    if lbl:
                        ship_names[int(sr["ship_id"])] = lbl

        temp_ship_id = saved_ship_id
        for filepath in files:
            if self._stop_event.is_set():
                break
            fname = os.path.basename(filepath)
            max_bytes = offset_map.get(fname, 0)
            if max_bytes <= 0:
                continue
            try:
                with open(filepath, "rb") as fh:
                    while not self._stop_event.is_set() and fh.tell() < max_bytes:
                        raw_line = fh.readline()
                        if not raw_line:
                            break
                        if fh.tell() > max_bytes:
                            break
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        try:
                            ev = json.loads(stripped.decode("utf-8", errors="replace"))
                        except Exception:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        ev_name = str(ev.get("event") or "").strip()
                        ts = str(ev.get("timestamp") or "").strip()
                        if ev_name in ("LoadGame", "Loadout"):
                            raw_id = ev.get("ShipID")
                            try:
                                if raw_id is not None:
                                    temp_ship_id = int(raw_id)
                                    lbl = str(ev.get("ShipName") or ev.get("Ship_Localised") or ev.get("Ship") or "").strip()
                                    if lbl:
                                        ship_names[temp_ship_id] = lbl
                            except (TypeError, ValueError):
                                pass
                            continue
                        ym = _extract_month_ym(ts)
                        if not ym:
                            continue
                        with self._lock:
                            if self._conn is None:
                                return
                            if ev_name == "FSDJump" or (ev_name == "CarrierJump" and bool(ev.get("Docked"))):
                                sys_name = str(ev.get("StarSystem") or "").strip()
                                jdist = max(0.0, _safe_float(ev.get("JumpDist"), 0.0))
                                slbl = ship_names.get(temp_ship_id, "") if temp_ship_id is not None else ""
                                if not slbl:
                                    slbl = str(ev.get("Ship_Localised") or ev.get("Ship") or "").strip()
                                self._record_monthly_jump(ym, jdist, sys_name, slbl)
                            elif ev_name == "Docked":
                                if str(ev.get("StationName") or "").strip():
                                    self._record_monthly_activity(ym, docks=1)
                            elif ev_name == "Bounty":
                                rew = self._extract_bounty_reward(ev)
                                self._record_monthly_activity(ym, bounties=1, bounty_credits=rew)
                            elif ev_name == "ScanOrganic" and str(ev.get("ScanType") or "").strip() == "Analyse":
                                self._record_monthly_activity(ym, exobio_scans=1)
            except OSError:
                continue

        with self._lock:
            if self._conn is not None:
                self._set_meta("monthly_rollups_v1", "1")
                self._conn.commit()

    def _backfill_frontier_snapshots_if_missing(self, files: List[str]) -> None:
        """
        If any Frontier Codex / Rank / Progress snapshot is missing from `meta`,
        scans local journals newest-first without touching local cumulative counters.
        """
        with self._lock:
            if self._conn is None:
                return
            need_stats = not bool(self._get_meta("frontier_stats_json", ""))
            need_ranks = not bool(self._get_meta("frontier_ranks_json", ""))
            need_prog = not bool(self._get_meta("frontier_progress_json", ""))
        if not (need_stats or need_ranks or need_prog):
            return

        best_stats: Optional[Tuple[str, Dict[str, Any], int]] = None
        best_ranks: Optional[Tuple[str, Dict[str, Any], int]] = None
        best_prog: Optional[Tuple[str, Dict[str, Any], int]] = None
        seq = 0

        for filepath in reversed(files):
            if self._stop_event.is_set():
                break
            try:
                with open(filepath, "rb") as fh:
                    lines = fh.readlines()
            except OSError:
                continue

            for raw_line in reversed(lines):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    ev = json.loads(stripped.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_name = str(ev.get("event") or "").strip()
                ts = str(ev.get("timestamp") or "").strip()
                seq += 1
                if need_stats and ev_name == "Statistics":
                    if best_stats is None or (ts and (not best_stats[0] or ts > best_stats[0])):
                        best_stats = (ts, ev, seq)
                elif need_ranks and ev_name == "Rank":
                    if best_ranks is None or (ts and (not best_ranks[0] or ts > best_ranks[0])):
                        best_ranks = (ts, ev, seq)
                elif need_prog and ev_name == "Progress":
                    if best_prog is None or (ts and (not best_prog[0] or ts > best_prog[0])):
                        best_prog = (ts, ev, seq)

            if (not need_stats or best_stats is not None) and (not need_ranks or best_ranks is not None) and (not need_prog or best_prog is not None):
                break

        delta_jumps = 0
        delta_dist = 0.0
        delta_bounties = 0
        delta_bounty_cr = 0
        stats_ts = best_stats[0] if best_stats else ""

        if need_stats and best_stats is not None and stats_ts:
            for filepath in files:
                if self._stop_event.is_set():
                    break
                try:
                    with open(filepath, "rb") as fh:
                        for raw_line in fh:
                            stripped = raw_line.strip()
                            if not stripped:
                                continue
                            try:
                                ev = json.loads(stripped.decode("utf-8", errors="replace"))
                            except Exception:
                                continue
                            if not isinstance(ev, dict):
                                continue
                            ev_name = str(ev.get("event") or "").strip()
                            ev_ts = str(ev.get("timestamp") or "").strip()
                            if not ev_ts or ev_ts <= stats_ts:
                                continue
                            if ev_name == "FSDJump" or (ev_name == "CarrierJump" and bool(ev.get("Docked"))):
                                delta_jumps += 1
                                delta_dist += max(0.0, _safe_float(ev.get("JumpDist"), 0.0))
                            elif ev_name == "Bounty":
                                delta_bounties += 1
                                delta_bounty_cr += self._extract_bounty_reward(ev)
                except OSError:
                    continue

        with self._lock:
            if self._conn is None:
                return
            changed = False
            if need_stats and best_stats is not None:
                changed = self._handle_statistics_event(best_stats[1], best_stats[0]) or changed
                if delta_jumps > 0:
                    self._set_meta("stats_delta_jumps", str(delta_jumps))
                if delta_dist > 0.0:
                    self._set_meta("stats_delta_distance_ly", str(round(delta_dist, 4)))
                if delta_bounties > 0:
                    self._set_meta("stats_delta_bounties", str(delta_bounties))
                if delta_bounty_cr > 0:
                    self._set_meta("stats_delta_bounty_credits", str(delta_bounty_cr))
            if need_ranks and best_ranks is not None:
                changed = self._handle_rank_event(best_ranks[1], best_ranks[0]) or changed
            if need_prog and best_prog is not None:
                changed = self._handle_progress_event(best_prog[1], best_prog[0]) or changed
            if changed:
                self._conn.commit()

    # ------------------------------------------------------------------
    # Live Event Processing & Deduplication
    # ------------------------------------------------------------------

    def _record_seen_live(self, key: Tuple[str, str]) -> None:
        if len(self._seen_live_keys) == self._seen_live_keys.maxlen:
            oldest = self._seen_live_keys.popleft()
            self._seen_live_set.discard(oldest)
        self._seen_live_keys.append(key)
        self._seen_live_set.add(key)

    def process_live_event(
        self,
        event_type: str,
        raw_event: Optional[Dict[str, Any]],
    ) -> Dict[str, str]:
        """
        Processes a live telemetry/journal event with deduplication and updates
        only the corresponding transient `history_context` slot.
        """
        if not isinstance(raw_event, dict):
            with self._lock:
                return dict(self._history_context)

        ev_name = str(event_type or raw_event.get("event") or "").strip()
        ts = str(raw_event.get("timestamp") or "").strip()

        with self._lock:
            if self._conn is None:
                return dict(self._history_context)

            entity_changed = self._register_entity_from_live_event_locked(ev_name, raw_event, ts)

            if ev_name != "Location" and ev_name not in INDEXED_EVENTS:
                if entity_changed:
                    self._conn.commit()
                return dict(self._history_context)

            if ts:
                key = (ts, ev_name)
                if key in self._seen_live_set:
                    if entity_changed:
                        self._conn.commit()
                    return dict(self._history_context)
                if self._catchup_watermark_ts and ts <= self._catchup_watermark_ts:
                    # Already indexed during catch-up; refresh transient slot only.
                    self._record_seen_live(key)
                    self._refresh_context_without_write(ev_name, raw_event)
                    if entity_changed:
                        self._conn.commit()
                    return dict(self._history_context)
                self._record_seen_live(key)

            changed = self._apply_event(ev_name, raw_event, update_context=True)
            if ts:
                cur_wm = self._get_meta("last_event_ts", "")
                if not cur_wm or ts > cur_wm:
                    self._set_meta("last_event_ts", ts)
            if changed or entity_changed or ts:
                self._conn.commit()
            return dict(self._history_context)

    def get_history_context(self) -> Dict[str, str]:
        with self._lock:
            return {k: v for k, v in self._history_context.items() if v}

    # ------------------------------------------------------------------
    # Event Application & Transient Context Formatting (caller holds lock)
    # ------------------------------------------------------------------

    def _apply_event(
        self,
        ev_name: str,
        ev: Dict[str, Any],
        update_context: bool = False,
    ) -> bool:
        ts = str(ev.get("timestamp") or "").strip()

        if ev_name == "Location":
            return self._handle_location_event(ev, ts)

        if ev_name in ("LoadGame", "Loadout"):
            sys_name = str(ev.get("StarSystem") or "").strip()
            if sys_name:
                self._current_system = sys_name
            return self._handle_ship_event(ev, ts, update_context=update_context)

        if ev_name == "FSDJump":
            return self._handle_jump_event(ev, ts, update_context=update_context)

        if ev_name == "CarrierJump":
            if not bool(ev.get("Docked")):
                return False
            return self._handle_jump_event(ev, ts, update_context=update_context)

        if ev_name == "Docked":
            return self._handle_docked_event(ev, ts, update_context=update_context)

        if ev_name == "ShipTargetted":
            return self._handle_target_event(ev, ts, update_context=update_context)

        if ev_name == "Bounty":
            return self._handle_bounty_event(ev, ts)

        if ev_name == "Scan":
            return self._handle_carto_scan_event(ev)

        if ev_name == "SAAScanComplete":
            return self._handle_saa_scan_complete_event(ev)

        if ev_name == "ScanOrganic":
            return self._handle_scan_organic(ev, ts)

        if ev_name in ("SellExplorationData", "MultiSellExplorationData"):
            for k in (
                "unsold_carto_cr",
                "unsold_carto_bodies",
                "unsold_carto_fss_cr",
                "unsold_carto_dss_cr",
                "unsold_carto_efficiency_cr",
                "unsold_carto_first_discovered_cr",
                "unsold_carto_first_mapped_cr",
                "unsold_carto_new_bodies",
                "unsold_carto_established_bodies",
            ):
                self._set_meta(k, "0")
            self._require_conn().execute(
                "UPDATE unsold_bodies SET fss_cr = 0, dss_added = 0, dss_cr = 0, "
                "first_discovered_bonus_cr = 0, first_mapped_bonus_cr = 0, "
                "efficiency_bonus_cr = 0, is_new_system = 0"
            )
            return True

        if ev_name == "SellOrganicData":
            for k in (
                "unsold_exobio_cr",
                "unsold_exobio_count",
                "unsold_exobio_base_cr",
                "unsold_exobio_ff_bonus_cr",
                "unsold_exobio_ff_count",
                "unsold_exobio_regular_count",
            ):
                self._set_meta(k, "0")
            return True

        if ev_name == "Died":
            for k in (
                "unsold_carto_cr",
                "unsold_carto_bodies",
                "unsold_carto_fss_cr",
                "unsold_carto_dss_cr",
                "unsold_carto_efficiency_cr",
                "unsold_carto_first_discovered_cr",
                "unsold_carto_first_mapped_cr",
                "unsold_carto_new_bodies",
                "unsold_carto_established_bodies",
                "unsold_exobio_cr",
                "unsold_exobio_count",
                "unsold_exobio_base_cr",
                "unsold_exobio_ff_bonus_cr",
                "unsold_exobio_ff_count",
                "unsold_exobio_regular_count",
            ):
                self._set_meta(k, "0")
            self._require_conn().execute("DELETE FROM unsold_bodies")
            return True

        if ev_name == "MissionCompleted":
            self._incr_meta_int("total_missions", 1)
            return True

        if ev_name == "Statistics":
            return self._handle_statistics_event(ev, ts)

        if ev_name == "Rank":
            return self._handle_rank_event(ev, ts)

        if ev_name == "Progress":
            return self._handle_progress_event(ev, ts)

        return False

    def _is_monotonic_ts(self, prev_ts: str, ev_ts: str) -> bool:
        if not prev_ts:
            return True
        if not ev_ts:
            return False
        return ev_ts >= prev_ts

    def _handle_statistics_event(self, ev: Dict[str, Any], ts: str) -> bool:
        prev_ts = self._get_meta("frontier_stats_ts", "")
        if not self._is_monotonic_ts(prev_ts, ts):
            return False
        codex = _normalize_codex_statistics(ev)
        self._set_meta("frontier_stats_json", json.dumps(codex, separators=(",", ":")))
        self._set_meta("frontier_stats_ts", ts or "")
        self._set_meta("stats_delta_jumps", "0")
        self._set_meta("stats_delta_distance_ly", "0.0")
        self._set_meta("stats_delta_bounties", "0")
        self._set_meta("stats_delta_bounty_credits", "0")
        return True

    def _handle_rank_event(self, ev: Dict[str, Any], ts: str) -> bool:
        prev_ts = self._get_meta("frontier_ranks_ts", "")
        if not self._is_monotonic_ts(prev_ts, ts):
            return False
        ranks = {k: _safe_int(ev.get(k), 0) for k, _lbl in _RANK_ORDER if k in ev}
        if not ranks:
            return False
        self._set_meta("frontier_ranks_json", json.dumps(ranks, separators=(",", ":")))
        self._set_meta("frontier_ranks_ts", ts or "")
        return True

    def _handle_progress_event(self, ev: Dict[str, Any], ts: str) -> bool:
        prev_ts = self._get_meta("frontier_progress_ts", "")
        if not self._is_monotonic_ts(prev_ts, ts):
            return False
        prog = {k: max(0, min(100, _safe_int(ev.get(k), 0))) for k, _lbl in _RANK_ORDER if k in ev}
        if not prog:
            return False
        self._set_meta("frontier_progress_json", json.dumps(prog, separators=(",", ":")))
        self._set_meta("frontier_progress_ts", ts or "")
        return True

    def _record_monthly_activity(
        self,
        ym: str,
        jumps: int = 0,
        distance_ly: float = 0.0,
        docks: int = 0,
        bounties: int = 0,
        bounty_credits: int = 0,
        exobio_scans: int = 0,
    ) -> None:
        if not ym:
            return
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO monthly_activity (month_ym, jumps, distance_ly, docks, bounties, bounty_credits, exobio_scans)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(month_ym) DO UPDATE SET
                jumps = monthly_activity.jumps + excluded.jumps,
                distance_ly = ROUND(monthly_activity.distance_ly + excluded.distance_ly, 4),
                docks = monthly_activity.docks + excluded.docks,
                bounties = monthly_activity.bounties + excluded.bounties,
                bounty_credits = monthly_activity.bounty_credits + excluded.bounty_credits,
                exobio_scans = monthly_activity.exobio_scans + excluded.exobio_scans
            """,
            (ym, int(jumps), round(float(distance_ly), 4), int(docks), int(bounties), int(bounty_credits), int(exobio_scans)),
        )

    def _record_monthly_jump(
        self,
        ym: str,
        distance_ly: float,
        system_name: str,
        ship_label: str,
    ) -> None:
        if not ym:
            return
        self._record_monthly_activity(ym, jumps=1, distance_ly=distance_ly)
        conn = self._require_conn()
        if system_name:
            conn.execute(
                """
                INSERT INTO monthly_systems (month_ym, system_name, visits)
                VALUES (?, ?, 1)
                ON CONFLICT(month_ym, system_name) DO UPDATE SET visits = monthly_systems.visits + 1
                """,
                (ym, system_name),
            )
        if ship_label:
            conn.execute(
                """
                INSERT INTO monthly_ships (month_ym, ship_label, jumps)
                VALUES (?, ?, 1)
                ON CONFLICT(month_ym, ship_label) DO UPDATE SET jumps = monthly_ships.jumps + 1
                """,
                (ym, ship_label),
            )

    def _resolve_active_ship_label(self, ev: Dict[str, Any]) -> str:
        if self._active_ship_id is not None and self._conn is not None:
            row = self._conn.execute(
                "SELECT ship_name, ship_type FROM ships WHERE ship_id = ?",
                (self._active_ship_id,),
            ).fetchone()
            if row is not None:
                lbl = str(row["ship_name"] or row["ship_type"] or "").strip()
                if lbl:
                    return lbl
        return str(ev.get("Ship_Localised") or ev.get("Ship") or "").strip()

    @staticmethod
    def _extract_bounty_reward(ev: Dict[str, Any]) -> int:
        reward = _safe_int(ev.get("TotalReward"), -1)
        if reward < 0:
            reward = _safe_int(ev.get("Reward"), -1)
        if reward < 0:
            rewards_list = ev.get("Rewards")
            if isinstance(rewards_list, list):
                reward = sum(_safe_int(r.get("Reward"), 0) for r in rewards_list if isinstance(r, dict))
            else:
                reward = 0
        return max(0, reward)

    def _handle_ship_event(
        self,
        ev: Dict[str, Any],
        ts: str,
        update_context: bool = False,
    ) -> bool:
        raw_id = ev.get("ShipID")
        if raw_id is None:
            return False
        try:
            ship_id = int(raw_id)
        except (TypeError, ValueError):
            return False

        self._active_ship_id = ship_id
        ship_type = str(ev.get("Ship_Localised") or ev.get("Ship") or "").strip()
        ship_name = str(ev.get("ShipName") or "").strip()
        ship_ident = str(ev.get("ShipIdent") or "").strip()

        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO ships (ship_id, ship_type, ship_name, ship_ident, last_used)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(ship_id) DO UPDATE SET
                ship_type = CASE WHEN excluded.ship_type != '' THEN excluded.ship_type ELSE ships.ship_type END,
                ship_name = CASE WHEN excluded.ship_name != '' THEN excluded.ship_name ELSE ships.ship_name END,
                ship_ident = CASE WHEN excluded.ship_ident != '' THEN excluded.ship_ident ELSE ships.ship_ident END,
                last_used = CASE WHEN excluded.last_used != '' THEN excluded.last_used ELSE ships.last_used END
            """,
            (ship_id, ship_type, ship_name, ship_ident, ts),
        )

        if update_context:
            self._set_ship_context(ship_id)
        return True

    def _upsert_system_metadata_locked(
        self,
        ev: Dict[str, Any],
        ts: str,
        increment_visits: bool,
        update_context: bool = False,
    ) -> Tuple[str, int, str]:
        """Upserts system row with 4.5.0.0 security/government/faction/coords metadata."""
        star_system = str(ev.get("StarSystem") or "").strip()
        if not star_system:
            return "", 0, ""

        self._current_system = star_system
        raw_pop = ev.get("Population")
        if raw_pop is not None:
            try:
                self._system_populations[star_system.lower()] = int(raw_pop)
            except (TypeError, ValueError):
                pass
        allegiance = str(ev.get("SystemAllegiance") or ev.get("Allegiance") or "").strip()
        economy = str(ev.get("SystemEconomy_Localised") or ev.get("SystemEconomy") or "").strip()
        security = _normalize_security_label(ev.get("SystemSecurity"), ev.get("SystemSecurity_Localised"))
        government = str(ev.get("SystemGovernment_Localised") or ev.get("SystemGovernment") or "").strip()
        sys_fac = ev.get("SystemFaction")
        controlling_faction = (
            str(sys_fac.get("Name") or "").strip()
            if isinstance(sys_fac, dict)
            else str(sys_fac or "").strip()
        )
        star_pos_json = _serialize_star_pos(ev.get("StarPos"))

        conn = self._require_conn()
        existing = conn.execute(
            "SELECT visits, first_visit, last_visit FROM systems WHERE name = ?",
            (star_system,),
        ).fetchone()
        prev_last_visit = str(existing["last_visit"] or "") if existing else ""

        if existing:
            cur_visits = int(existing["visits"] or 0)
            new_visits = cur_visits + 1 if increment_visits else cur_visits
            first_visit = str(existing["first_visit"] or "") or ts
            last_visit = ts if (ts and (not prev_last_visit or ts >= prev_last_visit)) else prev_last_visit
            conn.execute(
                """
                UPDATE systems SET
                    visits = ?,
                    first_visit = ?,
                    last_visit = ?,
                    allegiance = CASE WHEN ? != '' THEN ? ELSE allegiance END,
                    economy = CASE WHEN ? != '' THEN ? ELSE economy END,
                    security = CASE WHEN ? != '' THEN ? ELSE security END,
                    government = CASE WHEN ? != '' THEN ? ELSE government END,
                    controlling_faction = CASE WHEN ? != '' THEN ? ELSE controlling_faction END,
                    star_pos_json = CASE WHEN ? != '' THEN ? ELSE star_pos_json END,
                    updated_at = CASE WHEN ? != '' AND (? >= updated_at OR updated_at = '') THEN ? ELSE updated_at END
                WHERE name = ?
                """,
                (
                    new_visits,
                    first_visit,
                    last_visit,
                    allegiance, allegiance,
                    economy, economy,
                    security, security,
                    government, government,
                    controlling_faction, controlling_faction,
                    star_pos_json, star_pos_json,
                    ts, ts, ts,
                    star_system,
                ),
            )
        else:
            new_visits = 1 if increment_visits else 0
            conn.execute(
                """
                INSERT INTO systems (
                    name, visits, first_visit, last_visit, allegiance, economy,
                    security, government, controlling_faction, star_pos_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    star_system,
                    new_visits,
                    ts if increment_visits else "",
                    ts if increment_visits else "",
                    allegiance,
                    economy,
                    security,
                    government,
                    controlling_faction,
                    star_pos_json,
                    ts,
                ),
            )

        if update_context and increment_visits:
            self._set_system_context(star_system, new_visits, prev_last_visit, ts)
        return star_system, new_visits, prev_last_visit

    def _upsert_station_metadata_locked(
        self,
        ev: Dict[str, Any],
        ts: str,
        increment_docks: bool,
        source_event: str = "Docked",
        update_context: bool = False,
    ) -> bool:
        """Upserts station row with 4.5.0.0 criminal port / Black Market / Record Cleaner metadata."""
        station_name = str(ev.get("StationName") or "").strip()
        if not station_name:
            return False
        system_name = str(ev.get("StarSystem") or self._current_system or "Unknown").strip()
        if system_name and system_name != "Unknown":
            self._current_system = system_name
        station_type = str(ev.get("StationType") or "").strip()
        station_key = f"{system_name}::{station_name}"

        raw_mid = ev.get("MarketID")
        try:
            market_id = int(raw_mid) if raw_mid is not None else None
        except (TypeError, ValueError):
            market_id = None

        gov_raw = ev.get("StationGovernment")
        gov_loc = ev.get("StationGovernment_Localised")
        government = str(gov_loc or gov_raw or "").strip()
        st_fac = ev.get("StationFaction")
        faction = (
            str(st_fac.get("Name") or "").strip()
            if isinstance(st_fac, dict)
            else str(st_fac or "").strip()
        )
        economy = str(ev.get("StationEconomy_Localised") or ev.get("StationEconomy") or "").strip()
        raw_dist_ls = ev.get("DistFromStarLS")
        try:
            dist_ls = float(raw_dist_ls) if raw_dist_ls is not None else None
        except (TypeError, ValueError):
            dist_ls = None
        max_pad = _derive_max_pad(ev.get("LandingPads"), station_type=station_type)
        services = ev.get("StationServices") if isinstance(ev.get("StationServices"), list) else []
        clean_svcs = [str(s).strip() for s in services if str(s or "").strip()]
        services_json = json.dumps(clean_svcs, separators=(",", ":")) if clean_svcs else ""
        is_crim, has_bm, has_rc, has_cm = _classify_station_underworld(gov_raw, gov_loc, clean_svcs)

        conn = self._require_conn()
        existing = conn.execute(
            "SELECT docks, first_dock, last_dock FROM stations WHERE station_key = ?",
            (station_key,),
        ).fetchone()
        prev_last_dock = str(existing["last_dock"] or "") if existing else ""

        if existing:
            cur_docks = int(existing["docks"] or 0)
            new_docks = cur_docks + 1 if increment_docks else cur_docks
            first_dock = str(existing["first_dock"] or "") or (ts if increment_docks else "")
            if increment_docks:
                last_dock = ts if (ts and (not prev_last_dock or ts >= prev_last_dock)) else prev_last_dock
            else:
                last_dock = prev_last_dock
            conn.execute(
                """
                UPDATE stations SET
                    docks = ?,
                    first_dock = ?,
                    last_dock = ?,
                    station_type = CASE WHEN ? != '' THEN ? ELSE station_type END,
                    market_id = COALESCE(?, market_id),
                    government = CASE WHEN ? != '' THEN ? ELSE government END,
                    faction = CASE WHEN ? != '' THEN ? ELSE faction END,
                    economy = CASE WHEN ? != '' THEN ? ELSE economy END,
                    dist_ls = COALESCE(?, dist_ls),
                    max_pad = CASE WHEN ? != '' THEN ? ELSE max_pad END,
                    services_json = CASE WHEN ? != '' THEN ? ELSE services_json END,
                    has_black_market = CASE WHEN ? != '' THEN ? ELSE has_black_market END,
                    has_record_cleaner = CASE WHEN ? != '' THEN ? ELSE has_record_cleaner END,
                    has_criminal_market = CASE WHEN ? != '' THEN ? ELSE has_criminal_market END,
                    is_criminal_port = CASE WHEN ? != '' THEN ? ELSE is_criminal_port END,
                    updated_at = CASE WHEN ? != '' AND (? >= updated_at OR updated_at = '') THEN ? ELSE updated_at END
                WHERE station_key = ?
                """,
                (
                    new_docks,
                    first_dock,
                    last_dock,
                    station_type, station_type,
                    market_id,
                    government, government,
                    faction, faction,
                    economy, economy,
                    dist_ls,
                    max_pad, max_pad,
                    services_json, services_json,
                    services_json, has_bm,
                    services_json, has_rc,
                    services_json if services_json else government, has_cm,
                    government, is_crim,
                    ts, ts, ts,
                    station_key,
                ),
            )
        else:
            new_docks = 1 if increment_docks else 0
            conn.execute(
                """
                INSERT INTO stations (
                    station_key, station_name, system_name, station_type, docks, first_dock, last_dock,
                    market_id, government, faction, economy, dist_ls, max_pad, services_json,
                    has_black_market, has_record_cleaner, has_criminal_market, is_criminal_port, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    station_key,
                    station_name,
                    system_name,
                    station_type,
                    new_docks,
                    ts if increment_docks else "",
                    ts if increment_docks else "",
                    market_id,
                    government,
                    faction,
                    economy,
                    dist_ls,
                    max_pad,
                    services_json or "[]",
                    has_bm,
                    has_rc,
                    has_cm,
                    is_crim,
                    ts,
                ),
            )

        if increment_docks:
            ym = _extract_month_ym(ts)
            if ym:
                self._record_monthly_activity(ym, docks=1)

        self._upsert_entity_locked(
            station_name,
            classify_ed_entity_type(station_type, station_name, default="station"),
            star_system=system_name,
            station_type=station_type,
            market_id=market_id,
            source_event=source_event,
            timestamp=ts,
        )

        if update_context and increment_docks:
            self._set_station_context(station_name, new_docks, prev_last_dock, ts)
        return True

    def _handle_location_event(self, ev: Dict[str, Any], ts: str) -> bool:
        """Persists system & docked station metadata on Location without double-counting visits/docks."""
        changed = False
        sys_name, _, _ = self._upsert_system_metadata_locked(ev, ts, increment_visits=False, update_context=False)
        if sys_name:
            changed = True
        if bool(ev.get("Docked")) and ev.get("StationName"):
            if self._upsert_station_metadata_locked(ev, ts, increment_docks=False, source_event="Location", update_context=False):
                changed = True
        return changed

    def _handle_jump_event(
        self,
        ev: Dict[str, Any],
        ts: str,
        update_context: bool = False,
    ) -> bool:
        star_system, _new_visits, _prev_last = self._upsert_system_metadata_locked(
            ev,
            ts,
            increment_visits=True,
            update_context=update_context,
        )
        if not star_system:
            return False

        jump_dist = max(0.0, _safe_float(ev.get("JumpDist"), 0.0))
        conn = self._require_conn()

        if self._active_ship_id is not None:
            conn.execute(
                """
                UPDATE ships SET
                    jumps = jumps + 1,
                    distance_ly = ROUND(distance_ly + ?, 4),
                    last_used = CASE WHEN ? != '' THEN ? ELSE last_used END
                WHERE ship_id = ?
                """,
                (jump_dist, ts, ts, self._active_ship_id),
            )

        self._incr_meta_int("total_jumps", 1)
        if jump_dist > 0:
            self._incr_meta_float("total_distance_ly", jump_dist)

        frontier_ts = self._get_meta("frontier_stats_ts", "")
        if frontier_ts and ts and ts > frontier_ts:
            self._incr_meta_int("stats_delta_jumps", 1)
            if jump_dist > 0:
                self._incr_meta_float("stats_delta_distance_ly", jump_dist)

        ym = _extract_month_ym(ts)
        if ym:
            self._record_monthly_jump(ym, jump_dist, star_system, self._resolve_active_ship_label(ev))
        return True

    def _handle_docked_event(
        self,
        ev: Dict[str, Any],
        ts: str,
        update_context: bool = False,
    ) -> bool:
        return self._upsert_station_metadata_locked(
            ev,
            ts,
            increment_docks=True,
            source_event="Docked",
            update_context=update_context,
        )

    def _handle_target_event(
        self,
        ev: Dict[str, Any],
        ts: str,
        update_context: bool = False,
    ) -> bool:
        if not bool(ev.get("TargetLocked")):
            self._last_targeted_npc = ""
            self._last_targeted_faction = ""
            self._last_targeted_stage = -1
            if update_context:
                self._history_context.pop("target", None)
            return False

        pilot_raw = str(ev.get("PilotName") or "").strip()
        pilot_loc = str(ev.get("PilotName_Localised") or "").strip()
        if not pilot_loc or _is_player_cmdr(pilot_raw, pilot_loc):
            self._last_targeted_npc = ""
            self._last_targeted_faction = ""
            self._last_targeted_stage = -1
            if update_context:
                self._history_context.pop("target", None)
            return False

        ship = str(ev.get("Ship_Localised") or ev.get("Ship") or "").strip()
        faction = str(ev.get("Faction") or "").strip()
        scan_stage = ev.get("ScanStage")
        stage_int = _safe_int(scan_stage, -1) if scan_stage is not None else -1

        conn = self._require_conn()
        # Elite emits incremental ScanStage events (0..3) while scanning the same locked target.
        is_same_scan_progression = (
            stage_int >= 0
            and pilot_loc == self._last_targeted_npc
            and stage_int > self._last_targeted_stage
        )

        if is_same_scan_progression:
            self._last_targeted_stage = stage_int
            if faction:
                self._last_targeted_faction = faction
            conn.execute(
                """
                UPDATE npcs SET
                    last_ship = CASE WHEN ? != '' THEN ? ELSE last_ship END,
                    last_faction = CASE WHEN ? != '' THEN ? ELSE last_faction END,
                    last_system = CASE WHEN ? != '' THEN ? ELSE last_system END,
                    last_seen = CASE WHEN ? != '' THEN ? ELSE last_seen END
                WHERE pilot_name = ?
                """,
                (ship, ship, faction, faction, self._current_system, self._current_system, ts, ts, pilot_loc),
            )
        else:
            self._last_targeted_npc = pilot_loc
            self._last_targeted_faction = faction
            self._last_targeted_stage = stage_int
            conn.execute(
                """
                INSERT INTO npcs (pilot_name, encounters, kills, last_ship, last_faction, last_system, last_seen, total_bounty)
                VALUES (?, 1, 0, ?, ?, ?, ?, 0)
                ON CONFLICT(pilot_name) DO UPDATE SET
                    encounters = npcs.encounters + 1,
                    last_ship = CASE WHEN excluded.last_ship != '' THEN excluded.last_ship ELSE npcs.last_ship END,
                    last_faction = CASE WHEN excluded.last_faction != '' THEN excluded.last_faction ELSE npcs.last_faction END,
                    last_system = CASE WHEN excluded.last_system != '' THEN excluded.last_system ELSE npcs.last_system END,
                    last_seen = CASE WHEN excluded.last_seen != '' THEN excluded.last_seen ELSE npcs.last_seen END
                """,
                (pilot_loc, ship, faction, self._current_system, ts),
            )

        self._upsert_entity_locked(
            pilot_loc,
            "ship",
            star_system=self._current_system,
            station_type=ship,
            source_event="ShipTargetted",
            timestamp=ts,
        )

        if update_context:
            self._set_target_context(pilot_loc)
        return True

    def _handle_bounty_event(self, ev: Dict[str, Any], ts: str) -> bool:
        reward = self._extract_bounty_reward(ev)

        victim_faction = str(ev.get("VictimFaction") or ev.get("VictimFaction_Localised") or "").strip()
        target_loc = str(ev.get("Target_Localised") or ev.get("Target") or "").strip()
        explicit_pilot = str(ev.get("PilotName_Localised") or "").strip()

        conn = self._require_conn()
        pilot_name = explicit_pilot
        if not pilot_name and target_loc:
            row = conn.execute(
                "SELECT pilot_name FROM npcs WHERE LOWER(pilot_name) = LOWER(?)",
                (target_loc,),
            ).fetchone()
            if row:
                pilot_name = str(row["pilot_name"])
        if not pilot_name and self._last_targeted_npc:
            pilot_name = self._last_targeted_npc
        if not pilot_name:
            pilot_name = target_loc or victim_faction

        if pilot_name:
            conn.execute(
                """
                INSERT INTO npcs (pilot_name, encounters, kills, last_ship, last_faction, last_system, last_seen, total_bounty)
                VALUES (?, 1, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(pilot_name) DO UPDATE SET
                    kills = npcs.kills + 1,
                    total_bounty = npcs.total_bounty + excluded.total_bounty,
                    last_ship = CASE WHEN excluded.last_ship != '' THEN excluded.last_ship ELSE npcs.last_ship END,
                    last_faction = CASE WHEN excluded.last_faction != '' THEN excluded.last_faction ELSE npcs.last_faction END,
                    last_system = CASE WHEN excluded.last_system != '' THEN excluded.last_system ELSE npcs.last_system END,
                    last_seen = CASE WHEN excluded.last_seen != '' THEN excluded.last_seen ELSE npcs.last_seen END
                """,
                (pilot_name, target_loc, victim_faction, self._current_system, ts, reward),
            )

        if self._active_ship_id is not None:
            conn.execute(
                """
                UPDATE ships SET
                    bounties_claimed = bounties_claimed + 1,
                    bounty_credits = bounty_credits + ?,
                    last_used = CASE WHEN ? != '' THEN ? ELSE last_used END
                WHERE ship_id = ?
                """,
                (reward, ts, ts, self._active_ship_id),
            )

        self._incr_meta_int("total_bounties", 1)
        if reward > 0:
            self._incr_meta_int("total_bounty_credits", reward)

        frontier_ts = self._get_meta("frontier_stats_ts", "")
        if frontier_ts and ts and ts > frontier_ts:
            self._incr_meta_int("stats_delta_bounties", 1)
            if reward > 0:
                self._incr_meta_int("stats_delta_bounty_credits", reward)

        ym = _extract_month_ym(ts)
        if ym:
            self._record_monthly_activity(ym, bounties=1, bounty_credits=reward)
        return True

    def _find_unsold_body(
        self,
        sys_name: str,
        body_name: str,
        body_id: Optional[int],
    ) -> Optional[sqlite3.Row]:
        conn = self._require_conn()
        sys_low = sys_name.strip().lower()
        if body_name:
            bkey = f"{sys_low}::name:{body_name.strip().lower()}"
            row = conn.execute("SELECT * FROM unsold_bodies WHERE body_key = ?", (bkey,)).fetchone()
            if row is not None:
                return row
        if body_id is not None:
            row = conn.execute(
                "SELECT * FROM unsold_bodies WHERE LOWER(system_name) = ? AND body_id = ? LIMIT 1",
                (sys_low, int(body_id)),
            ).fetchone()
            if row is not None:
                return row
            bkey_id = f"{sys_low}::id:{int(body_id)}"
            row = conn.execute("SELECT * FROM unsold_bodies WHERE body_key = ?", (bkey_id,)).fetchone()
            if row is not None:
                return row
        return None

    def _handle_carto_scan_event(self, ev: Dict[str, Any]) -> bool:
        sys_name = str(ev.get("StarSystem") or self._current_system or "").strip()
        body_name = str(ev.get("BodyName") or "").strip()
        raw_bid = ev.get("BodyID")
        body_id = _safe_int(raw_bid, -1) if raw_bid is not None else None
        if body_id == -1:
            body_id = None
        if not body_name and body_id is None:
            return False

        sys_low = sys_name.lower()
        bkey = (
            f"{sys_low}::name:{body_name.lower()}"
            if body_name
            else f"{sys_low}::id:{body_id}"
        )
        scan_type = str(ev.get("ScanType") or "").strip().lower()
        existing = self._find_unsold_body(sys_name, body_name, body_id)

        raw_wf = ev.get("WasFootfalled")
        wf_int = (1 if raw_wf else 0) if isinstance(raw_wf, bool) else None
        raw_wd = ev.get("WasDiscovered")
        wd_int = (1 if raw_wd else 0) if isinstance(raw_wd, bool) else None
        raw_wm = ev.get("WasMapped")
        wm_int = (1 if raw_wm else 0) if isinstance(raw_wm, bool) else None
        planet_cls = str(ev.get("PlanetClass") or "").strip()
        tf_state = str(ev.get("TerraformState") or "").strip()
        star_type = str(ev.get("StarType") or "").strip()

        raw_pop = ev.get("Population")
        sys_pop: Optional[int] = None
        if raw_pop is not None:
            try:
                sys_pop = int(raw_pop)
                self._system_populations[sys_low] = sys_pop
            except (TypeError, ValueError):
                sys_pop = None
        if sys_pop is None:
            sys_pop = self._system_populations.get(sys_low)
        sys_pop_int: Optional[int] = (1 if sys_pop > 0 else 0) if sys_pop is not None else None
        is_populated = bool(sys_pop is not None and sys_pop > 0)

        # Latch WasDiscovered / WasMapped = True if ANY scan for this body reported it
        if existing is not None:
            ex_wd = existing["was_discovered"]
            ex_wm = existing["was_mapped"] if "was_mapped" in existing.keys() else None
            ex_pop = existing["system_populated"] if "system_populated" in existing.keys() else None
            if ex_wd == 1:
                wd_int = 1
            if ex_wm == 1:
                wm_int = 1
            if sys_pop_int is None and ex_pop is not None:
                sys_pop_int = int(ex_pop)
                is_populated = bool(sys_pop_int == 1)

        eff_scan_ev = dict(ev)
        if wd_int is not None:
            eff_scan_ev["WasDiscovered"] = bool(wd_int)
        if wm_int is not None:
            eff_scan_ev["WasMapped"] = bool(wm_int)

        bd = (
            estimate_carto_body_breakdown(eff_scan_ev, dss_mapped=False, system_populated=is_populated)
            if scan_type != "navbeacondetail"
            else {"base_fss_cr": 0, "dss_cr": 0, "efficiency_bonus_cr": 0, "first_discovered_bonus_cr": 0, "first_mapped_bonus_cr": 0, "total_cr": 0}
        )
        fss_cr = bd["total_cr"]
        is_new_sys = 1 if (not is_populated and wd_int == 0) else 0

        conn = self._require_conn()
        if existing is not None:
            prev_fss = int(existing["fss_cr"] or 0)
            prev_dss = int(existing["dss_added"] or 0)
            prev_fd = int(existing["first_discovered_bonus_cr"] or 0) if "first_discovered_bonus_cr" in existing.keys() else 0
            use_key = str(existing["body_key"])
            if prev_fss == 0 and fss_cr > 0:
                self._incr_meta_int("unsold_carto_cr", fss_cr)
                self._incr_meta_int("unsold_carto_fss_cr", bd["base_fss_cr"])
                if bd["first_discovered_bonus_cr"] > 0:
                    self._incr_meta_int("unsold_carto_first_discovered_cr", bd["first_discovered_bonus_cr"])
                if prev_dss == 0:
                    self._incr_meta_int("unsold_carto_bodies", 1)
                    self._incr_meta_int("unsold_carto_new_bodies" if is_new_sys else "unsold_carto_established_bodies", 1)
                new_fss = fss_cr
                new_fd = bd["first_discovered_bonus_cr"]
                new_is_new = is_new_sys
            else:
                new_fss = prev_fss
                new_fd = prev_fd
                new_is_new = int(existing["is_new_system"] or 0) if "is_new_system" in existing.keys() else is_new_sys
            conn.execute(
                """
                UPDATE unsold_bodies SET
                    body_id = COALESCE(?, body_id),
                    body_name = CASE WHEN ? != '' THEN ? ELSE body_name END,
                    fss_cr = ?,
                    was_footfalled = COALESCE(?, was_footfalled),
                    planet_class = CASE WHEN ? != '' THEN ? ELSE planet_class END,
                    terraform_state = CASE WHEN ? != '' THEN ? ELSE terraform_state END,
                    was_discovered = CASE WHEN was_discovered = 1 THEN 1 ELSE COALESCE(?, was_discovered) END,
                    was_mapped = CASE WHEN was_mapped = 1 THEN 1 ELSE COALESCE(?, was_mapped) END,
                    system_populated = COALESCE(?, system_populated),
                    first_discovered_bonus_cr = ?,
                    is_new_system = ?,
                    star_type = CASE WHEN ? != '' THEN ? ELSE star_type END
                WHERE body_key = ?
                """,
                (
                    body_id,
                    body_name,
                    body_name,
                    new_fss,
                    wf_int,
                    planet_cls,
                    planet_cls,
                    tf_state,
                    tf_state,
                    wd_int,
                    wm_int,
                    sys_pop_int,
                    new_fd,
                    new_is_new,
                    star_type,
                    star_type,
                    use_key,
                ),
            )
            return True

        if fss_cr > 0:
            self._incr_meta_int("unsold_carto_cr", fss_cr)
            self._incr_meta_int("unsold_carto_bodies", 1)
            self._incr_meta_int("unsold_carto_fss_cr", bd["base_fss_cr"])
            if bd["first_discovered_bonus_cr"] > 0:
                self._incr_meta_int("unsold_carto_first_discovered_cr", bd["first_discovered_bonus_cr"])
            self._incr_meta_int("unsold_carto_new_bodies" if is_new_sys else "unsold_carto_established_bodies", 1)
        conn.execute(
            """
            INSERT INTO unsold_bodies (
                body_key, system_name, body_id, body_name, fss_cr, dss_added,
                was_footfalled, planet_class, terraform_state, was_discovered,
                was_mapped, system_populated, dss_cr, first_discovered_bonus_cr,
                first_mapped_bonus_cr, efficiency_bonus_cr, is_new_system, star_type
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?)
            """,
            (
                bkey,
                sys_name,
                body_id,
                body_name,
                fss_cr,
                wf_int,
                planet_cls,
                tf_state,
                wd_int,
                wm_int,
                sys_pop_int,
                bd["first_discovered_bonus_cr"],
                is_new_sys,
                star_type,
            ),
        )
        return True

    def _handle_saa_scan_complete_event(self, ev: Dict[str, Any]) -> bool:
        sys_name = str(ev.get("StarSystem") or self._current_system or "").strip()
        sys_low = sys_name.lower()
        body_name = str(ev.get("BodyName") or "").strip()
        raw_bid = ev.get("BodyID")
        body_id = _safe_int(raw_bid, -1) if raw_bid is not None else None
        if body_id == -1:
            body_id = None
        if not body_name and body_id is None:
            return False

        probes = _safe_int(ev.get("ProbesUsed"), 0)
        eff_target = _safe_int(ev.get("EfficiencyTarget"), 0)
        has_efficiency = bool(probes > 0 and eff_target > 0 and probes <= eff_target)

        conn = self._require_conn()
        existing = self._find_unsold_body(sys_name, body_name, body_id)
        if existing is not None:
            if int(existing["dss_added"] or 0) != 0:
                return False
            prev_fss = int(existing["fss_cr"] or 0)
            prev_fd = int(existing["first_discovered_bonus_cr"] or 0) if "first_discovered_bonus_cr" in existing.keys() else 0
            wd_val = existing["was_discovered"]
            wm_val = existing["was_mapped"] if "was_mapped" in existing.keys() else None
            ex_pop = existing["system_populated"] if "system_populated" in existing.keys() else None
            if ex_pop is not None:
                is_populated = bool(int(ex_pop) == 1)
            else:
                mem_pop = self._system_populations.get(sys_low)
                is_populated = bool(mem_pop is not None and mem_pop > 0)
            synth_ev = {
                "PlanetClass": existing["planet_class"] or "",
                "TerraformState": existing["terraform_state"] or "",
                "StarType": existing["star_type"] or "",
                "WasDiscovered": (bool(wd_val) if wd_val is not None else None),
                "WasMapped": (bool(wm_val) if wm_val is not None else None),
            }
            bd = estimate_carto_body_breakdown(
                synth_ev,
                dss_mapped=True,
                efficiency_bonus=has_efficiency,
                system_populated=is_populated,
            )
            dss_full = bd["total_cr"]
            if dss_full <= 0:
                dss_full = 50_000
                bd["dss_cr"] = 50_000
            delta = max(0, dss_full - prev_fss)
            fd_delta = max(0, bd["first_discovered_bonus_cr"] - prev_fd)
            if delta > 0:
                self._incr_meta_int("unsold_carto_cr", delta)
            if bd["dss_cr"] > 0:
                self._incr_meta_int("unsold_carto_dss_cr", bd["dss_cr"])
            if bd["efficiency_bonus_cr"] > 0:
                self._incr_meta_int("unsold_carto_efficiency_cr", bd["efficiency_bonus_cr"])
            if fd_delta > 0:
                self._incr_meta_int("unsold_carto_first_discovered_cr", fd_delta)
            if bd["first_mapped_bonus_cr"] > 0:
                self._incr_meta_int("unsold_carto_first_mapped_cr", bd["first_mapped_bonus_cr"])
            if prev_fss == 0:
                is_new_sys = 1 if (not is_populated and wd_val == 0) else 0
                self._incr_meta_int("unsold_carto_bodies", 1)
                self._incr_meta_int("unsold_carto_new_bodies" if is_new_sys else "unsold_carto_established_bodies", 1)
                if bd["base_fss_cr"] > 0:
                    self._incr_meta_int("unsold_carto_fss_cr", bd["base_fss_cr"])
            conn.execute(
                """
                UPDATE unsold_bodies SET
                    dss_added = 1,
                    dss_cr = ?,
                    first_discovered_bonus_cr = ?,
                    first_mapped_bonus_cr = ?,
                    efficiency_bonus_cr = ?
                WHERE body_key = ?
                """,
                (
                    bd["dss_cr"],
                    bd["first_discovered_bonus_cr"],
                    bd["first_mapped_bonus_cr"],
                    bd["efficiency_bonus_cr"],
                    str(existing["body_key"]),
                ),
            )
            return True

        bkey = (
            f"{sys_low}::name:{body_name.lower()}"
            if body_name
            else f"{sys_low}::id:{body_id}"
        )
        dss_fallback = 50_000
        self._incr_meta_int("unsold_carto_cr", dss_fallback)
        self._incr_meta_int("unsold_carto_dss_cr", dss_fallback)
        self._incr_meta_int("unsold_carto_bodies", 1)
        self._incr_meta_int("unsold_carto_established_bodies", 1)
        conn.execute(
            """
            INSERT INTO unsold_bodies (
                body_key, system_name, body_id, body_name, fss_cr, dss_added, dss_cr
            ) VALUES (?, ?, ?, ?, 0, 1, ?)
            """,
            (bkey, sys_name, body_id, body_name, dss_fallback),
        )
        return True

    def _handle_scan_organic(self, ev: Dict[str, Any], ts: str) -> bool:
        if str(ev.get("ScanType") or "").strip() != "Analyse":
            return False
        genus = str(ev.get("Genus_Localised") or ev.get("Genus") or "").strip()
        species = str(ev.get("Species_Localised") or ev.get("Species") or "").strip()
        if not species and not genus:
            return False
        species_key = f"{genus}::{species}" if genus and species else (species or genus)

        conn = self._require_conn()
        existing = conn.execute(
            "SELECT scans, first_scan, last_scan FROM exobiology WHERE species_key = ?",
            (species_key,),
        ).fetchone()
        if existing:
            prev_last = str(existing["last_scan"] or "")
            last_scan = ts if (ts and (not prev_last or ts >= prev_last)) else prev_last
            conn.execute(
                """
                UPDATE exobiology SET
                    scans = scans + 1,
                    last_scan = ?,
                    last_system = CASE WHEN ? != '' THEN ? ELSE last_system END
                WHERE species_key = ?
                """,
                (last_scan, self._current_system, self._current_system, species_key),
            )
        else:
            conn.execute(
                "INSERT INTO exobiology (species_key, genus, species, scans, first_scan, last_scan, last_system) "
                "VALUES (?, ?, ?, 1, ?, ?, ?)",
                (species_key, genus, species, ts, ts, self._current_system),
            )

        was_ff: Optional[bool] = ev.get("WasFootfalled") if isinstance(ev.get("WasFootfalled"), bool) else None
        sys_name = str(ev.get("StarSystem") or self._current_system or "").strip()
        sys_low = sys_name.lower()
        body_name = str(ev.get("BodyName") or "").strip()
        raw_bid = ev.get("Body") if ev.get("Body") is not None else ev.get("BodyID")
        body_id = _safe_int(raw_bid, -1) if raw_bid is not None else None
        if body_id == -1:
            body_id = None
        body_row = self._find_unsold_body(sys_name, body_name, body_id)
        if was_ff is None and body_row is not None and body_row["was_footfalled"] is not None:
            was_ff = bool(int(body_row["was_footfalled"]))
        sys_populated = False
        if body_row is not None and "system_populated" in body_row.keys() and body_row["system_populated"] is not None:
            sys_populated = bool(int(body_row["system_populated"]) == 1)
        else:
            mem_pop = self._system_populations.get(sys_low)
            sys_populated = bool(mem_pop is not None and mem_pop > 0)
        is_ff = (was_ff is False) and (not sys_populated)
        base_val = _estimate_exobio_payout(species, genus, True)
        ff_bonus = base_val * 4 if is_ff else 0
        exo_val = base_val + ff_bonus
        self._incr_meta_int("unsold_exobio_cr", exo_val)
        self._incr_meta_int("unsold_exobio_count", 1)
        self._incr_meta_int("unsold_exobio_base_cr", base_val)
        if ff_bonus > 0:
            self._incr_meta_int("unsold_exobio_ff_bonus_cr", ff_bonus)
            self._incr_meta_int("unsold_exobio_ff_count", 1)
        else:
            self._incr_meta_int("unsold_exobio_regular_count", 1)

        ym = _extract_month_ym(ts)
        if ym:
            self._record_monthly_activity(ym, exobio_scans=1)
        return True

    # ------------------------------------------------------------------
    # Transient Context Burst Formatting (caller holds self._lock)
    # ------------------------------------------------------------------

    def _refresh_context_without_write(self, ev_name: str, ev: Dict[str, Any]) -> None:
        ts = str(ev.get("timestamp") or "").strip()
        conn = self._require_conn()

        if ev_name in ("FSDJump", "CarrierJump"):
            if ev_name == "CarrierJump" and not bool(ev.get("Docked")):
                return
            sys_name = str(ev.get("StarSystem") or "").strip()
            if not sys_name:
                return
            self._current_system = sys_name
            row = conn.execute(
                "SELECT visits, last_visit FROM systems WHERE name = ?",
                (sys_name,),
            ).fetchone()
            if row:
                self._set_system_context(
                    sys_name,
                    int(row["visits"] or 1),
                    str(row["last_visit"] or ""),
                    ts,
                )
        elif ev_name == "Docked":
            stn = str(ev.get("StationName") or "").strip()
            sys_name = str(ev.get("StarSystem") or self._current_system or "Unknown").strip()
            if not stn:
                return
            row = conn.execute(
                "SELECT docks, last_dock FROM stations WHERE station_key = ?",
                (f"{sys_name}::{stn}",),
            ).fetchone()
            if row:
                self._set_station_context(
                    stn,
                    int(row["docks"] or 1),
                    str(row["last_dock"] or ""),
                    ts,
                )
        elif ev_name == "ShipTargetted":
            if not bool(ev.get("TargetLocked")):
                self._history_context.pop("target", None)
                return
            pilot_raw = str(ev.get("PilotName") or "").strip()
            pilot_loc = str(ev.get("PilotName_Localised") or "").strip()
            if not pilot_loc or _is_player_cmdr(pilot_raw, pilot_loc):
                self._history_context.pop("target", None)
                return
            self._set_target_context(pilot_loc)
        elif ev_name in ("Loadout", "LoadGame"):
            raw_id = ev.get("ShipID")
            if raw_id is not None:
                try:
                    self._set_ship_context(int(raw_id))
                except (TypeError, ValueError):
                    pass

    def _set_system_context(
        self,
        star_system: str,
        visits: int,
        prev_last_visit: str,
        curr_ts: str,
    ) -> None:
        if visits <= 1:
            self._history_context["system"] = f"First recorded visit to {star_system}."
        else:
            age = _relative_age(prev_last_visit, curr_ts)
            self._history_context["system"] = (
                f"{_ordinal(visits)} visit to {star_system} (last visited {age})."
            )

    def _set_station_context(
        self,
        station_name: str,
        docks: int,
        prev_last_dock: str,
        curr_ts: str,
    ) -> None:
        if docks <= 1:
            self._history_context["station"] = f"First recorded dock at {station_name}."
        else:
            age = _relative_age(prev_last_dock, curr_ts)
            self._history_context["station"] = (
                f"{_ordinal(docks)} dock at {station_name} (last docked {age})."
            )

    def _set_target_context(self, pilot_name: str) -> None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT encounters, kills, last_system FROM npcs WHERE pilot_name = ?",
            (pilot_name,),
        ).fetchone()
        if not row:
            self._history_context.pop("target", None)
            return
        encounters = int(row["encounters"] or 0)
        kills = int(row["kills"] or 0)
        if encounters > 1 or kills > 0:
            last_sys = str(row["last_system"] or "").strip()
            sys_part = f" (last seen in {last_sys})" if last_sys else ""
            self._history_context["target"] = (
                f"Known NPC '{pilot_name}': encountered {encounters} times, "
                f"destroyed {kills} times{sys_part}."
            )
        else:
            self._history_context.pop("target", None)

    def _set_ship_context(self, ship_id: int) -> None:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT jumps, bounties_claimed FROM ships WHERE ship_id = ?",
            (ship_id,),
        ).fetchone()
        if not row:
            return
        jumps = int(row["jumps"] or 0)
        bounties = int(row["bounties_claimed"] or 0)
        self._history_context["ship"] = (
            f"Active hull record: {jumps} jumps, {bounties} bounties claimed."
        )

    # ------------------------------------------------------------------
    # Read-Only LLM & Bridge Queries
    # ------------------------------------------------------------------

    def get_monthly_summaries(self, limit: int = 6) -> List[Dict[str, Any]]:
        """Returns recent monthly session rollups ordered newest month first."""
        lim = max(1, min(36, _safe_int(limit, 6)))
        with self._lock:
            if self._conn is None:
                return []
            conn = self._conn
            m_rows = conn.execute(
                """
                SELECT month_ym, jumps, distance_ly, docks, bounties, bounty_credits, exobio_scans
                FROM monthly_activity
                ORDER BY month_ym DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for mr in m_rows:
                ym = str(mr["month_ym"])
                u_sys = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM monthly_systems WHERE month_ym = ?",
                        (ym,),
                    ).fetchone()[0]
                )
                sys_rows = conn.execute(
                    "SELECT system_name, visits FROM monthly_systems WHERE month_ym = ? "
                    "ORDER BY visits DESC, system_name ASC LIMIT 5",
                    (ym,),
                ).fetchall()
                ship_rows = conn.execute(
                    "SELECT ship_label, jumps FROM monthly_ships WHERE month_ym = ? "
                    "ORDER BY jumps DESC, ship_label ASC LIMIT 4",
                    (ym,),
                ).fetchall()
                out.append({
                    "month_ym": ym,
                    "jumps": int(mr["jumps"] or 0),
                    "distance_ly": round(float(mr["distance_ly"] or 0.0), 2),
                    "docks": int(mr["docks"] or 0),
                    "bounties": int(mr["bounties"] or 0),
                    "bounty_credits": int(mr["bounty_credits"] or 0),
                    "exobio_scans": int(mr["exobio_scans"] or 0),
                    "unique_systems": u_sys,
                    "top_systems": [{"name": r["system_name"], "visits": int(r["visits"] or 0)} for r in sys_rows],
                    "favorite_ships": [{"name": r["ship_label"], "jumps": int(r["jumps"] or 0)} for r in ship_rows],
                })
            return out

    def _build_commander_ranks(self) -> List[Dict[str, Any]]:
        ranks_raw = self._get_meta("frontier_ranks_json", "")
        prog_raw = self._get_meta("frontier_progress_json", "")
        ranks_map: Dict[str, int] = {}
        prog_map: Dict[str, int] = {}
        if ranks_raw:
            try:
                loaded = json.loads(ranks_raw)
                if isinstance(loaded, dict):
                    ranks_map = {str(k): int(v) for k, v in loaded.items()}
            except Exception:
                pass
        if prog_raw:
            try:
                loaded_p = json.loads(prog_raw)
                if isinstance(loaded_p, dict):
                    prog_map = {str(k): int(v) for k, v in loaded_p.items()}
            except Exception:
                pass
        if not ranks_map and not prog_map:
            return []
        ranks_out: List[Dict[str, Any]] = []
        for rkey, rlabel in _RANK_ORDER:
            if rkey not in ranks_map and rkey not in prog_map:
                continue
            lvl = max(0, _safe_int(ranks_map.get(rkey, 0), 0))
            pct = max(0, min(100, _safe_int(prog_map.get(rkey, 0), 0)))
            ranks_out.append({
                "key": rkey,
                "label": rlabel,
                "level": lvl,
                "rank_name": _resolve_rank_name(rkey, lvl),
                "progress_pct": pct,
            })
        return ranks_out

    def get_stats(self) -> Dict[str, Any]:
        """Returns lifetime Commander history summary metrics for UI cards."""
        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn
            local_unique_systems = int(conn.execute("SELECT COUNT(*) FROM systems WHERE visits > 0").fetchone()[0])
            total_docks = int(conn.execute("SELECT COALESCE(SUM(docks), 0) FROM stations").fetchone()[0])
            local_jumps = _safe_int(self._get_meta("total_jumps", "0"), 0)
            local_distance_ly = round(_safe_float(self._get_meta("total_distance_ly", "0.0"), 0.0), 2)
            local_bounties = _safe_int(self._get_meta("total_bounties", "0"), 0)
            local_bounty_credits = _safe_int(self._get_meta("total_bounty_credits", "0"), 0)
            total_missions = _safe_int(self._get_meta("total_missions", "0"), 0)
            local_exobiology_species = int(conn.execute("SELECT COUNT(*) FROM exobiology").fetchone()[0])
            ships_tracked = int(conn.execute("SELECT COUNT(*) FROM ships").fetchone()[0])

            stats_raw = self._get_meta("frontier_stats_json", "")
            frontier_stats_ts = self._get_meta("frontier_stats_ts", "")
            frontier_codex: Dict[str, Dict[str, Any]] = {}
            has_frontier_stats = False
            if stats_raw:
                try:
                    loaded_codex = json.loads(stats_raw)
                    if isinstance(loaded_codex, dict) and loaded_codex:
                        frontier_codex = loaded_codex
                        has_frontier_stats = True
                except Exception:
                    pass

            if has_frontier_stats:
                delta_jumps = max(0, _safe_int(self._get_meta("stats_delta_jumps", "0"), 0))
                delta_dist = max(0.0, _safe_float(self._get_meta("stats_delta_distance_ly", "0.0"), 0.0))
                delta_bounties = max(0, _safe_int(self._get_meta("stats_delta_bounties", "0"), 0))
                delta_bounty_cr = max(0, _safe_int(self._get_meta("stats_delta_bounty_credits", "0"), 0))

                exp_sec = frontier_codex.get("Exploration") or {}
                exo_sec = frontier_codex.get("Exobiology") or {}
                cmb_sec = frontier_codex.get("Combat") or {}

                total_jumps = max(_safe_int(exp_sec.get("Total_Hyperspace_Jumps"), 0) + delta_jumps, local_jumps)
                total_distance_ly = round(max(_safe_float(exp_sec.get("Total_Hyperspace_Distance"), 0.0) + delta_dist, local_distance_ly), 2)
                unique_systems = max(_safe_int(exp_sec.get("Systems_Visited"), 0), local_unique_systems)
                total_bounties = max(_safe_int(cmb_sec.get("Bounties_Claimed"), 0) + delta_bounties, local_bounties)
                total_bounty_credits = max(_safe_int(cmb_sec.get("Bounty_Hunting_Profit"), 0) + delta_bounty_cr, local_bounty_credits)
                exobiology_species = max(_safe_int(exo_sec.get("Organic_Species_Encountered"), 0), local_exobiology_species)
            else:
                total_jumps = local_jumps
                total_distance_ly = local_distance_ly
                unique_systems = local_unique_systems
                total_bounties = local_bounties
                total_bounty_credits = local_bounty_credits
                exobiology_species = local_exobiology_species

            top_station_rows = conn.execute(
                "SELECT station_name, system_name, station_type, docks, last_dock "
                "FROM stations ORDER BY docks DESC, last_dock DESC LIMIT 5"
            ).fetchall()
            top_stations = [
                {
                    "station_name": r["station_name"],
                    "system_name": r["system_name"],
                    "station_type": r["station_type"] or "",
                    "docks": int(r["docks"] or 0),
                    "last_dock": r["last_dock"] or "",
                }
                for r in top_station_rows
            ]

            top_sys_rows = conn.execute(
                "SELECT name, visits, first_visit, last_visit, allegiance, economy "
                "FROM systems ORDER BY visits DESC, last_visit DESC LIMIT 8"
            ).fetchall()
            top_systems = [
                {
                    "name": r["name"],
                    "visits": int(r["visits"] or 0),
                    "first_visit": r["first_visit"] or "",
                    "last_visit": r["last_visit"] or "",
                    "allegiance": r["allegiance"] or "",
                    "economy": r["economy"] or "",
                }
                for r in top_sys_rows
            ]

            top_ship_rows = conn.execute(
                "SELECT ship_id, ship_type, ship_name, ship_ident, jumps, distance_ly, bounties_claimed, bounty_credits, last_used "
                "FROM ships ORDER BY jumps DESC, distance_ly DESC LIMIT 6"
            ).fetchall()
            top_ships = [
                {
                    "ship_id": int(r["ship_id"]),
                    "ship_type": r["ship_type"] or "",
                    "ship_name": r["ship_name"] or "",
                    "ship_ident": r["ship_ident"] or "",
                    "jumps": int(r["jumps"] or 0),
                    "distance_ly": round(float(r["distance_ly"] or 0.0), 2),
                    "bounties_claimed": int(r["bounties_claimed"] or 0),
                    "bounty_credits": int(r["bounty_credits"] or 0),
                    "last_used": r["last_used"] or "",
                }
                for r in top_ship_rows
            ]

            unsold = self.get_unsold_data()
            return {
                "success": True,
                "unique_systems": unique_systems,
                "total_jumps": total_jumps,
                "total_distance_ly": total_distance_ly,
                "total_docks": total_docks,
                "total_bounties": total_bounties,
                "total_bounty_credits": total_bounty_credits,
                "total_missions": total_missions,
                "exobiology_species": exobiology_species,
                "ships_tracked": ships_tracked,
                "local_jumps": local_jumps,
                "local_distance_ly": local_distance_ly,
                "local_unique_systems": local_unique_systems,
                "local_bounties": local_bounties,
                "local_bounty_credits": local_bounty_credits,
                "local_exobiology_species": local_exobiology_species,
                "has_frontier_stats": has_frontier_stats,
                "frontier_stats_ts": frontier_stats_ts,
                "frontier_codex": frontier_codex,
                "commander_ranks": self._build_commander_ranks(),
                "monthly_summaries": self.get_monthly_summaries(limit=6),
                "top_stations": top_stations,
                "top_systems": top_systems,
                "top_ships": top_ships,
                **unsold,
            }

    def query_history(
        self,
        query_type: str,
        target: Optional[str] = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        """
        Read-only query interface exposed via the `query_commander_history` LLM tool.
        Returns compact JSON without raw log lines.
        """
        qtype = str(query_type or "summary").strip().lower()
        tgt = str(target or "").strip()
        lim = max(1, min(10, _safe_int(limit, 5)))

        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn

            if qtype == "summary":
                stats = self.get_stats()
                stats["query_type"] = "summary"
                return stats

            if qtype in ("codex", "lifetime", "ranks"):
                stats = self.get_stats()
                return {
                    "success": True,
                    "query_type": qtype,
                    "has_frontier_stats": stats.get("has_frontier_stats", False),
                    "frontier_stats_ts": stats.get("frontier_stats_ts", ""),
                    "frontier_codex": stats.get("frontier_codex", {}),
                    "commander_ranks": stats.get("commander_ranks", []),
                    "total_jumps": stats.get("total_jumps", 0),
                    "total_distance_ly": stats.get("total_distance_ly", 0.0),
                    "unique_systems": stats.get("unique_systems", 0),
                    "total_bounties": stats.get("total_bounties", 0),
                    "total_bounty_credits": stats.get("total_bounty_credits", 0),
                    "exobiology_species": stats.get("exobiology_species", 0),
                }

            if qtype == "monthly":
                summaries = self.get_monthly_summaries(limit=36 if tgt else lim)
                if tgt:
                    summaries = [m for m in summaries if m.get("month_ym") == tgt]
                return {
                    "success": True,
                    "query_type": "monthly",
                    "target": tgt or None,
                    "items": summaries[:lim],
                }

            if qtype == "unsold":
                unsold = self.get_unsold_data()
                return {
                    "success": True,
                    "query_type": "unsold",
                    **unsold,
                }

            if qtype == "system":
                if not tgt:
                    return {"success": False, "query_type": "system", "error": "target system name is required."}
                row = conn.execute(
                    "SELECT name, visits, first_visit, last_visit, allegiance, economy "
                    "FROM systems WHERE LOWER(name) = LOWER(?)",
                    (tgt,),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT name, visits, first_visit, last_visit, allegiance, economy "
                        "FROM systems WHERE LOWER(name) LIKE LOWER(?) ORDER BY visits DESC LIMIT 1",
                        (f"%{tgt}%",),
                    ).fetchone()
                if row is None:
                    return {"success": True, "query_type": "system", "found": False, "target": tgt}
                return {
                    "success": True,
                    "query_type": "system",
                    "found": True,
                    "system": dict(row),
                }

            if qtype == "station":
                if not tgt:
                    return {"success": False, "query_type": "station", "error": "target station name is required."}
                rows = conn.execute(
                    "SELECT station_name, system_name, station_type, docks, first_dock, last_dock "
                    "FROM stations WHERE LOWER(station_name) = LOWER(?) ORDER BY docks DESC LIMIT ?",
                    (tgt, lim),
                ).fetchall()
                if not rows:
                    rows = conn.execute(
                        "SELECT station_name, system_name, station_type, docks, first_dock, last_dock "
                        "FROM stations WHERE LOWER(station_name) LIKE LOWER(?) OR LOWER(system_name) LIKE LOWER(?) "
                        "ORDER BY docks DESC LIMIT ?",
                        (f"%{tgt}%", f"%{tgt}%", lim),
                    ).fetchall()
                if not rows:
                    return {"success": True, "query_type": "station", "found": False, "target": tgt}
                return {
                    "success": True,
                    "query_type": "station",
                    "found": True,
                    "station": dict(rows[0]),
                    "matches": [dict(r) for r in rows],
                }

            if qtype == "npc":
                if not tgt:
                    return {"success": False, "query_type": "npc", "error": "target NPC pilot name is required."}
                row = conn.execute(
                    "SELECT pilot_name, encounters, kills, last_ship, last_faction, last_system, last_seen, total_bounty "
                    "FROM npcs WHERE LOWER(pilot_name) = LOWER(?)",
                    (tgt,),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT pilot_name, encounters, kills, last_ship, last_faction, last_system, last_seen, total_bounty "
                        "FROM npcs WHERE LOWER(pilot_name) LIKE LOWER(?) ORDER BY encounters DESC, kills DESC LIMIT 1",
                        (f"%{tgt}%",),
                    ).fetchone()
                if row is None:
                    return {"success": True, "query_type": "npc", "found": False, "target": tgt}
                return {
                    "success": True,
                    "query_type": "npc",
                    "found": True,
                    "npc": dict(row),
                }

            if qtype == "ship":
                if tgt:
                    rows = conn.execute(
                        "SELECT ship_id, ship_type, ship_name, ship_ident, jumps, distance_ly, bounties_claimed, bounty_credits, last_used "
                        "FROM ships WHERE LOWER(ship_name) = LOWER(?) OR LOWER(ship_type) = LOWER(?) OR LOWER(ship_ident) = LOWER(?) "
                        "ORDER BY jumps DESC LIMIT ?",
                        (tgt, tgt, tgt, lim),
                    ).fetchall()
                    if not rows:
                        rows = conn.execute(
                            "SELECT ship_id, ship_type, ship_name, ship_ident, jumps, distance_ly, bounties_claimed, bounty_credits, last_used "
                            "FROM ships WHERE LOWER(ship_name) LIKE LOWER(?) OR LOWER(ship_type) LIKE LOWER(?) "
                            "ORDER BY jumps DESC LIMIT ?",
                            (f"%{tgt}%", f"%{tgt}%", lim),
                        ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT ship_id, ship_type, ship_name, ship_ident, jumps, distance_ly, bounties_claimed, bounty_credits, last_used "
                        "FROM ships ORDER BY last_used DESC, jumps DESC LIMIT ?",
                        (lim,),
                    ).fetchall()
                return {
                    "success": True,
                    "query_type": "ship",
                    "found": bool(rows),
                    "ships": [dict(r) for r in rows],
                }

            if qtype == "top_systems":
                rows = conn.execute(
                    "SELECT name, visits, first_visit, last_visit, allegiance, economy "
                    "FROM systems ORDER BY visits DESC, last_visit DESC LIMIT ?",
                    (lim,),
                ).fetchall()
                return {
                    "success": True,
                    "query_type": "top_systems",
                    "items": [dict(r) for r in rows],
                }

            if qtype == "top_stations":
                rows = conn.execute(
                    "SELECT station_name, system_name, station_type, docks, first_dock, last_dock "
                    "FROM stations ORDER BY docks DESC, last_dock DESC LIMIT ?",
                    (lim,),
                ).fetchall()
                return {
                    "success": True,
                    "query_type": "top_stations",
                    "items": [dict(r) for r in rows],
                }

            if qtype == "top_npcs":
                rows = conn.execute(
                    "SELECT pilot_name, encounters, kills, last_ship, last_faction, last_system, last_seen, total_bounty "
                    "FROM npcs ORDER BY kills DESC, encounters DESC, total_bounty DESC LIMIT ?",
                    (lim,),
                ).fetchall()
                return {
                    "success": True,
                    "query_type": "top_npcs",
                    "items": [dict(r) for r in rows],
                }

            if qtype == "exobiology":
                if tgt:
                    rows = conn.execute(
                        "SELECT genus, species, scans, first_scan, last_scan, last_system "
                        "FROM exobiology WHERE LOWER(species) LIKE LOWER(?) OR LOWER(genus) LIKE LOWER(?) "
                        "ORDER BY scans DESC, last_scan DESC LIMIT ?",
                        (f"%{tgt}%", f"%{tgt}%", lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT genus, species, scans, first_scan, last_scan, last_system "
                        "FROM exobiology ORDER BY scans DESC, last_scan DESC LIMIT ?",
                        (lim,),
                    ).fetchall()
                return {
                    "success": True,
                    "query_type": "exobiology",
                    "found": bool(rows),
                    "items": [dict(r) for r in rows],
                }

            return {
                "success": False,
                "error": f"Unsupported query_type '{query_type}'.",
            }

    # ------------------------------------------------------------------
    # Custom Bookmarks CRUD (backed by history.db)
    # ------------------------------------------------------------------

    def list_bookmarks(
        self,
        folder: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Lists Custom Bookmarks filtered optionally by folder and/or search query."""
        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed.", "bookmarks": [], "folders": []}
            conn = self._conn

            clauses: List[str] = []
            params: List[Any] = []

            fld = str(folder or "").strip()
            if fld and fld.lower() != "all":
                clauses.append("LOWER(folder) = LOWER(?)")
                params.append(fld)

            q = str(search or "").strip()
            if q:
                clauses.append(
                    "(LOWER(name) LIKE LOWER(?) OR LOWER(system_name) LIKE LOWER(?) "
                    "OR LOWER(body_or_station) LIKE LOWER(?) OR LOWER(notes) LIKE LOWER(?) OR LOWER(folder) LIKE LOWER(?))"
                )
                like_q = f"%{q}%"
                params.extend([like_q, like_q, like_q, like_q, like_q])

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT id, name, system_name, body_or_station, folder, notes, created_at, updated_at "
                f"FROM bookmarks {where_sql} ORDER BY updated_at DESC, id DESC",
                tuple(params),
            ).fetchall()

            folder_rows = conn.execute(
                "SELECT DISTINCT folder FROM bookmarks WHERE folder IS NOT NULL AND TRIM(folder) != '' ORDER BY folder ASC"
            ).fetchall()
            folders = [str(r["folder"]).strip() for r in folder_rows if str(r["folder"] or "").strip()]

            return {
                "success": True,
                "bookmarks": [dict(r) for r in rows],
                "folders": folders,
            }

    def save_bookmark(
        self,
        name: str,
        system_name: str,
        body_or_station: str = "",
        folder: str = "General",
        notes: str = "",
        bookmark_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Creates or updates a Custom Bookmark in history.db."""
        clean_name = str(name or "").strip()
        clean_sys = str(system_name or "").strip()
        if not clean_name:
            return {"success": False, "error": "Bookmark name is required."}
        if not clean_sys:
            return {"success": False, "error": "System name is required."}

        clean_body = str(body_or_station or "").strip()
        clean_folder = str(folder or "").strip() or "General"
        clean_notes = str(notes or "").strip()
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn

            bid: Optional[int] = None
            if bookmark_id is not None and str(bookmark_id).strip() != "":
                try:
                    bid = int(bookmark_id)
                except (TypeError, ValueError):
                    return {"success": False, "error": "Invalid bookmark ID."}

            if bid is not None and bid > 0:
                existing = conn.execute("SELECT id FROM bookmarks WHERE id = ?", (bid,)).fetchone()
                if not existing:
                    return {"success": False, "error": f"Bookmark #{bid} not found."}
                conn.execute(
                    """
                    UPDATE bookmarks
                    SET name = ?, system_name = ?, body_or_station = ?, folder = ?, notes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_name, clean_sys, clean_body, clean_folder, clean_notes, now_iso, bid),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT id, name, system_name, body_or_station, folder, notes, created_at, updated_at "
                    "FROM bookmarks WHERE id = ?",
                    (bid,),
                ).fetchone()
                return {"success": True, "bookmark": dict(row), "updated": True}

            cur = conn.execute(
                """
                INSERT INTO bookmarks (name, system_name, body_or_station, folder, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_name, clean_sys, clean_body, clean_folder, clean_notes, now_iso, now_iso),
            )
            conn.commit()
            new_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT id, name, system_name, body_or_station, folder, notes, created_at, updated_at "
                "FROM bookmarks WHERE id = ?",
                (new_id,),
            ).fetchone()
            return {"success": True, "bookmark": dict(row), "updated": False}

    def delete_bookmark(self, bookmark_id: int) -> Dict[str, Any]:
        """Deletes a Custom Bookmark by ID."""
        try:
            bid = int(bookmark_id)
        except (TypeError, ValueError):
            return {"success": False, "error": "Invalid bookmark ID."}

        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn
            cur = conn.execute("DELETE FROM bookmarks WHERE id = ?", (bid,))
            conn.commit()
            if cur.rowcount <= 0:
                return {"success": False, "error": f"Bookmark #{bid} not found."}
            return {"success": True, "deleted_id": bid}

    def find_bookmark(self, query: str) -> Optional[Dict[str, Any]]:
        """Finds the closest matching Custom Bookmark by exact/partial name or system."""
        q = str(query or "").strip()
        if not q:
            return None
        with self._lock:
            if self._conn is None:
                return None
            conn = self._conn
            row = conn.execute(
                "SELECT id, name, system_name, body_or_station, folder, notes, created_at, updated_at "
                "FROM bookmarks WHERE LOWER(name) = LOWER(?) LIMIT 1",
                (q,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, name, system_name, body_or_station, folder, notes, created_at, updated_at "
                    "FROM bookmarks WHERE LOWER(name) LIKE LOWER(?) OR LOWER(system_name) LIKE LOWER(?) "
                    "ORDER BY updated_at DESC, id DESC LIMIT 1",
                    (f"%{q}%", f"%{q}%"),
                ).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------
    # Engineering Shopping List CRUD (backed by history.db)
    # ------------------------------------------------------------------

    def list_shopping_list_items(self) -> List[Dict[str, Any]]:
        """Lists all pinned blueprints in the Commander's Engineering Shopping List."""
        with self._lock:
            if self._conn is None:
                return []
            conn = self._conn
            rows = conn.execute(
                "SELECT id, engineer_name, module_name, blueprint_name, grade_from, grade_to, "
                "experimental_effect, category, created_at "
                "FROM shopping_list ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_shopping_list_item(
        self,
        module_name: str,
        blueprint_name: str,
        grade_from: int = 1,
        grade_to: int = 5,
        experimental_effect: str = "",
        engineer_name: str = "",
        category: str = "ship",
    ) -> Dict[str, Any]:
        """Pins a blueprint + grade range + optional experimental effect to shopping_list."""
        mod_clean = str(module_name or "").strip()
        bp_clean = str(blueprint_name or "").strip()
        if not mod_clean:
            return {"success": False, "error": "module_name is required."}
        if not bp_clean:
            return {"success": False, "error": "blueprint_name is required."}

        try:
            g_from = max(1, min(5, int(grade_from)))
        except (TypeError, ValueError):
            g_from = 1
        try:
            g_to = max(g_from, min(5, int(grade_to)))
        except (TypeError, ValueError):
            g_to = 5

        exp_clean = str(experimental_effect or "").strip()
        eng_clean = str(engineer_name or "").strip()
        cat_clean = str(category or "ship").strip().lower()
        if cat_clean not in ("ship", "suit", "weapon"):
            cat_clean = "ship"
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn
            cur = conn.execute(
                """
                INSERT INTO shopping_list (
                    engineer_name, module_name, blueprint_name, grade_from, grade_to,
                    experimental_effect, category, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (eng_clean, mod_clean, bp_clean, g_from, g_to, exp_clean, cat_clean, now_iso),
            )
            conn.commit()
            new_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT id, engineer_name, module_name, blueprint_name, grade_from, grade_to, "
                "experimental_effect, category, created_at FROM shopping_list WHERE id = ?",
                (new_id,),
            ).fetchone()
            return {"success": True, "item": dict(row)}

    def remove_shopping_list_item(self, item_id: int) -> Dict[str, Any]:
        """Removes a pinned blueprint from shopping_list by ID."""
        try:
            iid = int(item_id)
        except (TypeError, ValueError):
            return {"success": False, "error": "Invalid shopping list item ID."}

        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn
            cur = conn.execute("DELETE FROM shopping_list WHERE id = ?", (iid,))
            conn.commit()
            if cur.rowcount <= 0:
                return {"success": False, "error": f"Shopping list item #{iid} not found."}
            return {"success": True, "removed_id": iid}

    def clear_shopping_list(self) -> Dict[str, Any]:
        """Clears all pinned items from shopping_list."""
        with self._lock:
            if self._conn is None:
                return {"success": False, "error": "Journal indexer database is closed."}
            conn = self._conn
            cur = conn.execute("DELETE FROM shopping_list")
            conn.commit()
            return {"success": True, "cleared_count": int(cur.rowcount or 0)}

    # ------------------------------------------------------------------
    # Local Underworld / Criminal Port / Record Cleaner Cache Queries
    # ------------------------------------------------------------------

    def get_last_visited_system(self) -> Optional[Dict[str, Any]]:
        """Returns the most recently visited system from `systems` (excluding empty names)."""
        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute(
                """
                SELECT name, star_pos_json, security, government, last_visit, updated_at
                FROM systems
                WHERE COALESCE(name, '') != ''
                ORDER BY COALESCE(NULLIF(last_visit, ''), updated_at, '') DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            return {
                "name": str(row["name"] or "").strip(),
                "star_pos": _parse_star_pos(row["star_pos_json"] or ""),
                "security": str(row["security"] or "").strip(),
                "government": str(row["government"] or "").strip(),
                "last_visit": str(row["last_visit"] or row["updated_at"] or "").strip(),
            }

    def get_systems_security_map(self, system_names: List[str]) -> Dict[str, Dict[str, str]]:
        """Returns cached `{sys_lower: {'security': ..., 'government': ...}}` for requested names."""
        cleaned = [str(n or "").strip() for n in (system_names or []) if str(n or "").strip()]
        if not cleaned:
            return {}
        out: Dict[str, Dict[str, str]] = {}
        with self._lock:
            if self._conn is None:
                return out
            placeholders = ",".join("?" for _ in cleaned)
            rows = self._conn.execute(
                f"""
                SELECT name, security, government
                FROM systems
                WHERE LOWER(name) IN ({placeholders})
                """,
                [c.lower() for c in cleaned],
            ).fetchall()
            for r in rows:
                sname = str(r["name"] or "").strip().lower()
                if sname:
                    out[sname] = {
                        "security": str(r["security"] or "").strip(),
                        "government": str(r["government"] or "").strip(),
                    }
        return out

    def get_local_underworld_places(
        self,
        reference_pos: Optional[Any] = None,
        limit: int = 30,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Returns locally cached Criminal systems, Criminal ports, Black Markets,
        and Record Cleaners from `history.db` (read-only), computing Euclidean LY
        distances when `reference_pos` and `star_pos_json` are available.
        """
        empty = {
            "criminal_systems": [],
            "criminal_ports": [],
            "black_markets": [],
            "record_cleaners": [],
        }
        ref_coords = _parse_star_pos(reference_pos)
        cap = max(1, min(200, int(limit or 30)))
        cutoff = "2026-12-09T00:00:00Z"

        def _dist_ly(star_pos_json: str) -> Optional[float]:
            if ref_coords is None:
                return None
            coords = _parse_star_pos(star_pos_json)
            if coords is None:
                return None
            dx = coords[0] - ref_coords[0]
            dy = coords[1] - ref_coords[1]
            dz = coords[2] - ref_coords[2]
            return round(math.sqrt(dx * dx + dy * dy + dz * dz), 2)

        def _sort_key(item: Dict[str, Any]) -> Tuple[int, float, str]:
            d = item.get("distance_ly")
            has_d = 0 if isinstance(d, (int, float)) else 1
            d_val = float(d) if isinstance(d, (int, float)) else 9e9
            return (has_d, d_val, str(item.get("name") or item.get("station_name") or "").lower())

        with self._lock:
            if self._conn is None:
                return empty
            conn = self._conn

            sys_rows = conn.execute(
                """
                SELECT name, allegiance, economy, security, government, controlling_faction,
                       star_pos_json, updated_at, last_visit
                FROM systems
                WHERE LOWER(COALESCE(security, '')) LIKE '%criminal%'
                   OR LOWER(COALESCE(government, '')) LIKE '%criminal%'
                   OR LOWER(COALESCE(government, '')) LIKE '%anarchy%'
                """
            ).fetchall()

            criminal_systems: List[Dict[str, Any]] = []
            for r in sys_rows:
                sec = str(r["security"] or "").strip()
                gov = str(r["government"] or "").strip()
                upd = str(r["updated_at"] or r["last_visit"] or "").strip()
                coords = _parse_star_pos(r["star_pos_json"] or "")
                criminal_systems.append({
                    "name": str(r["name"] or "").strip(),
                    "allegiance": str(r["allegiance"] or "").strip(),
                    "economy": str(r["economy"] or "").strip(),
                    "security": sec or "Criminal",
                    "government": gov,
                    "controlling_faction": str(r["controlling_faction"] or "").strip(),
                    "star_pos": coords,
                    "distance_ly": _dist_ly(r["star_pos_json"] or ""),
                    "updated_at": upd,
                    "verified_45": bool(upd and upd >= cutoff),
                    "source": "local_history",
                })
            criminal_systems.sort(key=_sort_key)

            stn_rows = conn.execute(
                """
                SELECT st.station_key, st.station_name, st.system_name, st.station_type,
                       st.market_id, st.government, st.faction, st.economy, st.dist_ls,
                       st.max_pad, st.services_json, st.has_black_market,
                       st.has_record_cleaner, st.has_criminal_market, st.is_criminal_port,
                       st.updated_at, st.last_dock,
                       sy.security AS system_security, sy.government AS system_government,
                       sy.star_pos_json AS system_star_pos_json
                FROM stations st
                LEFT JOIN systems sy ON st.system_name = sy.name
                WHERE st.is_criminal_port = 1
                   OR st.has_black_market = 1
                   OR st.has_record_cleaner = 1
                   OR st.has_criminal_market = 1
                """
            ).fetchall()

            criminal_ports: List[Dict[str, Any]] = []
            black_markets: List[Dict[str, Any]] = []
            record_cleaners: List[Dict[str, Any]] = []

            for r in stn_rows:
                st_name = str(r["station_name"] or "").strip()
                st_type = str(r["station_type"] or "Station").strip()
                st_type_low = st_type.lower()
                if (
                    any(tok in st_type_low for tok in ("fleet carrier", "fleetcarrier", "drake-class carrier", "squadron carrier", "squadroncarrier", "mega ship", "megaship", "rescue ship", "rescueship"))
                    or _CARRIER_CALLSIGN_RE.search(st_name)
                    or st_name.lower().startswith("rescue ship")
                ):
                    continue
                upd = str(r["updated_at"] or r["last_dock"] or "").strip()
                sys_sec = str(r["system_security"] or "").strip()
                sec_low = sys_sec.lower()
                clears_pfb = ("high criminal" in sec_low) or ("high_criminal" in sec_low)
                if clears_pfb:
                    sec_badge = "High Criminal — Clears Pilots' Fed Bounties (PFBs)"
                elif "medium criminal" in sec_low or "medium_criminal" in sec_low:
                    sec_badge = "Medium Criminal"
                elif "low criminal" in sec_low or "low_criminal" in sec_low:
                    sec_badge = "Low Criminal"
                elif "criminal" in sec_low:
                    sec_badge = sys_sec
                elif "$system_security_high" in sec_low or sec_low in ("high", "high security"):
                    sec_badge = "High Security"
                elif "$system_security_medium" in sec_low or sec_low in ("medium", "medium security"):
                    sec_badge = "Medium Security"
                elif "$system_security_low" in sec_low or sec_low in ("low", "low security"):
                    sec_badge = "Low Security"
                elif "anarchy" in sec_low or "lawless" in sec_low:
                    sec_badge = "Anarchy (Pre-4.5)"
                else:
                    sec_badge = sys_sec or ""
                try:
                    svcs = json.loads(r["services_json"] or "[]")
                    if not isinstance(svcs, list):
                        svcs = []
                except Exception:
                    svcs = []

                rec = {
                    "name": str(r["station_name"] or "").strip(),
                    "station_name": str(r["station_name"] or "").strip(),
                    "system": str(r["system_name"] or "").strip(),
                    "system_name": str(r["system_name"] or "").strip(),
                    "type": str(r["station_type"] or "Station").strip(),
                    "market_id": r["market_id"],
                    "government": str(r["government"] or "").strip(),
                    "faction": str(r["faction"] or "").strip(),
                    "economy": str(r["economy"] or "").strip(),
                    "distance_ls": int(round(float(r["dist_ls"]))) if isinstance(r["dist_ls"], (int, float)) else None,
                    "max_pad": str(r["max_pad"] or "M").strip() or "M",
                    "services": svcs,
                    "has_black_market": bool(r["has_black_market"]),
                    "has_record_cleaner": bool(r["has_record_cleaner"]),
                    "has_criminal_market": bool(r["has_criminal_market"]),
                    "is_criminal_port": bool(r["is_criminal_port"]),
                    "system_security": sys_sec,
                    "system_government": str(r["system_government"] or "").strip(),
                    "clears_pfb": clears_pfb,
                    "security_badge": sec_badge,
                    "distance_ly": _dist_ly(r["system_star_pos_json"] or ""),
                    "updated_at": upd,
                    "verified_45": bool(upd and upd >= cutoff),
                    "source": "local_history",
                }
                if rec["is_criminal_port"] or rec["has_criminal_market"]:
                    criminal_ports.append(dict(rec))
                if rec["has_black_market"]:
                    black_markets.append(dict(rec))
                if rec["has_record_cleaner"]:
                    record_cleaners.append(dict(rec))

            criminal_ports.sort(key=_sort_key)
            black_markets.sort(key=_sort_key)
            record_cleaners.sort(key=_sort_key)

            return {
                "criminal_systems": criminal_systems[:cap],
                "criminal_ports": criminal_ports[:cap],
                "black_markets": black_markets[:cap],
                "record_cleaners": record_cleaners[:cap],
            }
