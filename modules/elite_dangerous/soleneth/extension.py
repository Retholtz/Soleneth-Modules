"""
Bundled First-Party GameExtension for Elite Dangerous.
Houses all Elite-specific runtime subsystems (Spansh Plotter, EDDN Sync, System Intel,
Ambient Radio Chatter, and SQLite Journal Indexer) outside of `core/`.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from core.game_extensions import GameExtension
from core.logger import get_logger

from .ambient_radio import (
    AmbientRadioEngine,
    sanitize_anarchy_terms,
    sanitize_mail_slot_references,
    sanitize_npc_meta_terms,
    station_has_mail_slot,
)
from .bgs_powerplay import BgsPowerplayTracker
from .callouts import CALLOUT_TOGGLES, EliteCalloutsEngine
from .cargo_classifier import analyze_cargo_manifest
from .eddn_sync import EddnUploaderWorker
from .engineering_shopping import EngineeringShoppingManager, normalize_shopping_item_input
from .journal_indexer import JournalIndexer
from .massacre_tracker import MassacreStackTracker, coerce_valid_db_path
from .mission_tracker import MissionTracker
from .material_optimizer import (
    optimize_material_trades,
    parse_ship_build_json,
    resolve_horizons_material,
)
from .plotter import (
    ElitePlotterManager,
    compute_ship_jump_ranges,
    extract_fsd_loadout_specs,
    is_elite_dangerous_game,
)
from .surface_nav import SurfaceNavManager
from .underworld import (
    CONTRABAND_CATALOG,
    UnderworldManager,
    build_live_contraband_snapshot,
    get_ed_underworld_manager,
    read_live_cargo_and_market,
)

logger = get_logger("EliteDangerousExtension")

_SCAN_IGNORE_PREFIXES = ("$commuter_",)
_SCAN_IGNORE_TOKENS = (
    "thankyoupassedstopandsearch",
    "nofirezone",
    "dockingchatter",
    "comms_entered",
)
_SCAN_EXACT_TOKENS = (
    "$enforcer_onstartscancargo",
    "$police_startscan",
    "$police_onstartscan",
    "$pirate_onstartscancargo",
    "$bountyhunter_startscan",
    "$bountyhunter_onstartscan",
)
_SCAN_SENDER_TOKENS = (
    "enforcer",
    "police",
    "authority",
    "pirate",
    "bountyhunter",
    "bounty hunter",
)


def is_manifest_scan_hail(raw_event: Any) -> bool:
    """
    Returns True only when a `ReceiveText` NPC comms event represents an active
    cargo/manifest scan initiation by Enforcers, Authority, Pirates, or Bounty Hunters.
    Rejects commuter chatter and scan-completion/docking messages.
    """
    if not isinstance(raw_event, dict):
        return False
    if str(raw_event.get("Channel") or "").strip().lower() != "npc":
        return False
    msg_raw = str(raw_event.get("Message") or "").strip()
    msg_low = msg_raw.lower()
    if not msg_low:
        return False
    if any(msg_low.startswith(pref) for pref in _SCAN_IGNORE_PREFIXES):
        return False
    if any(tok in msg_low for tok in _SCAN_IGNORE_TOKENS):
        return False
    if any(tok in msg_low for tok in _SCAN_EXACT_TOKENS):
        return True
    sender_blob = f"{str(raw_event.get('From') or '')} {str(raw_event.get('From_Localised') or '')}".lower()
    if any(s in sender_blob for s in _SCAN_SENDER_TOKENS) and ("onstartscan" in msg_low or "startscan" in msg_low):
        return True
    return False


def is_undiscovered_primary_star_scan(
    raw_event: Any,
    arrival_body: str = "",
    arrival_body_id: Optional[int] = None,
) -> bool:
    """
    Returns True when an Elite Dangerous `Scan` event confirms the system's arrival/primary star
    has never been discovered by another Commander (`WasDiscovered` is explicitly False).
    Ignores planets, moons, belt clusters, NavBeaconDetail scans, and distant secondary stars.
    """
    if not isinstance(raw_event, dict):
        return False
    if raw_event.get("WasDiscovered") is not False:
        return False
    scan_type = str(raw_event.get("ScanType") or "").strip().lower()
    if scan_type == "navbeacondetail":
        return False
    if not str(raw_event.get("StarType") or "").strip():
        return False

    body_name = str(raw_event.get("BodyName") or "").strip()
    if "belt cluster" in body_name.lower():
        return False

    body_id = raw_event.get("BodyID")
    dist_ls = raw_event.get("DistanceFromArrivalLS")

    if arrival_body and body_name and body_name.lower() == arrival_body.strip().lower():
        return True
    if arrival_body_id is not None and isinstance(body_id, int) and body_id == arrival_body_id:
        return True

    try:
        if dist_ls is not None and float(dist_ls) <= 0.05:
            return True
    except (TypeError, ValueError):
        pass

    if isinstance(body_id, int) and body_id == 0 and dist_ls is None:
        return True

    return False

DEFAULT_BOOKMARK_FOLDERS: List[str] = [
    "Mining",
    "Exobiology",
    "Farming",
    "Trade",
    "Scenic",
    "Settlements",
    "Stations",
    "General",
]

_BOOKMARK_FOLDER_ALIASES: Dict[str, str] = {
    "": "General",
    "general": "General",
    "settlement": "Settlements",
    "settlements": "Settlements",
    "odyssey settlement": "Settlements",
    "odyssey settlements": "Settlements",
    "station": "Stations",
    "stations": "Stations",
    "port": "Stations",
    "ports": "Stations",
    "starport": "Stations",
    "starports": "Stations",
    "outpost": "Stations",
    "outposts": "Stations",
    "carrier": "Stations",
    "fleet carrier": "Stations",
    "mining": "Mining",
    "mine": "Mining",
    "hotspot": "Mining",
    "hotspots": "Mining",
    "ring": "Mining",
    "exobiology": "Exobiology",
    "exobio": "Exobiology",
    "bio": "Exobiology",
    "biology": "Exobiology",
    "farming": "Farming",
    "farm": "Farming",
    "materials": "Farming",
    "material": "Farming",
    "mats": "Farming",
    "trade": "Trade",
    "trading": "Trade",
    "market": "Trade",
    "scenic": "Scenic",
    "sightseeing": "Scenic",
    "view": "Scenic",
}


def _normalize_bookmark_folder(raw_folder: Any) -> str:
    clean = str(raw_folder or "").strip()
    if not clean:
        return "General"
    low = clean.lower()
    if low in _BOOKMARK_FOLDER_ALIASES:
        return _BOOKMARK_FOLDER_ALIASES[low]
    for canon in DEFAULT_BOOKMARK_FOLDERS:
        if canon.lower() == low:
            return canon
    return clean


def compute_construction_ship_loads(remaining_total: Any, cargo_capacity: Any) -> Optional[int]:
    """
    Computes remaining hauling trips (`ceil(remaining_total / cargo_capacity)`).
    Returns `None` when `cargo_capacity <= 0` or unavailable, and `0` when `remaining_total <= 0`.
    """
    try:
        cap = float(cargo_capacity)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cap) or cap <= 0.0:
        return None
    try:
        rem = float(remaining_total or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(rem) or rem <= 0.0:
        return 0
    return int(math.ceil(rem / cap))


def _format_carrier_stats_payload(raw_ev: Dict[str, Any], current_system: str = "") -> Optional[Dict[str, Any]]:
    if not isinstance(raw_ev, dict) or not raw_ev:
        return None
    callsign = str(raw_ev.get("Callsign") or "").strip()
    name = str(raw_ev.get("Name") or "").strip()
    if not callsign and not name:
        return None
    fin = raw_ev.get("Finance") if isinstance(raw_ev.get("Finance"), dict) else {}
    spc = raw_ev.get("SpaceUsage") if isinstance(raw_ev.get("SpaceUsage"), dict) else {}
    return {
        "name": name,
        "callsign": callsign,
        "current_system": str(current_system or raw_ev.get("StarSystem") or "").strip(),
        "fuel_level": int(raw_ev.get("FuelLevel") or 0),
        "jump_range_curr": raw_ev.get("JumpRangeCurr"),
        "jump_range_max": raw_ev.get("JumpRangeMax"),
        "docking_access": str(raw_ev.get("DockingAccess") or "all").strip(),
        "allow_notorious": bool(raw_ev.get("AllowNotorious")),
        "pending_decommission": bool(raw_ev.get("PendingDecommission")),
        "carrier_balance": int(fin.get("CarrierBalance") or 0),
        "reserve_balance": int(fin.get("ReserveBalance") or 0),
        "available_balance": int(fin.get("AvailableBalance") or 0),
        "reserve_percent": fin.get("ReservePercent"),
        "tax_rate_rearm": fin.get("TaxRate_rearm"),
        "tax_rate_refuel": fin.get("TaxRate_refuel"),
        "tax_rate_repair": fin.get("TaxRate_repair"),
        "space_usage": {
            "total_capacity": int(spc.get("TotalCapacity") or 0),
            "cargo": int(spc.get("Cargo") or 0),
            "cargo_reserved": int(spc.get("CargoSpaceReserved") or 0),
            "crew": int(spc.get("Crew") or 0),
            "ship_packs": int(spc.get("ShipPacks") or 0),
            "module_packs": int(spc.get("ModulePacks") or 0),
            "free_space": int(spc.get("FreeSpace") or 0),
        },
    }


_STORED_MODULES_CACHE_PATH = os.path.join("data", "ed_stored_modules_cache.json")


def _format_stored_modules_payload(sm_ev: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(sm_ev, dict) or not isinstance(sm_ev.get("Items"), list):
        return []
    out: List[Dict[str, Any]] = []
    for it in sm_ev["Items"]:
        if not isinstance(it, dict):
            continue
        mod_name = str(it.get("Name_Localised") or it.get("Name") or "").strip()
        if not mod_name:
            continue
        out.append({
            "name": mod_name,
            "system": "In Transit" if it.get("InTransit") else str(it.get("StarSystem") or "").strip(),
            "station": str(it.get("StationName") or "").strip(),
            "engineering": str(it.get("EngineerModifications") or "").strip(),
            "level": it.get("Level"),
            "hot": bool(it.get("Hot")),
            "buy_price": it.get("BuyPrice"),
        })
    return out


def _save_stored_modules_cache(items: List[Dict[str, Any]], cache_path: str = _STORED_MODULES_CACHE_PATH) -> None:
    try:
        os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump({"updated_at": time.time(), "items": list(items)}, fh, indent=2)
    except Exception:
        pass


def _load_stored_modules_cache(cache_path: str = _STORED_MODULES_CACHE_PATH) -> List[Dict[str, Any]]:
    try:
        if not os.path.exists(cache_path):
            return []
        with open(cache_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("items") if isinstance(data, dict) else None
        return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
    except Exception:
        return []


def _format_reputation_payload(raw_ev: Dict[str, Any]) -> Optional[Dict[str, float]]:
    if not isinstance(raw_ev, dict) or not raw_ev:
        return None
    out: Dict[str, float] = {}
    for key in ("Federation", "Empire", "Alliance", "Independent"):
        val = raw_ev.get(key)
        if val is not None:
            try:
                out[key] = round(float(val), 1)
            except (TypeError, ValueError):
                pass
    return out or None


class EliteDangerousExtension(GameExtension):
    module_id = "elite_dangerous"
    version = "1.0.0"
    author = "Soleneth"
    description = (
        "Official Elite Dangerous extension: Spansh Plotter, EDDN Sync, "
        "System Intel, Ambient Radio Chatter, Crew Callouts, Custom Bookmarks, "
        "Carrier Crews, and Journal History Indexer."
    )

    def __init__(self) -> None:
        self.game_manager: Any = None
        self.engine: Any = None
        self.plotter: Optional[ElitePlotterManager] = None
        self.eddn_worker: Optional[EddnUploaderWorker] = None
        self.ambient_radio: Optional[AmbientRadioEngine] = None
        self.journal_indexer: Optional[JournalIndexer] = None
        self.callouts: Optional[EliteCalloutsEngine] = None
        self.shopping_manager: EngineeringShoppingManager = EngineeringShoppingManager()
        self.bgs_powerplay: BgsPowerplayTracker = BgsPowerplayTracker()
        self.surface_nav: SurfaceNavManager = SurfaceNavManager()
        self.massacre_tracker: Optional[MassacreStackTracker] = None
        self.mission_tracker: Optional[MissionTracker] = None
        self.underworld: Optional[UnderworldManager] = None
        self._profile_extras_cache: Dict[str, Any] = {}
        self._live_carrier_stats: Optional[Dict[str, Any]] = None
        self._live_carrier_system: str = ""
        self._live_reputation: Optional[Dict[str, float]] = None
        self._live_stored_modules: Optional[List[Dict[str, Any]]] = None
        self._stored_modules_cache_path: str = _STORED_MODULES_CACHE_PATH
        self._live_loadout_modules: List[Dict[str, Any]] = []
        self._live_loadout_event: Optional[Dict[str, Any]] = None
        self._auto_tab_seq: int = 0
        self._last_auto_tab_event: Optional[Dict[str, Any]] = None
        self._nav_route_cache_mtime: float = 0.0
        self._nav_route_cache_raw: Optional[List[Dict[str, Any]]] = None
        self._community_goals: Dict[str, Dict[str, Any]] = {}
        self._arrival_system_key: str = ""
        self._arrival_body_name: str = ""
        self._arrival_body_id: Optional[int] = None
        self._announced_undiscovered_systems: Set[str] = set()

    @staticmethod
    def _parse_iso_expiry_ts(raw_expiry: Any) -> Optional[float]:
        s = str(raw_expiry or "").strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            if len(s) == 10 and s[4] == "-" and s[7] == "-":
                s = s + "T23:59:59+00:00"
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            return None

    def prune_expired_events(
        self,
        profile: Optional[Dict[str, Any]] = None,
        now_ts: Optional[float] = None,
    ) -> int:
        """Removes expired Community Goals, seasonal events, and expired copilot_log entries."""
        now = float(now_ts) if now_ts is not None else time.time()
        pruned = 0

        expired_cg_ids = [
            cgid
            for cgid, cg in self._community_goals.items()
            if isinstance(cg, dict) and cg.get("expiry_ts") is not None and float(cg["expiry_ts"]) < now
        ]
        for cgid in expired_cg_ids:
            self._community_goals.pop(cgid, None)
            pruned += 1

        if isinstance(profile, dict):
            act_events = profile.get("active_events")
            if isinstance(act_events, list) and act_events:
                kept_ev = []
                for ev in act_events:
                    if not isinstance(ev, dict):
                        continue
                    exp_ts = self._parse_iso_expiry_ts(ev.get("expires_at") or ev.get("expiry"))
                    if exp_ts is not None and exp_ts < now:
                        pruned += 1
                    else:
                        kept_ev.append(ev)
                if len(kept_ev) != len(act_events):
                    profile["active_events"] = kept_ev

            clog = profile.get("copilot_log")
            if isinstance(clog, list) and clog:
                kept_log = []
                for entry in clog:
                    if not isinstance(entry, dict):
                        kept_log.append(entry)
                        continue
                    exp_ts = self._parse_iso_expiry_ts(entry.get("expires_at") or entry.get("expiry"))
                    if exp_ts is not None and exp_ts < now:
                        pruned += 1
                    else:
                        kept_log.append(entry)
                if len(kept_log) != len(clog):
                    profile["copilot_log"] = kept_log

        return pruned

    def get_active_events_summary(
        self,
        profile: Optional[Dict[str, Any]] = None,
        now_ts: Optional[float] = None,
    ) -> str:
        """Returns a concise one-line summary of active Community Goals and seasonal events."""
        self.prune_expired_events(profile, now_ts=now_ts)
        bits: List[str] = []
        for cg in self._community_goals.values():
            title = str(cg.get("title") or "").strip()
            if not title:
                continue
            contrib = cg.get("player_contribution")
            stn = str(cg.get("station") or "").strip()
            sys_n = str(cg.get("system") or "").strip()
            loc_str = f" @ {stn} ({sys_n})" if stn and sys_n else (f" ({sys_n})" if sys_n else "")
            if contrib is not None:
                bits.append(f"CG: {title}{loc_str} — {contrib} contributed")
            else:
                bits.append(f"CG: {title}{loc_str}")
        if isinstance(profile, dict):
            for ev in (profile.get("active_events") or []):
                if not isinstance(ev, dict):
                    continue
                etitle = str(ev.get("title") or ev.get("name") or "").strip()
                if not etitle:
                    continue
                done = ev.get("completed")
                tot = ev.get("total")
                if done is not None and tot is not None:
                    bits.append(f"Event: {etitle} ({done}/{tot} complete)")
                else:
                    bits.append(f"Event: {etitle}")
        return "; ".join(bits)

    def matches_game(self, game_id: str, profile: Optional[Dict[str, Any]] = None) -> bool:
        return bool(is_elite_dangerous_game(game_id, profile))

    def get_callout_toggles(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in CALLOUT_TOGGLES]

    def on_callout_settings_changed(self, game_id: str, settings: Dict[str, bool]) -> None:
        if self.callouts is not None:
            self.callouts.on_callout_settings_changed(game_id, settings)

    def describe_cargo_context(self, state_snapshot: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        c_items = st.get("cargo_items") if st.get("cargo_items") is not None else st.get("cargo_manifest")
        c_count = st.get("cargo_count") if st.get("cargo_count") is not None else st.get("cargo_used")
        if c_items is None and c_count is None:
            return None
        return analyze_cargo_manifest(c_items, cargo_count=c_count)

    def _resolve_live_station_context(
        self,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> tuple[str, str]:
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        st_name = str(st.get("station") or st.get("station_name") or "").strip()
        st_type = str(st.get("station_type") or "").strip()
        radio = getattr(self, "ambient_radio", None)
        if radio is not None:
            try:
                with radio._lock:
                    ctx = dict(getattr(radio, "_ctx", None) or {})
                if not st_name:
                    st_name = str(ctx.get("station_name") or "").strip()
                if not st_type:
                    st_type = str(ctx.get("station_type") or "").strip()
            except Exception:
                pass
        return st_name, st_type

    def get_crew_voice_filter_profile(
        self,
        state_snapshot: Optional[Dict[str, Any]] = None,
        profile: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Applies an encrypted ship-to-suit/SRV comms filter to crew voices whenever
        the Commander is on foot or driving the single-seat SRV, unless disabled
        via the `secure_comms_remote_filter` profile toggle.
        """
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        prof = profile if isinstance(profile, dict) else {}
        if not bool(prof.get("secure_comms_remote_filter", True)):
            return None
        if bool(st.get("on_foot")) or bool(st.get("in_srv")):
            return {
                "preset": "secure_comms",
                "low_hz": 220.0,
                "high_hz": 4200.0,
                "drive": 1.18,
                "include_chirps": True,
            }
        return None

    def describe_chitchat_context(
        self,
        state_snapshot: Optional[Dict[str, Any]] = None,
        event_type: str = "",
        profile: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Shifts crew chatter perspective when the Commander is away from the ship
        (on foot or in the single-seat SRV) so the crew speaks over encrypted remote
        comms instead of talking about docking clamps or empty cargo holds.
        """
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        star_sys = str(st.get("star_system") or "").strip()
        stn_name, _ = self._resolve_live_station_context(st)
        body = str(st.get("body") or "").strip()
        ship_name = str(
            st.get("ship_display_name") or st.get("ship_name") or st.get("ship") or "the ship"
        ).strip()

        if bool(st.get("on_foot")):
            if bool(st.get("on_foot_social_space")):
                sub_loc = f"inside the station concourse / social space at {stn_name or star_sys or 'the port'}"
            elif bool(st.get("on_foot_in_hangar")):
                sub_loc = f"in the docking hangar at {stn_name or star_sys or 'the port'}"
            elif bool(st.get("on_foot_exterior")) or bool(st.get("on_foot_on_planet")):
                sub_loc = f"out on foot at {stn_name or body or star_sys or 'the planetary surface'}"
            elif bool(st.get("on_foot_in_station")):
                sub_loc = f"on foot inside {stn_name or star_sys or 'the station'}"
            else:
                sub_loc = f"on foot near {stn_name or body or star_sys or 'the landing site'}"

            env_cues: List[str] = []
            if bool(st.get("low_oxygen")):
                env_cues.append("low suit oxygen")
            if bool(st.get("low_health")):
                env_cues.append("low suit health")
            if bool(st.get("is_in_danger")) or bool(st.get("in_combat")):
                env_cues.append("active threat nearby")
            if bool(st.get("very_cold")):
                env_cues.append("extreme cold")
            elif bool(st.get("cold")):
                env_cues.append("cold environment")
            if bool(st.get("very_hot")):
                env_cues.append("extreme heat")
            elif bool(st.get("hot")):
                env_cues.append("hot environment")
            if bool(st.get("breathable_atmosphere")):
                env_cues.append("breathable atmosphere")
            env_part = f" ({', '.join(env_cues)})" if env_cues else ""

            bp_consumables = st.get("backpack_consumables")
            bp_items = st.get("backpack_items")
            bp_data = st.get("backpack_data")
            if bp_consumables is None:
                gm = getattr(self, "game_manager", None)
                adapter = getattr(gm, "active_telemetry_adapter", None) if gm is not None else None
                if adapter is not None and hasattr(adapter, "get_state"):
                    try:
                        full_st = adapter.get_state() or {}
                        if isinstance(full_st, dict):
                            if bp_consumables is None:
                                bp_consumables = full_st.get("backpack_consumables")
                            if bp_items is None:
                                bp_items = full_st.get("backpack_items")
                            if bp_data is None:
                                bp_data = full_st.get("backpack_data")
                    except Exception:
                        pass

            def _fmt_bp_entries(entries: Any, cap: int) -> List[str]:
                out: List[str] = []
                if not isinstance(entries, list):
                    return out
                for it in entries:
                    if not isinstance(it, dict):
                        continue
                    nm = str(it.get("name") or "").strip()
                    try:
                        cnt = int(it.get("count") or 0)
                    except (TypeError, ValueError):
                        cnt = 0
                    if nm and cnt > 0:
                        out.append(f"{nm} x{cnt}")
                        if len(out) >= cap:
                            break
                return out

            if isinstance(bp_consumables, list):
                cons_parts = _fmt_bp_entries(bp_consumables, 10)
                if cons_parts:
                    backpack_grounding = (
                        " LIVE SUIT CONSUMABLES (ground truth from Backpack.json): "
                        + ", ".join(cons_parts)
                        + ". STRICT ACCURACY: Never claim the Commander is missing a medkit, energy cell, "
                        "or grenade listed here, and never invent fake suit telemetry readings."
                    )
                else:
                    backpack_grounding = (
                        " LIVE SUIT CONSUMABLES (ground truth from Backpack.json): Empty (0 consumables carried). "
                        "STRICT ACCURACY: Never invent fake suit telemetry readings."
                    )
            else:
                backpack_grounding = (
                    " STRICT ACCURACY: Do not invent fake suit telemetry readings or claim the Commander forgot "
                    "medkits, energy cells, or gear."
                )

            loot_parts = _fmt_bp_entries(bp_items, 6) + _fmt_bp_entries(bp_data, 6)
            if loot_parts:
                backpack_grounding += " Carried backpack items/data: " + ", ".join(loot_parts[:6]) + "."

            return {
                "context_mode": "on_foot",
                "phase_override": (
                    f"Commander is ON FOOT {sub_loc}{env_part}; "
                    f"the crew is back aboard {ship_name} talking over encrypted suit comms"
                ),
                "grounding": (
                    "ON-FOOT ENCRYPTED SUIT COMMS RULE: The Commander is currently ON FOOT away from the ship, "
                    "while you and the crew remain aboard the parked ship speaking over a secure ship-to-suit radio link. "
                    "DO NOT talk about ship docking clamps, landing pads, empty cargo holds, cargo racks, ship thrusters, "
                    "or flying the ship. Focus instead on suit/ground overwatch, settlement/concourse/exobiology vibes, "
                    "or playful ship-side check-ins (e.g., coffee getting cold on the bridge, keeping the engines warm, "
                    "holding the ramp ready for a fast dust-off)."
                    + backpack_grounding
                ),
                "suppress_cargo_grounding": True,
                "suppress_route_grounding": True,
                "suppress_ship_status_context": True,
                "prefer_screen_peek": True,
            }

        if bool(st.get("in_srv")):
            surf_loc = body or stn_name or star_sys or "the planetary surface"
            return {
                "context_mode": "srv",
                "phase_override": (
                    f"Commander is driving the single-seat SRV across {surf_loc}; "
                    f"the crew is back aboard {ship_name} monitoring over encrypted comms"
                ),
                "grounding": (
                    "SINGLE-SEAT SRV ENCRYPTED COMMS RULE: The Commander is driving solo in the single-seat SRV "
                    "on the planetary surface while you and the crew remain aboard the ship speaking over a secure comms link. "
                    "DO NOT talk about ship docking clamps, ship cargo holds, mail slots, or flying the main ship. "
                    "Focus on SRV driving, low-G terrain jumps, turret/wave-scanner prospecting, rough landings, "
                    "surface geology/exobiology, or ship-side overwatch/recall banter."
                ),
                "suppress_cargo_grounding": True,
                "suppress_route_grounding": True,
                "suppress_ship_status_context": True,
                "prefer_screen_peek": False,
            }

        return None

    def describe_chitchat_grounding(
        self,
        state_snapshot: Optional[Dict[str, Any]] = None,
        event_type: str = "",
    ) -> str:
        st_chk = state_snapshot if isinstance(state_snapshot, dict) else {}
        remote_mode = bool(st_chk.get("on_foot")) or bool(st_chk.get("in_srv"))
        raid_grounding = ""
        if str(event_type or "").strip().lower() == "undocked":
            radio_raid = getattr(self, "ambient_radio", None)
            if radio_raid is not None and hasattr(radio_raid, "get_departure_raid_grounding"):
                try:
                    raid_grounding = str(radio_raid.get_departure_raid_grounding(state_snapshot=st_chk) or "").strip()
                except Exception:
                    raid_grounding = ""
        dock_rule = ""
        if not remote_mode:
            st_name, st_type = self._resolve_live_station_context(st_chk)
            if str(event_type or "").strip().lower() == "approachsettlement" and not st_type:
                st_type = "OnFootSettlement"
            if station_has_mail_slot(st_type, st_name):
                dock_rule = (
                    f" DOCKING FACILITY: {st_name or 'Station'} ({st_type}) is an enclosed starport/asteroid base "
                    "(mail slot present)."
                )
            elif st_name or st_type:
                dock_rule = (
                    f" DOCKING FACILITY RULE: Current/approached facility '{st_name or 'landing site'}' "
                    f"({st_type or 'open-pad facility'}) has EXPOSED OPEN EXTERIOR LANDING PADS — it has "
                    "NO mail slot, NO orbital slot, and NO enclosed access corridor. NEVER mention a mail slot, "
                    "mailslot, orbital slot, toast rack, or docking corridor here."
                )
            else:
                dock_rule = (
                    " DOCKING TERMINOLOGY RULE: NEVER mention a mail slot, mailslot, orbital slot, or toast rack "
                    "unless actively at a Large Starport (Coriolis/Orbis/Ocellus) or Asteroid Base. "
                    "Settlements, Planetary Ports, Outposts, Fleet Carriers, Squadron Carriers, and Megaships have "
                    "open exterior pads with NO mail slot."
                )

        star_sys = str(st_chk.get("star_system") or "").strip()
        if star_sys and star_sys.lower() not in ("unknown", "—", "none"):
            body_grounding = ""
            radio = getattr(self, "ambient_radio", None)
            if radio is not None:
                matching_ctx = None
                try:
                    sys_low = star_sys.lower()
                    with radio._lock:
                        for cand_ctx in getattr(radio, "_system_ctx", {}).values():
                            if isinstance(cand_ctx, dict) and str(cand_ctx.get("star_system") or "").strip().lower() == sys_low:
                                matching_ctx = cand_ctx
                                break
                    sb = radio._get_established_system_bodies(star_sys, ctx=matching_ctx)
                    body_grounding = AmbientRadioEngine.format_system_bodies_grounding(sb)
                except Exception:
                    body_grounding = ""
            else:
                try:
                    from .system_intel import get_ed_system_intel_manager
                    cached = get_ed_system_intel_manager().get_cached_system_intel(star_sys)
                    if isinstance(cached, dict):
                        sb = AmbientRadioEngine.aggregate_system_bodies(star_sys, intel_cached=cached)
                        body_grounding = AmbientRadioEngine.format_system_bodies_grounding(sb)
                except Exception:
                    body_grounding = ""
            if body_grounding:
                return f"{dock_rule} {body_grounding} {raid_grounding}".strip()

        return f"{dock_rule} {raid_grounding}".strip()

    def describe_live_telemetry_context(
        self,
        game_id: str,
        state_snapshot: Optional[Dict[str, Any]] = None,
        profile: Optional[Dict[str, Any]] = None,
    ) -> str:
        if not self.matches_game(game_id, profile):
            return ""
        parts: List[str] = []
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        cur_sys = str(st.get("star_system") or "").strip()
        cur_stn = str(st.get("station") or st.get("settlement") or "").strip()
        cur_body = str(st.get("body") or "").strip()

        tracker = self.mission_tracker
        if tracker is None and self.game_manager is not None:
            try:
                tracker = self._ensure_mission_tracker(self.game_manager)
            except Exception:
                tracker = None
        if tracker is not None and hasattr(tracker, "format_active_missions_for_prompt"):
            try:
                m_txt = str(tracker.format_active_missions_for_prompt(
                    current_system=cur_sys,
                    current_station=cur_stn,
                    max_items=4,
                ) or "").strip()
                if m_txt:
                    parts.append(m_txt)
            except Exception:
                pass

        plotter = self.plotter or (getattr(self.game_manager, "ed_plotter", None) if self.game_manager is not None else None)
        if plotter is not None and hasattr(plotter, "get_snapshot"):
            try:
                snap = plotter.get_snapshot() or {}
                active_rt = str(snap.get("active_route_type") or "").strip().lower()
                route = (snap.get("routes") or {}).get(active_rt) if active_rt else None
                hops = route.get("hops") if isinstance(route, dict) else None
                if isinstance(hops, list) and hops:
                    cur_hop = next(
                        (h for h in hops if isinstance(h, dict) and str(h.get("status") or "").lower() == "current"),
                        None,
                    )
                    if cur_hop is None:
                        cur_hop = next(
                            (h for h in hops if isinstance(h, dict) and str(h.get("status") or "").lower() not in ("completed", "passed")),
                            None,
                        )
                    if cur_hop is not None:
                        done_cnt = sum(
                            1 for h in hops if isinstance(h, dict) and str(h.get("status") or "").lower() in ("completed", "passed")
                        )
                        total_cnt = len(hops)
                        if active_rt == "xeno":
                            def _fmt_cr(v: Any) -> str:
                                amt = int(v or 0)
                                return f"{amt / 1_000_000:.1f}M Cr" if amt >= 1_000_000 else f"{amt:,} Cr"

                            tgt_list = [
                                f"{t.get('species')} ({_fmt_cr(t.get('value'))})"
                                for t in (cur_hop.get("targets") or [])
                                if isinstance(t, dict) and t.get("species")
                            ]
                            tgt_txt = ", ".join(tgt_list) if tgt_list else "see route"
                            body_lbl = str(cur_hop.get("body_full") or f"{cur_hop.get('system', '')} {cur_hop.get('body', '')}").strip()
                            dist_ls = int(cur_hop.get("distance_ls") or 0)
                            line = (
                                f"Active Xeno-Survey Stop {done_cnt + 1}/{total_cnt}: "
                                f"{body_lbl} ({dist_ls:,} Ls) — Targets: {tgt_txt} "
                                f"[Est: {_fmt_cr(cur_hop.get('est_payout'))}]."
                            )
                            cur_sys_low = cur_sys.lower()
                            target_sys_low = str(cur_hop.get("system") or "").strip().lower()
                            match_sys_low = cur_sys_low or target_sys_low
                            if match_sys_low:
                                sys_hops = [
                                    h for h in hops
                                    if isinstance(h, dict)
                                    and str(h.get("system") or "").strip().lower() == match_sys_low
                                    and str(h.get("status") or "").lower() not in ("completed", "passed")
                                ]
                                cur_body_full_low = str(cur_hop.get("body_full") or "").strip().lower()
                                other_bodies = [
                                    str(h.get("body") or h.get("body_full") or "").strip()
                                    for h in sys_hops
                                    if str(h.get("body_full") or "").strip().lower() != cur_body_full_low
                                ]
                                if other_bodies:
                                    line += f" Other plotted bodies in {cur_sys or cur_hop.get('system')}: {', '.join(other_bodies[:8])}."
                                if cur_body:
                                    cb_low = cur_body.lower()
                                    if cb_low != cur_body_full_low:
                                        matched_cb = next(
                                            (
                                                h for h in sys_hops
                                                if str(h.get("body_full") or "").strip().lower() == cb_low
                                                or str(h.get("body") or "").strip().lower() == cb_low
                                            ),
                                            None,
                                        )
                                        if matched_cb is not None:
                                            cb_tgts = ", ".join(
                                                f"{t.get('species')} ({_fmt_cr(t.get('value'))})"
                                                for t in (matched_cb.get("targets") or [])
                                                if isinstance(t, dict) and t.get("species")
                                            )
                                            if cb_tgts:
                                                line += f" Current body ({cur_body}) plotted targets: {cb_tgts}."
                            parts.append(line)
                        else:
                            rem_cnt = max(0, total_cnt - done_cnt)
                            rem_ly = float(route.get("remaining_ly") or 0.0)
                            next_sys = str(cur_hop.get("system") or cur_hop.get("station") or "").strip()
                            ly_txt = f", {rem_ly:,.1f} LY left" if rem_ly > 0 else ""
                            parts.append(
                                f"Active {active_rt.capitalize()} Route: Stop {done_cnt + 1}/{total_cnt} -> "
                                f"{next_sys} ({rem_cnt} remaining{ly_txt})."
                            )
            except Exception:
                pass

        indexer = self.journal_indexer or (getattr(self.game_manager, "ed_journal_indexer", None) if self.game_manager is not None else None)
        if indexer is not None and hasattr(indexer, "get_unsold_data"):
            try:
                u = indexer.get_unsold_data() or {}
                total_u = int(u.get("unsold_total_cr") or 0)
                if total_u > 0:
                    def _fmt_u(v: Any) -> str:
                        amt = int(v or 0)
                        if amt >= 1_000_000:
                            return f"{amt / 1_000_000:.1f}M"
                        if amt >= 1_000:
                            return f"{amt / 1_000:.0f}K"
                        return str(amt)

                    exo_tot = int(u.get("unsold_exobio_cr") or 0)
                    exo_ff = int(u.get("unsold_exobio_ff_bonus_cr") or 0)
                    exo_ff_c = int(u.get("unsold_exobio_ff_count") or 0)
                    exo_reg_c = int(u.get("unsold_exobio_regular_count") or 0)
                    carto_tot = int(u.get("unsold_carto_cr") or 0)
                    carto_new = int(u.get("unsold_carto_new_bodies") or 0)
                    carto_est = int(u.get("unsold_carto_established_bodies") or 0)
                    carto_1st = int(u.get("unsold_carto_first_discovered_cr") or 0) + int(u.get("unsold_carto_first_mapped_cr") or 0)
                    exo_tag = f"Bio {_fmt_u(exo_tot)} ({exo_ff_c} FF, {exo_reg_c} reg" + (f", +{_fmt_u(exo_ff)} FF bonus)" if exo_ff > 0 else ")")
                    expl_tag = f"Expl {_fmt_u(carto_tot)} ({carto_new} new, {carto_est} est" + (f", +{_fmt_u(carto_1st)} 1st bonus)" if carto_1st > 0 else ")")
                    parts.append(f"Unsold Data at Risk: {_fmt_u(total_u)} Cr — {exo_tag}; {expl_tag}.")
            except Exception:
                pass

        return "\n".join(parts)

    def sanitize_proactive_callout(
        self,
        text: str,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> str:
        st_name, st_type = self._resolve_live_station_context(state_snapshot)
        out = sanitize_mail_slot_references(text, station_type=st_type, station_name=st_name)
        out = sanitize_npc_meta_terms(out)
        return sanitize_anarchy_terms(out)

    def resolve_event_chatter_routing(
        self,
        game_id: str,
        event_type: str,
        raw_event: Dict[str, Any],
        state_snapshot: Dict[str, Any],
    ) -> Optional[str]:
        prof = self.game_manager.get_profile(game_id) if self.game_manager is not None else None
        if not self.matches_game(game_id, prof):
            return None
        radio = getattr(self, "ambient_radio", None)
        if radio is None or not hasattr(radio, "consume_event_chatter_routing"):
            return None
        return radio.consume_event_chatter_routing(game_id, event_type)

    def get_poi_extra_section(self, game_id: str) -> Optional[Dict[str, Any]]:
        prof = self.game_manager.get_profile(game_id) if self.game_manager is not None else None
        if not self.matches_game(game_id, prof):
            return None
        return {
            "id": "ed_custom_bookmarks",
            "type": "bookmarks",
            "title": "CUSTOM BOOKMARKS",
            "icon": "🔖",
            "subtitle": "Categorized systems, mining hotspots, exobiology sites, and scenic waypoints stored in history.db.",
            "default_folders": list(DEFAULT_BOOKMARK_FOLDERS),
        }

    def _resolve_journal_dir(self, game_manager: Any) -> Optional[str]:
        if game_manager is None:
            return None
        adapter = getattr(game_manager, "active_telemetry_adapter", None)
        adapter_dir = getattr(adapter, "journal_dir", None)
        if isinstance(adapter_dir, str) and adapter_dir.strip():
            return os.path.expandvars(adapter_dir.strip())

        for gid in ("elite_dangerous", "elite_dangerous_64"):
            try:
                prof = game_manager.get_profile(gid)
            except Exception:
                prof = None
            if not isinstance(prof, dict):
                continue
            tel = prof.get("telemetry") if isinstance(prof.get("telemetry"), dict) else {}
            raw = tel.get("dir") or prof.get("journal_dir") or prof.get("telemetry_dir") or ""
            if isinstance(raw, str) and raw.strip():
                return os.path.expandvars(raw.strip())
        return None

    def start(self, game_manager: Any, engine: Any = None) -> None:
        self.game_manager = game_manager
        self.engine = engine

        if game_manager is not None:
            if getattr(game_manager, "ed_plotter", None) is None:
                game_manager.ed_plotter = ElitePlotterManager()
            self.plotter = game_manager.ed_plotter

            if getattr(game_manager, "eddn_worker", None) is None:
                game_manager.eddn_worker = EddnUploaderWorker(game_manager)
            self.eddn_worker = game_manager.eddn_worker

            if getattr(game_manager, "ed_journal_indexer", None) is None:
                game_manager.ed_journal_indexer = JournalIndexer(
                    journal_dir=self._resolve_journal_dir(game_manager),
                )
            self.journal_indexer = game_manager.ed_journal_indexer
        else:
            self.plotter = self.plotter or ElitePlotterManager()
            self.journal_indexer = self.journal_indexer or JournalIndexer()

        if self.plotter is not None and hasattr(self.plotter, "set_route_updated_callback"):
            def _on_plotter_route_updated(snap: Dict[str, Any]) -> None:
                gm_ref = self.game_manager
                ge = getattr(gm_ref, "_game_engine", None) if gm_ref is not None else self.engine
                if ge and callable(getattr(ge, "on_notify", None)) and isinstance(snap, dict):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **snap})
                    except Exception:
                        pass

            self.plotter.set_route_updated_callback(_on_plotter_route_updated)

        if self.plotter is not None and hasattr(self.plotter, "set_refuel_injected_callback"):
            def _on_plotter_refuel_injected(info: Dict[str, Any]) -> None:
                if self.callouts is not None and hasattr(self.callouts, "emit_neutron_refuel_inserted"):
                    try:
                        self.callouts.emit_neutron_refuel_inserted("elite_dangerous", info)
                    except Exception:
                        pass

            self.plotter.set_refuel_injected_callback(_on_plotter_refuel_injected)

        if self.journal_indexer is not None:
            try:
                self.journal_indexer.start()
            except Exception as e:
                logger.debug("[ED_EXT] Error starting journal_indexer: %s", e)

        self._ensure_massacre_tracker(game_manager)
        try:
            m_tracker = self._ensure_mission_tracker(game_manager)
            jdir_m = self._resolve_journal_dir(game_manager)
            if jdir_m:
                m_tracker.rehydrate_from_journals(jdir_m)
        except Exception as e:
            logger.debug("[ED_EXT] Error rehydrating mission_tracker: %s", e)

        jdir: Optional[str] = None
        try:
            jdir = self._resolve_journal_dir(game_manager)
            if jdir:
                self.bgs_powerplay.seed_from_journal_dir(jdir)
        except Exception as e:
            logger.debug("[ED_EXT] Error seeding bgs_powerplay: %s", e)

        if self.ambient_radio is None and game_manager is not None:
            tts_mgr = getattr(engine, "tts_manager", None) if engine is not None else None
            self.ambient_radio = AmbientRadioEngine(
                game_manager,
                engine=engine,
                tts_manager=tts_mgr,
                journal_indexer=self.journal_indexer,
                bgs_tracker=self.bgs_powerplay,
            )
            game_manager.ambient_radio = self.ambient_radio
        elif self.ambient_radio is not None:
            if getattr(self.ambient_radio, "journal_indexer", None) is None:
                self.ambient_radio.journal_indexer = self.journal_indexer
            if getattr(self.ambient_radio, "bgs_tracker", None) is None:
                self.ambient_radio.bgs_tracker = self.bgs_powerplay
        if self.ambient_radio is not None and jdir:
            for _gid in ("elite_dangerous", "elite_dangerous_64"):
                try:
                    self.ambient_radio.seed_commander_and_crime_state(_gid, jdir)
                except Exception as e:
                    logger.debug("[ED_EXT] Error seeding ambient_radio state for %s: %s", _gid, e)

        if self.callouts is None:
            self.callouts = EliteCalloutsEngine(
                game_manager=game_manager,
                engine=engine,
                journal_indexer=self.journal_indexer,
                bgs_tracker=self.bgs_powerplay,
            )
        else:
            self.callouts.game_manager = game_manager
            self.callouts.engine = engine
            self.callouts.journal_indexer = self.journal_indexer
            self.callouts.bgs_tracker = self.bgs_powerplay
        self.callouts.start()

    def stop(self) -> None:
        if self.callouts is not None:
            try:
                self.callouts.stop()
            except Exception as e:
                logger.debug("[ED_EXT] Error stopping callouts: %s", e)
        if self.ambient_radio is not None:
            try:
                self.ambient_radio.stop()
            except Exception as e:
                logger.debug("[ED_EXT] Error stopping ambient_radio: %s", e)
        if self.journal_indexer is not None:
            try:
                self.journal_indexer.stop()
            except Exception as e:
                logger.debug("[ED_EXT] Error stopping journal_indexer: %s", e)
        if self.massacre_tracker is not None:
            try:
                self.massacre_tracker.close()
            except Exception as e:
                logger.debug("[ED_EXT] Error closing massacre_tracker: %s", e)
        if self.mission_tracker is not None:
            try:
                self.mission_tracker.close()
            except Exception as e:
                logger.debug("[ED_EXT] Error closing mission_tracker: %s", e)

    def _read_modules_info_capabilities(
        self,
        journal_dir: Optional[str] = None,
        game_manager: Any = None,
    ) -> Dict[str, bool]:
        """Reads module capability booleans from `ModulesInfo.json` (mtime-cached)."""
        gm = game_manager or self.game_manager
        base_dir = str(
            journal_dir
            or self._resolve_journal_dir(gm)
            or os.path.expandvars(r"%USERPROFILE%\Saved Games\Frontier Developments\Elite Dangerous")
        ).strip()
        if not base_dir:
            return {}
        mpath = os.path.join(base_dir, "ModulesInfo.json")
        if not os.path.isfile(mpath):
            return {}
        try:
            st_stat = os.stat(mpath)
            if st_stat.st_size > 2_000_000:
                return {}
            cache = getattr(self, "_modules_info_cache", None)
            if (
                isinstance(cache, tuple)
                and len(cache) == 3
                and cache[0] == mpath
                and cache[1] == st_stat.st_mtime_ns
            ):
                return dict(cache[2])
            with open(mpath, "r", encoding="utf-8", errors="replace") as fh:
                raw = json.load(fh)
        except Exception:
            return {}

        modules = raw.get("Modules") if isinstance(raw, dict) else None
        if not isinstance(modules, list):
            return {}
        items_low = [
            str(m.get("Item") or "").strip().lower()
            for m in modules
            if isinstance(m, dict)
        ]
        has_neut = any(
            ("hpt_manifestscanneutraliser" in it or "manifestscanneutraliser" in it)
            for it in items_low
        )
        caps = {
            "has_scan_neutraliser": has_neut,
            "has_manifest_scan_neutraliser": has_neut,
            "has_heatsink": any("heatsinklauncher" in it for it in items_low),
            "has_shield_cell": any("shieldcellbank" in it for it in items_low),
            "has_chaff": any("chafflauncher" in it for it in items_low),
            "has_fighter_bay": any("fighterbay" in it for it in items_low),
            "has_ecm": any("electroniccountermeasure" in it for it in items_low),
        }
        self._modules_info_cache = (mpath, st_stat.st_mtime_ns, dict(caps))
        return caps

    def _ensure_massacre_tracker(self, game_manager: Any = None) -> MassacreStackTracker:
        gm = game_manager or self.game_manager
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        raw_db = getattr(indexer, "db_path", None) if indexer is not None else None
        target_db = coerce_valid_db_path(raw_db)
        if self.massacre_tracker is None:
            self.massacre_tracker = MassacreStackTracker(db_path=target_db)
        elif target_db and os.path.abspath(target_db) != os.path.abspath(self.massacre_tracker.db_path):
            self.massacre_tracker.rebind_db(target_db)
        return self.massacre_tracker

    def _ensure_mission_tracker(self, game_manager: Any = None) -> MissionTracker:
        gm = game_manager or self.game_manager
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        raw_db = getattr(indexer, "db_path", None) if indexer is not None else None
        target_db = coerce_valid_db_path(raw_db)
        if self.mission_tracker is None:
            self.mission_tracker = MissionTracker(db_path=target_db)
        elif target_db and os.path.abspath(target_db) != os.path.abspath(self.mission_tracker.db_path):
            self.mission_tracker.rebind_db(target_db)
        return self.mission_tracker

    def _ensure_underworld(self, game_manager: Any = None) -> UnderworldManager:
        gm = game_manager or self.game_manager
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        if self.underworld is None:
            self.underworld = get_ed_underworld_manager(journal_indexer=indexer)
        elif indexer is not None and self.underworld.journal_indexer is not indexer:
            self.underworld.journal_indexer = indexer
        return self.underworld

    def _emit_synthetic_event(
        self,
        game_id: str,
        event_name: str,
        synth_event: Dict[str, Any],
        state_snapshot: Dict[str, Any],
    ) -> None:
        gm = self.game_manager
        if gm is not None:
            cb = getattr(gm, "on_telemetry_event", None)
            if callable(cb):
                try:
                    cb(game_id, event_name, synth_event, state_snapshot)
                    return
                except Exception as exc:
                    logger.debug("[ED_EXT] Synthetic event callback error for %s: %s", event_name, exc)
        eng = self.engine
        trig_eng = getattr(eng, "trigger_engine", None) if eng is not None else None
        if trig_eng is not None and hasattr(trig_eng, "handle_event"):
            try:
                trig_eng.handle_event(game_id, event_name, synth_event, state_snapshot)
            except Exception as exc:
                logger.debug("[ED_EXT] Synthetic trigger_engine.handle_event error for %s: %s", event_name, exc)

    def _inject_history_context(
        self,
        ctx: Dict[str, str],
        state_snapshot: Any,
    ) -> None:
        clean_ctx = {k: v for k, v in (ctx or {}).items() if v}
        if isinstance(state_snapshot, dict):
            state_snapshot["history_context"] = dict(clean_ctx)
        adapter = getattr(self.game_manager, "active_telemetry_adapter", None) if self.game_manager is not None else None
        if adapter is not None and isinstance(getattr(adapter, "state", None), dict):
            lock = getattr(adapter, "_lock", None)
            if lock is not None:
                with lock:
                    adapter.state["history_context"] = dict(clean_ctx)
            else:
                adapter.state["history_context"] = dict(clean_ctx)

    def on_telemetry_event(
        self,
        game_id: str,
        event_type: str,
        raw_event: Dict[str, Any],
        state_snapshot: Dict[str, Any],
    ) -> None:
        prof = self.game_manager.get_profile(game_id) if self.game_manager is not None else None
        if not self.matches_game(game_id, prof):
            return
        if self.journal_indexer is not None:
            try:
                ctx = self.journal_indexer.process_live_event(event_type, raw_event)
                self._inject_history_context(ctx, state_snapshot)
            except Exception as e:
                logger.debug("[ED_EXT] journal_indexer.process_live_event error: %s", e)
        if self.plotter is not None:
            try:
                self.plotter.handle_journal_event(event_type, raw_event, state_snapshot)
            except Exception as e:
                logger.debug("[ED_EXT] plotter.handle_journal_event error: %s", e)
        if self.eddn_worker is not None:
            try:
                self.eddn_worker.handle_journal_event(game_id, event_type, raw_event, state_snapshot)
            except Exception as e:
                logger.debug("[ED_EXT] eddn_worker.handle_journal_event error: %s", e)
        try:
            self.bgs_powerplay.handle_journal_event(event_type, raw_event)
        except Exception as e:
            logger.debug("[ED_EXT] bgs_powerplay.handle_journal_event error: %s", e)
        if self.ambient_radio is not None:
            try:
                self.ambient_radio.handle_telemetry_event(game_id, event_type, raw_event, state_snapshot)
            except Exception as e:
                logger.debug("[ED_EXT] ambient_radio.handle_telemetry_event error: %s", e)
        try:
            self.shopping_manager.update_from_journal_event(event_type, raw_event)
        except Exception as e:
            logger.debug("[ED_EXT] shopping_manager.update_from_journal_event error: %s", e)
        if self.callouts is not None:
            try:
                self.callouts.handle_telemetry_event(game_id, event_type, raw_event, state_snapshot)
            except Exception as e:
                logger.debug("[ED_EXT] callouts.handle_telemetry_event error: %s", e)
        try:
            self.surface_nav.update_from_telemetry(event_type, raw_event, state_snapshot)
        except Exception as e:
            logger.debug("[ED_EXT] surface_nav.update_from_telemetry error: %s", e)
        try:
            m_tracker = self._ensure_massacre_tracker(self.game_manager)
            m_res = m_tracker.handle_journal_event(event_type, raw_event)
            for ready_stack in (m_res.get("newly_ready_stacks") or []):
                if self.callouts is not None:
                    self.callouts.emit_massacre_stack_ready(game_id, ready_stack)
        except Exception as e:
            logger.debug("[ED_EXT] massacre_tracker.handle_journal_event error: %s", e)
        try:
            self._ensure_mission_tracker(self.game_manager).handle_journal_event(event_type, raw_event)
        except Exception as e:
            logger.debug("[ED_EXT] mission_tracker.handle_journal_event error: %s", e)

        ev_name = str(event_type or (raw_event.get("event") if isinstance(raw_event, dict) else "") or "").strip()
        if isinstance(raw_event, dict):
            if ev_name == "Loadout":
                self._live_loadout_event = dict(raw_event)
                if isinstance(raw_event.get("Modules"), list):
                    self._live_loadout_modules = list(raw_event.get("Modules") or [])
            elif ev_name == "CarrierStats":
                parsed_fc = _format_carrier_stats_payload(raw_event, current_system=self._live_carrier_system)
                if parsed_fc is not None:
                    self._live_carrier_stats = parsed_fc
            elif ev_name in ("CarrierLocation", "CarrierJump"):
                csys = str(raw_event.get("StarSystem") or "").strip()
                if csys:
                    self._live_carrier_system = csys
                    if isinstance(self._live_carrier_stats, dict):
                        self._live_carrier_stats["current_system"] = csys
            elif ev_name == "Reputation":
                parsed_rep = _format_reputation_payload(raw_event)
                if parsed_rep is not None:
                    self._live_reputation = parsed_rep
            elif ev_name == "StoredModules":
                parsed_mods = _format_stored_modules_payload(raw_event)
                self._live_stored_modules = parsed_mods
                self._profile_extras_cache.clear()
                if parsed_mods:
                    _save_stored_modules_cache(parsed_mods, self._stored_modules_cache_path)
            elif ev_name == "CommunityGoal":
                for cg in (raw_event.get("CurrentGoals") or []):
                    if not isinstance(cg, dict) or cg.get("CGID") is None:
                        continue
                    cgid = str(cg["CGID"])
                    exp_str = str(cg.get("Expiry") or "").strip()
                    self._community_goals[cgid] = {
                        "cgid": cg["CGID"],
                        "title": str(cg.get("Title") or "").strip(),
                        "system": str(cg.get("SystemName") or "").strip(),
                        "station": str(cg.get("MarketName") or "").strip(),
                        "expiry": exp_str,
                        "expiry_ts": self._parse_iso_expiry_ts(exp_str),
                        "is_complete": bool(cg.get("IsComplete")),
                        "player_contribution": cg.get("PlayerContribution"),
                        "top_tier": (cg.get("TopTier") or {}).get("Name") if isinstance(cg.get("TopTier"), dict) else None,
                        "current_total": cg.get("CurrentTotal"),
                    }
                self.prune_expired_events(prof)
                try:
                    self.bgs_powerplay.handle_journal_event(ev_name, raw_event)
                except Exception:
                    pass
            elif ev_name == "CommunityGoalJoin":
                try:
                    self.bgs_powerplay.handle_journal_event(ev_name, raw_event)
                except Exception:
                    pass
            elif ev_name in ("CommunityGoalDiscard", "CommunityGoalReward"):
                cgid = str(raw_event.get("CGID") or "").strip()
                if cgid:
                    self._community_goals.pop(cgid, None)
                try:
                    self.bgs_powerplay.handle_journal_event(ev_name, raw_event)
                except Exception:
                    pass
            elif ev_name in ("FSDJump", "Location"):
                self.prune_expired_events(prof)
                arr_sys = str(raw_event.get("StarSystem") or "").strip()
                arr_addr = raw_event.get("SystemAddress")
                self._arrival_system_key = (
                    str(arr_addr) if isinstance(arr_addr, int) and arr_addr > 0 else arr_sys.lower()
                )
                if str(raw_event.get("BodyType") or "").strip().lower() == "star" or ev_name == "FSDJump":
                    self._arrival_body_name = str(raw_event.get("Body") or "").strip()
                    raw_bid = raw_event.get("BodyID")
                    self._arrival_body_id = int(raw_bid) if isinstance(raw_bid, int) else None
                else:
                    self._arrival_body_name = ""
                    self._arrival_body_id = None
                if ev_name == "FSDJump" and self.underworld is not None:
                    try:
                        adv = self.underworld.handle_live_event(ev_name, raw_event)
                        if adv and adv.get("advanced") and adv.get("next_system"):
                            self._copy_system_to_clipboard(adv["next_system"], self.game_manager)
                    except Exception as exc:
                        logger.debug("[ED_EXT] underworld handle_live_event FSDJump error: %s", exc)
            elif ev_name == "Docked":
                if self.underworld is not None:
                    try:
                        adv = self.underworld.handle_live_event(ev_name, raw_event)
                        if adv and adv.get("advanced") and adv.get("next_system"):
                            self._copy_system_to_clipboard(adv["next_system"], self.game_manager)
                    except Exception as exc:
                        logger.debug("[ED_EXT] underworld handle_live_event Docked error: %s", exc)
            elif ev_name == "ReceiveText" and is_manifest_scan_hail(raw_event):
                synth_ev = {
                    "event": "ManifestScanDetected",
                    "timestamp": str(raw_event.get("timestamp") or ""),
                    "from": str(raw_event.get("From_Localised") or raw_event.get("From") or "").strip(),
                    "from_raw": str(raw_event.get("From") or "").strip(),
                    "message": str(raw_event.get("Message") or "").strip(),
                    "message_localised": str(raw_event.get("Message_Localised") or "").strip(),
                }
                self._emit_synthetic_event(game_id, "ManifestScanDetected", synth_ev, state_snapshot)
            elif ev_name == "Scan":
                scan_sys = str(raw_event.get("StarSystem") or (state_snapshot or {}).get("star_system") or "").strip()
                scan_addr = raw_event.get("SystemAddress")
                sys_key = str(scan_addr) if isinstance(scan_addr, int) and scan_addr > 0 else scan_sys.lower()
                same_arrival = bool(sys_key and sys_key == self._arrival_system_key)
                arr_body = self._arrival_body_name if same_arrival else ""
                arr_bid = self._arrival_body_id if same_arrival else None
                if (
                    sys_key
                    and sys_key not in self._announced_undiscovered_systems
                    and is_undiscovered_primary_star_scan(raw_event, arrival_body=arr_body, arrival_body_id=arr_bid)
                ):
                    self._announced_undiscovered_systems.add(sys_key)
                    if len(self._announced_undiscovered_systems) > 256:
                        self._announced_undiscovered_systems.pop()
                    synth_ev = {
                        "event": "UndiscoveredSystemDetected",
                        "timestamp": str(raw_event.get("timestamp") or ""),
                        "star_system": scan_sys or str(raw_event.get("BodyName") or "").strip(),
                        "StarSystem": scan_sys or str(raw_event.get("BodyName") or "").strip(),
                        "SystemAddress": scan_addr,
                        "star_class": str(raw_event.get("StarType") or "").strip(),
                        "StarType": str(raw_event.get("StarType") or "").strip(),
                        "body_name": str(raw_event.get("BodyName") or "").strip(),
                        "BodyName": str(raw_event.get("BodyName") or "").strip(),
                        "BodyID": raw_event.get("BodyID"),
                        "WasDiscovered": False,
                        "WasMapped": bool(raw_event.get("WasMapped", False)),
                    }
                    self._emit_synthetic_event(game_id, "UndiscoveredSystemDetected", synth_ev, state_snapshot)

        if ev_name in ("Loadout", "Cargo", "LoadGame"):
            try:
                self._compute_live_jump_ranges(
                    game_id,
                    state_snapshot if isinstance(state_snapshot, dict) else {},
                    game_manager=self.game_manager,
                )
            except Exception as e:
                logger.debug("[ED_EXT] _compute_live_jump_ranges on %s error: %s", ev_name, e)

        is_hyperspace_start = (
            ev_name == "StartJump"
            and isinstance(raw_event, dict)
            and str(raw_event.get("JumpType") or "").strip().lower() == "hyperspace"
        )
        if ev_name in ("Docked", "FSDJump", "SupercruiseEntry", "UnderAttack", "Touchdown", "Disembark") or is_hyperspace_start:
            self._auto_tab_seq += 1
            self._last_auto_tab_event = {
                "seq": self._auto_tab_seq,
                "event": ev_name,
                "ts": time.time(),
            }

        self._precache_system_intel_from_event(ev_name, raw_event, state_snapshot)

    def _precache_system_intel_from_event(
        self,
        ev_name: str,
        raw_event: Any,
        state_snapshot: Dict[str, Any],
    ) -> None:
        """Preemptively fetches EDSM/Spansh system intel when plotting or targeting a jump."""
        try:
            from .system_intel import get_ed_system_intel_manager
            intel_mgr = get_ed_system_intel_manager()
        except Exception:
            return
        raw = raw_event if isinstance(raw_event, dict) else {}

        def _safe_addr(val: Any) -> Optional[int]:
            try:
                num = int(val)
                return num if num > 0 else None
            except (TypeError, ValueError):
                return None

        if ev_name == "FSDTarget":
            target_sys = str(raw.get("Name") or "").strip()
            if target_sys:
                intel_mgr.precache_system(target_sys, system_address=_safe_addr(raw.get("SystemAddress")), adapter_state=state_snapshot)
        elif ev_name == "StartJump":
            if str(raw.get("JumpType") or "").strip().lower() == "hyperspace":
                target_sys = str(raw.get("StarSystem") or "").strip()
                if target_sys:
                    intel_mgr.precache_system(target_sys, system_address=_safe_addr(raw.get("SystemAddress")), adapter_state=state_snapshot)
        elif ev_name in ("NavRoute", "RoutePlotted"):
            dest_sys = str(raw.get("destination_system") or (state_snapshot or {}).get("route_destination") or "").strip()
            if dest_sys:
                intel_mgr.precache_system(dest_sys, adapter_state=state_snapshot)
            try:
                nav_path = os.path.expandvars(
                    os.path.join("%USERPROFILE%", "Saved Games", "Frontier Developments", "Elite Dangerous", "NavRoute.json")
                )
                if os.path.isfile(nav_path):
                    with open(nav_path, "r", encoding="utf-8", errors="replace") as fh:
                        nav_data = json.load(fh)
                    route = nav_data.get("Route") if isinstance(nav_data, dict) else None
                    if isinstance(route, list) and len(route) >= 2 and isinstance(route[1], dict):
                        hop_sys = str(route[1].get("StarSystem") or "").strip()
                        if hop_sys:
                            intel_mgr.precache_system(
                                hop_sys,
                                system_address=_safe_addr(route[1].get("SystemAddress")),
                                adapter_state=state_snapshot,
                            )
            except Exception as exc:
                logger.debug("[ED_EXT] NavRoute.json next-hop precache error: %s", exc)
        elif ev_name in ("FSDJump", "Location", "CarrierJump"):
            cur_sys = str(raw.get("StarSystem") or "").strip()
            if cur_sys:
                intel_mgr.precache_system(cur_sys, system_address=_safe_addr(raw.get("SystemAddress")), adapter_state=state_snapshot)

    def _get_profile_extras(self, game_id: str, game_manager: Any = None) -> Dict[str, Any]:
        gm = game_manager or self.game_manager
        now = time.monotonic()
        cached = self._profile_extras_cache.get(game_id)
        if isinstance(cached, dict) and (now - float(cached.get("ts") or 0.0)) < 15.0:
            base = dict(cached.get("data") or {})
        else:
            carrier_data: Optional[Dict[str, Any]] = None
            stored_modules: List[Dict[str, Any]] = []
            rep_data: Optional[Dict[str, float]] = None
            try:
                if gm is not None and hasattr(gm, "_get_module_local_profile_cfg"):
                    prof = gm.get_profile(game_id) if hasattr(gm, "get_profile") else None
                    lp_cfg = gm._get_module_local_profile_cfg(game_id, profile=prof)
                    if isinstance(lp_cfg, dict):
                        from core.local_profile_index import get_local_profile_index
                        events = get_local_profile_index()._ensure_indexed(game_id, lp_cfg)
                        if isinstance(events, dict):
                            if isinstance(events.get("CarrierStats"), dict):
                                c_loc = events.get("CarrierLocation") if isinstance(events.get("CarrierLocation"), dict) else {}
                                c_sys = str(c_loc.get("StarSystem") or self._live_carrier_system or "").strip()
                                carrier_data = _format_carrier_stats_payload(events["CarrierStats"], current_system=c_sys)
                            if isinstance(events.get("Reputation"), dict):
                                rep_data = _format_reputation_payload(events["Reputation"])
                            sm_ev = events.get("StoredModules")
                            if isinstance(sm_ev, dict):
                                stored_modules = _format_stored_modules_payload(sm_ev)
                                if stored_modules:
                                    _save_stored_modules_cache(stored_modules, self._stored_modules_cache_path)
            except Exception as e:
                logger.debug("[ED_EXT] _get_profile_extras error: %s", e)

            if not stored_modules:
                stored_modules = _load_stored_modules_cache(self._stored_modules_cache_path)

            base = {
                "ed_carrier": carrier_data,
                "ed_stored_modules": stored_modules,
                "ed_reputation": rep_data,
            }
            self._profile_extras_cache[game_id] = {"ts": now, "data": dict(base)}

        if self._live_carrier_stats is not None:
            base["ed_carrier"] = dict(self._live_carrier_stats)
        elif isinstance(base.get("ed_carrier"), dict) and self._live_carrier_system:
            base["ed_carrier"] = {**base["ed_carrier"], "current_system": self._live_carrier_system}
        if self._live_reputation is not None:
            base["ed_reputation"] = dict(self._live_reputation)
        if self._live_stored_modules is not None:
            base["ed_stored_modules"] = list(self._live_stored_modules)
        return base

    def _build_shopping_list_payload(self, game_manager: Any = None) -> Dict[str, Any]:
        gm = game_manager or self.game_manager
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        items = indexer.list_shopping_list_items() if indexer is not None else []
        diff = self.shopping_manager.compute_shopping_diff(items)
        return {"success": True, **diff}

    def _compute_material_trades_payload(self, shopping_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        mats = shopping_payload.get("materials") if isinstance(shopping_payload, dict) else None
        if not isinstance(mats, list) or not mats:
            return None
        missing_map: Dict[str, int] = {}
        reserved_map: Dict[str, int] = {}
        for row in mats:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if resolve_horizons_material(name) is None:
                continue
            need = int(row.get("need") or 0)
            miss = int(row.get("missing") or 0)
            if need > 0:
                reserved_map[name] = reserved_map.get(name, 0) + need
            if miss > 0:
                missing_map[name] = missing_map.get(name, 0) + miss
        if not missing_map:
            return None
        inv = self.shopping_manager.get_inventory_snapshot()
        return optimize_material_trades(missing_map, inv, reserved_map)

    def _get_active_loadout_modules(self, game_id: str, game_manager: Any = None) -> List[Dict[str, Any]]:
        if self._live_loadout_modules:
            return list(self._live_loadout_modules)
        gm = game_manager or self.game_manager
        try:
            if gm is not None and hasattr(gm, "_get_module_local_profile_cfg"):
                prof = gm.get_profile(game_id) if hasattr(gm, "get_profile") else None
                lp_cfg = gm._get_module_local_profile_cfg(game_id, profile=prof)
                if isinstance(lp_cfg, dict):
                    from core.local_profile_index import get_local_profile_index
                    events = get_local_profile_index()._ensure_indexed(game_id, lp_cfg)
                    lo = events.get("Loadout") if isinstance(events, dict) else None
                    if isinstance(lo, dict) and isinstance(lo.get("Modules"), list):
                        return list(lo["Modules"])
        except Exception:
            pass
        return []

    def _get_active_loadout_event(self, game_id: str, game_manager: Any = None) -> Optional[Dict[str, Any]]:
        if isinstance(self._live_loadout_event, dict) and self._live_loadout_event:
            return dict(self._live_loadout_event)
        gm = game_manager or self.game_manager
        try:
            if gm is not None and hasattr(gm, "_get_module_local_profile_cfg"):
                prof = gm.get_profile(game_id) if hasattr(gm, "get_profile") else None
                lp_cfg = gm._get_module_local_profile_cfg(game_id, profile=prof)
                if isinstance(lp_cfg, dict):
                    from core.local_profile_index import get_local_profile_index
                    events = get_local_profile_index()._ensure_indexed(game_id, lp_cfg)
                    lo = events.get("Loadout") if isinstance(events, dict) else None
                    if isinstance(lo, dict) and lo:
                        return dict(lo)
        except Exception:
            pass
        return None

    def _compute_live_jump_ranges(
        self,
        game_id: str,
        telemetry: Optional[Dict[str, Any]],
        game_manager: Any = None,
    ) -> Dict[str, Any]:
        tel = telemetry if isinstance(telemetry, dict) else {}
        lo = self._get_active_loadout_event(game_id, game_manager=game_manager) or {}
        lo_fuel = lo.get("FuelCapacity") if isinstance(lo.get("FuelCapacity"), dict) else {}

        def _fval(val: Any, default: float = 0.0) -> float:
            try:
                return float(val) if val is not None else default
            except (TypeError, ValueError):
                return default

        max_jr = _fval(tel.get("max_jump_range"), _fval(lo.get("MaxJumpRange"), 0.0))
        u_mass = _fval(tel.get("unladen_mass"), _fval(lo.get("UnladenMass"), 0.0))
        f_main = _fval(tel.get("fuel_capacity"), _fval(lo_fuel.get("Main"), 0.0))
        f_res = _fval(tel.get("fuel_reserve_capacity"), _fval(lo_fuel.get("Reserve"), 0.0))
        cargo_cap = int(_fval(tel.get("cargo_capacity"), _fval(lo.get("CargoCapacity"), 0.0)))
        cargo_cnt = _fval(tel.get("cargo_count"), 0.0)
        modules = lo.get("Modules") if isinstance(lo.get("Modules"), list) else self._get_active_loadout_modules(game_id, game_manager=game_manager)

        specs = (
            extract_fsd_loadout_specs(modules)
            if modules
            else {"fsd_booster_bonus": 0.0, "fsd_max_fuel": 0.0, "fsd_optimal_mass": 0.0, "fsd_fuel_power": 2.5, "has_mkii_fsd": False}
        )
        ranges = compute_ship_jump_ranges(
            max_jump_range=max_jr,
            unladen_mass=u_mass,
            fuel_capacity_main=f_main,
            fuel_capacity_reserve=f_res,
            cargo_capacity=cargo_cap,
            cargo_count=cargo_cnt,
            fsd_booster_bonus=specs["fsd_booster_bonus"],
            fsd_max_fuel=specs["fsd_max_fuel"],
        )
        out = {
            **ranges,
            "unladen_mass": u_mass,
            "fuel_capacity": f_main,
            "fuel_reserve_capacity": f_res,
            "cargo_capacity": cargo_cap,
            "cargo_count": cargo_cnt,
            "fsd_booster_bonus": specs["fsd_booster_bonus"],
            "fsd_max_fuel": specs["fsd_max_fuel"],
            "fsd_optimal_mass": specs.get("fsd_optimal_mass", 0.0),
            "fsd_fuel_power": specs.get("fsd_fuel_power", 2.5),
            "has_mkii_fsd": bool(specs.get("has_mkii_fsd")),
        }
        if tel.get("fuel_level") is not None:
            try:
                fl = float(tel["fuel_level"])
                if fl >= 0:
                    out["fuel_level"] = fl
            except (TypeError, ValueError):
                pass
        if "fsd_supercharged" in tel or "is_supercharged" in tel:
            out["is_supercharged"] = bool(tel.get("is_supercharged") or tel.get("fsd_supercharged"))
        if out.get("laden_jump_range", 0.0) > 0 and game_manager is not None:
            try:
                adapter = getattr(game_manager, "active_telemetry_adapter", None) or getattr(game_manager, "ed_watcher", None)
                if adapter is not None and hasattr(adapter, "update_derived_fields"):
                    adapter.update_derived_fields({
                        "current_jump_range": out["current_jump_range"],
                        "laden_jump_range": out["laden_jump_range"],
                    })
            except Exception:
                pass
        return out

    @staticmethod
    def _sanitize_llm_jump_range(
        plotter: Any,
        raw_jump_range: Any,
        prefer_laden: bool = True,
    ) -> Optional[float]:
        """Prevents LLM tool calls from overriding computed laden/current range with unladen Max Jump."""
        if raw_jump_range is None:
            return None
        try:
            val = float(raw_jump_range)
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return None
        tel = getattr(plotter, "telemetry", None) if plotter is not None else None
        if not isinstance(tel, dict):
            return val
        if prefer_laden:
            target_jr = float(tel.get("laden_jump_range") or tel.get("current_jump_range") or 0.0)
        else:
            target_jr = float(tel.get("current_jump_range") or tel.get("laden_jump_range") or 0.0)
        unladen_max = float(tel.get("max_jump_range") or 0.0)
        if target_jr > 0 and unladen_max > target_jr + 0.05 and val > target_jr + 0.05:
            if prefer_laden:
                logger.info(
                    "[ED_EXT] Ignoring LLM jump_range=%.2f LY above computed laden range %.2f LY (unladen max %.2f LY).",
                    val,
                    target_jr,
                    unladen_max,
                )
                return None
            if abs(val - unladen_max) <= 0.25 or abs(val - round(unladen_max, 1)) <= 0.25:
                logger.info(
                    "[ED_EXT] Ignoring LLM jump_range=%.2f LY matching unladen max %.2f LY (current %.2f LY).",
                    val,
                    unladen_max,
                    target_jr,
                )
                return None
        return val

    _CARRIER_CALLSIGN_RE = re.compile(r"^[A-Za-z0-9]{3}-[A-Za-z0-9]{3}$")

    @classmethod
    def _has_carrier_poi_or_config(
        cls,
        prof: Optional[Dict[str, Any]],
        extras: Optional[Dict[str, Any]],
        plotter: Any = None,
    ) -> bool:
        """Returns True if the profile tracks/owns a Fleet Carrier or has a plotted carrier route."""
        if isinstance(extras, dict) and isinstance(extras.get("ed_carrier"), dict) and bool(extras["ed_carrier"]):
            return True
        if isinstance(prof, dict):
            if str(prof.get("fleet_carrier_identifier") or "").strip() or str(prof.get("squadron_carrier_identifier") or "").strip():
                return True
            known_pois = prof.get("known_pois")
            if isinstance(known_pois, dict):
                for pkey, pval in known_pois.items():
                    if "carrier" in str(pkey or "").lower():
                        return True
                    if isinstance(pval, dict):
                        blob = " ".join(
                            str(pval.get(k) or "")
                            for k in ("id", "name", "type", "category")
                        ).lower()
                        aliases = " ".join(str(a or "") for a in (pval.get("aliases") or [])).lower()
                        if "carrier" in blob or "carrier" in aliases:
                            return True
                        cs = str(pval.get("callsign") or "").strip()
                        if cs and cls._CARRIER_CALLSIGN_RE.match(cs):
                            return True
        if plotter is not None and hasattr(plotter, "get_snapshot"):
            try:
                snap = plotter.get_snapshot()
                c_route = (snap.get("routes") or {}).get("carrier") if isinstance(snap, dict) else None
                if isinstance(c_route, dict) and c_route.get("hops"):
                    return True
            except Exception:
                pass
        return False

    @classmethod
    def _resolve_carrier_poi_info(
        cls,
        prof: Optional[Dict[str, Any]],
        extras: Optional[Dict[str, Any]],
    ) -> Dict[str, str]:
        """Returns carrier metadata {name, callsign, system} from live CarrierStats or stored known_pois."""
        name = ""
        callsign = ""
        system = ""
        ed_car = extras.get("ed_carrier") if isinstance(extras, dict) and isinstance(extras.get("ed_carrier"), dict) else {}
        if ed_car:
            name = str(ed_car.get("name") or "").strip()
            callsign = str(ed_car.get("callsign") or "").strip()
            system = str(ed_car.get("current_system") or "").strip()
        if isinstance(prof, dict):
            known_pois = prof.get("known_pois") if isinstance(prof.get("known_pois"), dict) else {}
            fc_poi = known_pois.get("fleet_carrier") if isinstance(known_pois.get("fleet_carrier"), dict) else None
            if fc_poi is None:
                for pkey, pval in known_pois.items():
                    if not isinstance(pval, dict):
                        continue
                    blob = f"{pkey} {pval.get('name', '')} {pval.get('type', '')}".lower()
                    cs = str(pval.get("callsign") or "").strip()
                    if "carrier" in blob or (cs and cls._CARRIER_CALLSIGN_RE.match(cs)):
                        fc_poi = pval
                        break
            if isinstance(fc_poi, dict):
                if not name:
                    name = str(fc_poi.get("name") or "").strip()
                if not callsign:
                    callsign = str(fc_poi.get("callsign") or "").strip()
                if not system:
                    system = str(fc_poi.get("system") or "").strip()
            ident = str(prof.get("fleet_carrier_identifier") or "").strip()
            if ident and not name:
                name = ident
        return {"name": name, "callsign": callsign, "system": system}

    @classmethod
    def _build_known_pois_list(cls, prof: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
        """Builds a compact sorted POI list [{id, name, system, callsign}] for UI datalists."""
        if not isinstance(prof, dict):
            return []
        known_pois = prof.get("known_pois")
        if not isinstance(known_pois, dict):
            return []
        items: List[Tuple[Tuple[int, str], Dict[str, str]]] = []
        for pkey, pval in known_pois.items():
            if not isinstance(pval, dict):
                continue
            sys_name = str(pval.get("system") or "").strip()
            if not sys_name:
                continue
            pname = str(pval.get("name") or pkey).strip()
            cs = str(pval.get("callsign") or "").strip()
            src = str(pval.get("source") or "").strip().lower()
            pid = str(pval.get("id") or pkey).strip()
            if pid == "fleet_carrier" or "carrier" in pid.lower() or (cs and cls._CARRIER_CALLSIGN_RE.match(cs)):
                tier = 0
            elif src in ("telemetry", "user"):
                tier = 1
            elif pid in ("colonia", "sagittarius_a"):
                tier = 2
            else:
                tier = 3
            items.append((
                (tier, pname.lower()),
                {"id": pid, "name": pname, "system": sys_name, "callsign": cs},
            ))
        items.sort(key=lambda pair: pair[0])
        return [pair[1] for pair in items]

    @classmethod
    def _resolve_poi_system_name(
        cls,
        raw_input: Any,
        prof: Optional[Dict[str, Any]],
        extras: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Resolves a POI name/callsign/alias (e.g. 'My Carrier', 'Lone Wolf', 'Colonia') to its stored star system."""
        clean = str(raw_input or "").strip()
        if not clean:
            return ""
        low = clean.lower()
        carrier_info = cls._resolve_carrier_poi_info(prof, extras)
        if low in ("carrier", "fleet carrier", "my carrier", "my fleet carrier", "our carrier", "our fleet carrier"):
            if carrier_info.get("system"):
                return carrier_info["system"]
        if carrier_info.get("name") and low == carrier_info["name"].lower() and carrier_info.get("system"):
            return carrier_info["system"]
        if carrier_info.get("callsign") and low == carrier_info["callsign"].lower() and carrier_info.get("system"):
            return carrier_info["system"]

        if isinstance(prof, dict) and isinstance(prof.get("known_pois"), dict):
            for pkey, pval in prof["known_pois"].items():
                if not isinstance(pval, dict):
                    continue
                sys_name = str(pval.get("system") or "").strip()
                if not sys_name:
                    continue
                pname = str(pval.get("name") or "").strip()
                cs = str(pval.get("callsign") or "").strip()
                pid = str(pval.get("id") or pkey).strip()
                candidates = [pid.lower(), str(pkey).lower(), pname.lower(), cs.lower()]
                if pname and cs:
                    candidates.append(f"{pname} ({cs})".lower())
                for a in (pval.get("aliases") or []):
                    if a:
                        candidates.append(str(a).strip().lower())
                if low in candidates:
                    return sys_name
        return clean

    @staticmethod
    def _resolve_active_ed_profile(gm: Any, game_id: str = "") -> Tuple[str, Optional[Dict[str, Any]]]:
        if gm is None or not hasattr(gm, "get_profile"):
            return (game_id or "elite_dangerous"), None
        candidates = []
        if game_id:
            candidates.append(game_id)
        try:
            active_id = gm.get_active_profile_id() if hasattr(gm, "get_active_profile_id") else None
            if active_id:
                candidates.append(str(active_id))
        except Exception:
            pass
        candidates.extend(["elite_dangerous_64", "elite_dangerous"])
        seen = set()
        for gid in candidates:
            if not gid or gid in seen:
                continue
            seen.add(gid)
            try:
                prof = gm.get_profile(gid)
            except Exception:
                prof = None
            if isinstance(prof, dict):
                return gid, prof
        return (game_id or "elite_dangerous"), None

    def _read_user_nav_route(
        self,
        current_system: str = "",
        nav_route_path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Reads Elite Dangerous's NavRoute.json and returns structured hop progress + distances."""
        nav_path = nav_route_path or os.path.expandvars(
            os.path.join("%USERPROFILE%", "Saved Games", "Frontier Developments", "Elite Dangerous", "NavRoute.json")
        )
        if not nav_path or not os.path.isfile(nav_path):
            return None
        try:
            if nav_route_path is None:
                mtime = os.path.getmtime(nav_path)
                if self._nav_route_cache_raw is not None and mtime == self._nav_route_cache_mtime:
                    raw_route = self._nav_route_cache_raw
                else:
                    with open(nav_path, "r", encoding="utf-8", errors="replace") as fh:
                        data = json.load(fh)
                    raw_route = data.get("Route") if isinstance(data, dict) else None
                    if isinstance(raw_route, list):
                        self._nav_route_cache_raw = raw_route
                        self._nav_route_cache_mtime = mtime
                    else:
                        self._nav_route_cache_raw = None
                        self._nav_route_cache_mtime = mtime
                        return None
            else:
                with open(nav_path, "r", encoding="utf-8", errors="replace") as fh:
                    data = json.load(fh)
                raw_route = data.get("Route") if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("[ED_EXT] NavRoute.json read error: %s", exc)
            return None

        if not isinstance(raw_route, list) or len(raw_route) < 2:
            return None

        valid_entries = [r for r in raw_route if isinstance(r, dict) and str(r.get("StarSystem") or "").strip()]
        if len(valid_entries) < 2:
            return None

        start_sys = str(valid_entries[0].get("StarSystem") or "").strip()
        dest_sys = str(valid_entries[-1].get("StarSystem") or "").strip()

        hops: List[Dict[str, Any]] = []
        for idx in range(1, len(valid_entries)):
            prev_e = valid_entries[idx - 1]
            cur_e = valid_entries[idx]
            sys_name = str(cur_e.get("StarSystem") or "").strip()
            star_class = str(cur_e.get("StarClass") or "").strip()
            scoopable = bool(star_class) and star_class[0].upper() in ("K", "G", "B", "F", "O", "A", "M")
            p0 = prev_e.get("StarPos")
            p1 = cur_e.get("StarPos")
            dist_ly: Optional[float] = None
            if (
                isinstance(p0, (list, tuple))
                and isinstance(p1, (list, tuple))
                and len(p0) == 3
                and len(p1) == 3
            ):
                try:
                    dist_ly = round(
                        math.dist([float(p0[0]), float(p0[1]), float(p0[2])], [float(p1[0]), float(p1[1]), float(p1[2])]),
                        2,
                    )
                except (TypeError, ValueError):
                    dist_ly = None
            hops.append({
                "system": sys_name,
                "system_address": cur_e.get("SystemAddress"),
                "star_class": star_class,
                "scoopable": scoopable,
                "distance_ly": dist_ly,
                "remaining_ly": 0.0,
            })

        # Compute remaining LY after each hop
        running_rem = 0.0
        for idx in range(len(hops) - 1, -1, -1):
            hops[idx]["remaining_ly"] = round(running_rem, 1)
            if hops[idx]["distance_ly"] is not None:
                running_rem += float(hops[idx]["distance_ly"])

        cur_low = str(current_system or "").strip().lower()
        cur_idx = 0
        if cur_low:
            for r_idx, r_entry in enumerate(valid_entries):
                if str(r_entry.get("StarSystem") or "").strip().lower() == cur_low:
                    cur_idx = r_idx
                    break

        total_rem_ly = sum(
            float(h["distance_ly"])
            for h in hops[cur_idx:]
            if h.get("distance_ly") is not None
        )

        return {
            "route_type": "user",
            "start_system": start_sys,
            "destination_system": dest_sys,
            "total_jumps": len(hops),
            "remaining_jumps": max(0, len(hops) - cur_idx),
            "remaining_ly": round(total_rem_ly, 1),
            "current_hop_index": cur_idx,
            "hops": hops,
        }

    def enrich_panel_telemetry(
        self,
        game_id: str,
        telemetry: Dict[str, Any],
        game_manager: Any = None,
    ) -> Optional[Dict[str, Any]]:
        gm = game_manager or self.game_manager
        prof = gm.get_profile(game_id) if gm is not None else None
        if not self.matches_game(game_id, prof):
            return None
        try:
            lp = telemetry.get("local_profile_panels") if isinstance(telemetry, dict) else None
            if isinstance(lp, dict) and isinstance(lp.get("materials"), list):
                self.shopping_manager.seed_from_profile_lines(lp.get("materials"))
        except Exception:
            pass

        cargo_cap = telemetry.get("cargo_capacity") if isinstance(telemetry, dict) else None
        if (cargo_cap is None or float(cargo_cap or 0) <= 0) and self.plotter is not None:
            try:
                p_snap = self.plotter.get_snapshot()
                p_tel = p_snap.get("telemetry") if isinstance(p_snap, dict) else None
                if isinstance(p_tel, dict) and p_tel.get("cargo_capacity"):
                    cargo_cap = p_tel.get("cargo_capacity")
            except Exception:
                pass

        if isinstance(telemetry, dict) and isinstance(telemetry.get("construction_projects"), list):
            for proj in telemetry["construction_projects"]:
                if isinstance(proj, dict):
                    proj["ship_loads_remaining"] = compute_construction_ship_loads(
                        proj.get("remaining_total"),
                        cargo_cap,
                    )

        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        unsold_data = (
            indexer.get_unsold_data()
            if (indexer is not None and hasattr(indexer, "get_unsold_data"))
            else {
                "unsold_exobio_cr": 0,
                "unsold_exobio_count": 0,
                "unsold_carto_cr": 0,
                "unsold_carto_bodies": 0,
                "unsold_total_cr": 0,
            }
        )
        auto_tab_prefs = {
            "desktop": (indexer.get_meta_value("ui_auto_tab_desktop", "0") == "1")
            if (indexer is not None and hasattr(indexer, "get_meta_value"))
            else False,
            "phone": (indexer.get_meta_value("ui_auto_tab_phone", "0") == "1")
            if (indexer is not None and hasattr(indexer, "get_meta_value"))
            else False,
        }

        extras = self._get_profile_extras(game_id, gm)
        active_sample = (
            self.callouts.get_active_exobiology_sample()
            if (self.callouts is not None and hasattr(self.callouts, "get_active_exobiology_sample"))
            else None
        )
        ed_surface_nav = self.surface_nav.build_snapshot(
            telemetry=telemetry if isinstance(telemetry, dict) else None,
            active_sample=active_sample,
        )
        shopping_payload = self._build_shopping_list_payload(gm)
        ed_material_trades = self._compute_material_trades_payload(shopping_payload)
        ed_massacre_stacks = self._ensure_massacre_tracker(gm).build_snapshot()
        ed_active_missions = self._ensure_mission_tracker(gm).build_snapshot()
        cur_sys = str(telemetry.get("star_system") or "").strip() if isinstance(telemetry, dict) else ""
        user_nav_route = self._read_user_nav_route(current_system=cur_sys)
        has_carrier_poi = self._has_carrier_poi_or_config(prof, extras, plotter=self.plotter)
        carrier_poi = self._resolve_carrier_poi_info(prof, extras)
        known_pois_list = self._build_known_pois_list(prof)
        events_summary = self.get_active_events_summary(prof)
        jr_info = self._compute_live_jump_ranges(
            game_id,
            telemetry if isinstance(telemetry, dict) else None,
            game_manager=gm,
        )
        if self.plotter is not None:
            try:
                plotter_sync: Dict[str, Any] = dict(jr_info) if jr_info.get("max_jump_range", 0.0) > 0 else {}
                if carrier_poi.get("system"):
                    plotter_sync["carrier_poi_system"] = carrier_poi["system"]
                if carrier_poi.get("name"):
                    plotter_sync["carrier_poi_name"] = carrier_poi["name"]
                if known_pois_list:
                    plotter_sync["known_pois"] = known_pois_list
                if plotter_sync:
                    self.plotter.sync_telemetry_from_state(plotter_sync)
            except Exception:
                pass
        try:
            self.bgs_powerplay.refresh_community_goals(force=False, async_fetch=True)
        except Exception:
            pass
        out: Dict[str, Any] = {
            "bgs_powerplay": self.bgs_powerplay.get_state_snapshot(),
            "shopping_list": shopping_payload,
            "ed_material_trades": ed_material_trades,
            "ed_massacre_stacks": ed_massacre_stacks,
            "ed_active_missions": ed_active_missions,
            "unsold_data": unsold_data,
            "ed_surface_nav": ed_surface_nav,
            "user_nav_route": user_nav_route,
            "has_carrier_poi": has_carrier_poi,
            "carrier_poi": carrier_poi,
            "known_pois": known_pois_list,
            "active_community_goals": list(self._community_goals.values()),
            "active_events_summary": events_summary,
            "auto_tab_event": dict(self._last_auto_tab_event) if self._last_auto_tab_event else None,
            "auto_tab_prefs": auto_tab_prefs,
            "active_smuggling_run": self.underworld.get_active_run() if self.underworld is not None else None,
            **extras,
        }
        if jr_info.get("max_jump_range", 0.0) > 0:
            out["current_jump_range"] = jr_info["current_jump_range"]
            out["laden_jump_range"] = jr_info["laden_jump_range"]
            if not isinstance(telemetry, dict) or not telemetry.get("max_jump_range"):
                out["max_jump_range"] = jr_info["max_jump_range"]
        if cargo_cap and (not isinstance(telemetry, dict) or not telemetry.get("cargo_capacity")):
            out["cargo_capacity"] = cargo_cap

        tel_dict = telemetry if isinstance(telemetry, dict) else {}
        cap_keys = (
            "has_scan_neutraliser",
            "has_manifest_scan_neutraliser",
            "has_heatsink",
            "has_shield_cell",
            "has_chaff",
            "has_fighter_bay",
            "has_ecm",
        )
        if any(tel_dict.get(k) is None for k in cap_keys):
            mod_caps = self._read_modules_info_capabilities(game_manager=gm)
            for ck, cv in mod_caps.items():
                if tel_dict.get(ck) is None and ck not in out:
                    out[ck] = bool(cv)
        return out

    def get_data_sandbox_config(
        self,
        game_id: str,
        profile: Optional[Dict[str, Any]] = None,
        game_manager: Any = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.matches_game(game_id, profile):
            return None
        gm = game_manager or self.game_manager
        telemetry_dir = self._resolve_journal_dir(gm) or ""
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        db_path = getattr(indexer, "db_path", None) if indexer is not None else None
        data_dir = os.path.dirname(os.path.abspath(db_path)) if isinstance(db_path, str) and db_path.strip() else ""
        if not data_dir:
            from core.paths import user_data_path
            cand = user_data_path("data", "elite_dangerous")
            if os.path.isdir(cand):
                data_dir = os.path.abspath(cand)
        read_roots = [p for p in (telemetry_dir, data_dir) if p]
        return {
            "allowed_hosts": ["spansh.co.uk", "www.edsm.net", "edsm.net", "inara.cz", "edastro.com"],
            "telemetry_dir": telemetry_dir,
            "data_dir": data_dir,
            "read_roots": read_roots,
        }

    def normalize_intel_query(
        self,
        query: str,
        category: str,
        intel_endpoints: Optional[Dict[str, Any]] = None,
        telemetry: Optional[Dict[str, Any]] = None,
        profile: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, str]:
        q_clean = str(query or "").strip()
        cat_norm = str(category or "market").strip().lower()
        eps = intel_endpoints if isinstance(intel_endpoints, dict) else {}
        if cat_norm == "market" and "shopping_list" in eps and (
            "," in q_clean
            or q_clean.lower() in ("", "project", "projects", "construction", "remaining", "shopping list", "project resources")
        ):
            return q_clean, "shopping_list"
        return q_clean, cat_norm

    def get_system_prompt_hint(
        self,
        game_id: str,
        profile: Optional[Dict[str, Any]] = None,
    ) -> str:
        if not self.matches_game(game_id, profile):
            return ""
        return (
            "6. ELITE DANGEROUS BRIDGE, BOOKMARKS, SHOPPING LIST & BGS TOOLS:\n"
            "   - For saving, listing, deleting, or plotting Custom Bookmarks (Mining, Exobiology, Farming, Trade, Scenic, "
            "Settlements, Stations, General), ALWAYS call `manage_commander_bookmarks` (not `remember_game_poi`) — omit "
            "`system_name` on save to auto-capture the Commander's live star system and docked/landed settlement or station.\n"
            "   - To pin, remove, clear, or check missing materials on the Engineering Shopping List (e.g., pinning G5 FSD "
            "Increased Range), ALWAYS call `manage_engineering_shopping_list`.\n"
            "   - For live Powerplay 2.0 pledge/rank/merits/system stance, BGS faction influences, active conflicts, or BGS "
            "tick countdown, call `get_bgs_powerplay_status`.\n"
            "   - For planetary Lat/Long waypoints, call `manage_surface_waypoint`.\n"
            "   - For Neutron Superhighway, Cargo Vector trade routes (both A↔B trade loops and multi-hop trade runs), or Xeno-Survey exobiology routes, call `plot_neutron_route`, `plot_cargo_vector`, or `plot_xeno_survey` (they automatically use live ship/system telemetry and populate the Plotter tab & next-hop clipboard; omit `jump_range` unless the Commander explicitly states a custom jump range number). Use `clear_plotter_route` to remove/clear an active or named plotter route.\n"
            "   - **20,000 LY Galaxy Map Cap Rule:** Elite's in-game Galaxy Map router (`search_and_route_destination`) cannot plot courses longer than 20,000 LY. Whenever the Commander asks to plot a course to a system, Engineer, station, or POI more than 20,000 LY from their current location (e.g. Bubble <-> Colonia / Sagittarius A* / Beagle Point), use `plot_neutron_route` (Neutron Superhighway) instead of `search_and_route_destination`, and tell the Commander you plotted a Neutron Superhighway due to Elite's 20,000 LY in-game Galaxy Map limit.\n"
            "   - For Fleet Carrier Tritium routing or Cartography Run (formerly Road to Riches) exploration plotting (with optional `max_results` stops 1–100 and `max_ls`), call `plot_carrier_route` or `plot_road_to_riches`.\n"
            "   - For active plotter status (including an active Shadow Run in the plotter/HUD), copying the next hop, skipping/advancing a hop, or toggling Cargo Vector `loop`/`multi_hop` mode, call `manage_active_route`.\n"
            "   - For star system bodies/stations/biomes/exobiology worth-scanning questions or nearest Horizons Material Traders, call `query_system_intel`. **Direct System Intel Rule:** `query_system_intel` already merges EDSM, Spansh (EDDN), local Journal scans, and local exobiology species/payout predictions (`bio_summary` and per-body `bio_value_estimate`) — answer directly from its results; do NOT run `execute_game_data_script` to re-query Spansh for the same system or web-search exobiology payouts.\n"
            "   - For Piracy/Underworld overview, Criminal systems (`criminal_systems`), Lawful Black Markets (`black_markets`), Record Cleaners (`record_cleaners`), Smuggling Runs (`corridors` / `start_corridor`), Shadow Runs (`shadow_run` / `start_shadow_run`), and active run control (`run_status` / `advance_run` / `continue_shadow_run` / `clear_run`), call `query_underworld`.\n"
            "   - For active Massacre mission stack counts, lowest-faction Grab Next hints, or stack payout/Cr-per-hour, call `get_massacre_stack_status`.\n"
            "   - For Horizons Material Trader swaps/downgrades needed to cover Engineering Shopping List shortfalls, call `get_material_trader_plan`.\n"
            "   - For Frontier Codex lifetime totals, Pilot's Federation/Navy ranks, monthly session summaries, visited systems, docked stations, encountered/destroyed NPCs, ships, or exobiology scans, call "
            "`query_commander_history`.\n"
            "   - Docking accuracy rule: ONLY mention a 'mail slot' / enclosed docking corridor for Large Starports "
            "(Coriolis, Orbis, Ocellus, Bernal, Dodecahedron) and Asteroid Bases — NEVER for Settlements, Planetary Ports, "
            "Outposts, Fleet Carriers, Squadron Carriers, or Megaships."
        )

    def register_tools(self, dispatcher: Any, game_manager: Any, engine: Any = None) -> List[str]:
        if dispatcher is None or not hasattr(dispatcher, "register"):
            return []

        ext = self

        @dispatcher.register(
            name="query_commander_history",
            description=(
                "Queries the Commander's persistent Elite Dangerous SQLite journal history for lifetime totals, "
                "visited star systems, docked stations, encountered or destroyed NPCs, ship records, or exobiology scans."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query_type": {
                        "type": "string",
                        "enum": [
                            "summary",
                            "codex",
                            "lifetime",
                            "ranks",
                            "monthly",
                            "system",
                            "station",
                            "npc",
                            "ship",
                            "top_systems",
                            "top_stations",
                            "top_npcs",
                            "exobiology",
                            "unsold",
                        ],
                        "description": "Type of history query to execute.",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional system, station, NPC pilot, ship, or species name to look up.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Optional max rows for top_* queries (default 5, max 10).",
                    },
                },
                "required": ["query_type"],
            },
        )
        def query_commander_history(
            query_type: str,
            target: Optional[str] = None,
            limit: int = 5,
        ) -> Dict[str, Any]:
            indexer = ext.journal_indexer or getattr(game_manager, "ed_journal_indexer", None)
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            if str(query_type or "").strip().lower() == "summary" and hasattr(indexer, "catch_up"):
                try:
                    indexer.catch_up()
                except Exception as exc:
                    logger.debug("[ED_EXT] History summary catch_up error: %s", exc)
            return indexer.query_history(query_type=query_type, target=target, limit=limit)

        @dispatcher.register(
            name="manage_commander_bookmarks",
            description=(
                "Saves, lists, deletes, or plots a course to the Commander's categorized Elite Dangerous "
                "Custom Bookmarks (Mining, Exobiology, Farming, Trade, Scenic, Settlements, Stations, General) in history.db."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["save", "list", "delete", "plot"],
                        "description": "Bookmark action to perform.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Bookmark name (e.g. 'Platinum Hotspot') or name to look up for plot/delete.",
                    },
                    "system_name": {
                        "type": "string",
                        "description": "Star system name (auto-filled from current location if omitted on save).",
                    },
                    "body_or_station": {
                        "type": "string",
                        "description": "Optional body, settlement, or station name (auto-filled from live telemetry if omitted).",
                    },
                    "folder": {
                        "type": "string",
                        "description": "Bookmark folder/category: Mining, Exobiology, Farming, Trade, Scenic, Settlements, Stations, or General.",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Optional notes for this bookmark.",
                    },
                    "bookmark_id": {
                        "type": "integer",
                        "description": "Optional bookmark ID for updating or deleting.",
                    },
                    "search": {
                        "type": "string",
                        "description": "Optional search filter when listing bookmarks.",
                    },
                },
                "required": ["action"],
            },
        )
        def manage_commander_bookmarks(
            action: str,
            name: Optional[str] = None,
            system_name: Optional[str] = None,
            body_or_station: Optional[str] = None,
            folder: Optional[str] = None,
            notes: Optional[str] = None,
            bookmark_id: Optional[int] = None,
            search: Optional[str] = None,
        ) -> Dict[str, Any]:
            act = str(action or "").strip().lower()
            bridge_map = {
                "save": "save_bookmark",
                "list": "list_bookmarks",
                "delete": "delete_bookmark",
                "plot": "plot_bookmark",
            }
            mapped = bridge_map.get(act)
            if not mapped:
                return {"success": False, "error": f"Unsupported bookmark action '{action}'."}
            payload: Dict[str, Any] = {}
            if name is not None:
                payload["name"] = name
            if system_name is not None:
                payload["system_name"] = system_name
            elif act == "save":
                payload["use_current_location"] = True
            if body_or_station is not None:
                payload["body_or_station"] = body_or_station
            if folder is not None:
                payload["folder"] = folder
            if notes is not None:
                payload["notes"] = notes
            if bookmark_id is not None:
                payload["bookmark_id"] = bookmark_id
            if search is not None:
                payload["search"] = search
            res = ext.handle_bridge_action(mapped, payload, game_manager=game_manager, engine=engine)
            return res if isinstance(res, dict) else {"success": False, "error": "Bookmark action unavailable."}

        @dispatcher.register(
            name="manage_engineering_shopping_list",
            description=(
                "Manages the Commander's Elite Dangerous Engineering Shopping List: summarize pinned blueprints, "
                "list missing materials against live inventory, add a blueprint (e.g. Grade 5 Increased Range FSD), "
                "remove an item, or clear the list."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["summary", "missing", "add", "remove", "clear"],
                        "description": "Shopping list operation to perform.",
                    },
                    "module_name": {
                        "type": "string",
                        "description": "Module name (e.g. 'Frame Shift Drive', 'Thrusters', 'Power Plant').",
                    },
                    "blueprint_name": {
                        "type": "string",
                        "description": "Blueprint name (e.g. 'Increased Range', 'Dirty', 'Charge Enhanced').",
                    },
                    "grade_from": {
                        "type": "integer",
                        "description": "Starting grade (1-5, default 1).",
                    },
                    "grade_to": {
                        "type": "integer",
                        "description": "Target grade (1-5, default 5).",
                    },
                    "experimental_effect": {
                        "type": "string",
                        "description": "Optional experimental effect (e.g. 'Mass Manager', 'Drag Drives').",
                    },
                    "engineer_name": {
                        "type": "string",
                        "description": "Optional engineer name.",
                    },
                    "category": {
                        "type": "string",
                        "enum": ["ship", "suit", "weapon"],
                        "description": "Blueprint category (default 'ship').",
                    },
                    "item_id": {
                        "type": "integer",
                        "description": "Item ID when removing a pinned blueprint.",
                    },
                },
                "required": ["action"],
            },
        )
        def manage_engineering_shopping_list(
            action: str,
            module_name: Optional[str] = None,
            blueprint_name: Optional[str] = None,
            grade_from: int = 1,
            grade_to: int = 5,
            experimental_effect: Optional[str] = None,
            engineer_name: Optional[str] = None,
            category: str = "ship",
            item_id: Optional[int] = None,
        ) -> Dict[str, Any]:
            act = str(action or "").strip().lower()
            if act in ("summary", "missing"):
                res = ext.handle_bridge_action("get_shopping_list", {}, game_manager=game_manager, engine=engine) or {}
                if act == "missing" and isinstance(res, dict):
                    mats = [m for m in (res.get("materials") or []) if not m.get("fulfilled")]
                    return {
                        "success": bool(res.get("success", True)),
                        "pinned_count": len(res.get("items") or []),
                        "missing_materials": mats,
                        "summary": res.get("summary") or {},
                    }
                return res
            if act == "add":
                res = ext.handle_bridge_action(
                    "add_shopping_list_item",
                    {
                        "module_name": module_name or "",
                        "blueprint_name": blueprint_name or "",
                        "grade_from": grade_from,
                        "grade_to": grade_to,
                        "experimental_effect": experimental_effect or "",
                        "engineer_name": engineer_name or "",
                        "category": category or "ship",
                    },
                    game_manager=game_manager,
                    engine=engine,
                )
                return res if isinstance(res, dict) else {"success": False, "error": "Failed adding item."}
            if act == "remove":
                res = ext.handle_bridge_action(
                    "remove_shopping_list_item",
                    {"item_id": item_id},
                    game_manager=game_manager,
                    engine=engine,
                )
                return res if isinstance(res, dict) else {"success": False, "error": "Failed removing item."}
            if act == "clear":
                res = ext.handle_bridge_action("clear_shopping_list", {}, game_manager=game_manager, engine=engine)
                return res if isinstance(res, dict) else {"success": False, "error": "Failed clearing list."}
            return {"success": False, "error": f"Unsupported shopping list action '{action}'."}

        @dispatcher.register(
            name="get_bgs_powerplay_status",
            description=(
                "Returns the Commander's live Powerplay 2.0 status (pledge, rank, merits, system stance) "
                "and current system BGS minor factions, influences, active conflicts, and daily tick countdown."
            ),
            parameters={"type": "object", "properties": {}},
        )
        def get_bgs_powerplay_status() -> Dict[str, Any]:
            return {"success": True, **ext.bgs_powerplay.get_state_snapshot()}

        @dispatcher.register(
            name="manage_surface_waypoint",
            description=(
                "Sets, clears, or inspects a planetary surface Lat/Long waypoint for bearing, distance, "
                "and heading guidance on the Surface Nav & Exobiology Radar."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["set", "clear", "status"],
                        "description": "Waypoint action to perform.",
                    },
                    "latitude": {
                        "type": "number",
                        "description": "Target planetary latitude (-90 to 90).",
                    },
                    "longitude": {
                        "type": "number",
                        "description": "Target planetary longitude (-180 to 180).",
                    },
                    "label": {
                        "type": "string",
                        "description": "Optional label for the surface waypoint.",
                    },
                },
                "required": ["action"],
            },
        )
        def manage_surface_waypoint(
            action: str,
            latitude: Optional[float] = None,
            longitude: Optional[float] = None,
            label: str = "",
        ) -> Dict[str, Any]:
            act = str(action or "status").strip().lower()
            if act == "set":
                return ext.handle_bridge_action(
                    "set_surface_waypoint",
                    {"lat": latitude, "lon": longitude, "label": label},
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Failed setting surface waypoint."}
            if act == "clear":
                return ext.handle_bridge_action(
                    "clear_surface_waypoint",
                    {},
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Failed clearing surface waypoint."}
            if act == "status":
                active_sample = (
                    ext.callouts.get_active_exobiology_sample()
                    if (ext.callouts is not None and hasattr(ext.callouts, "get_active_exobiology_sample"))
                    else None
                )
                return {"success": True, "ed_surface_nav": ext.surface_nav.build_snapshot(active_sample=active_sample)}
            return {"success": False, "error": f"Unsupported surface waypoint action '{action}'."}

        @dispatcher.register(
            name="plot_carrier_route",
            description=(
                "Plots a Fleet Carrier route via Spansh with Tritium fuel calculations and refuel markers, "
                "and copies the next carrier jump to the clipboard."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "destination": {"type": "string", "description": "Destination star system."},
                    "source": {"type": "string", "description": "Optional starting star system."},
                    "capacity_used": {"type": "integer", "description": "Carrier cargo/services used capacity in tonnes (default 1000)."},
                    "tritium_fuel": {"type": "integer", "description": "Starting Tritium fuel in carrier tank (default 1000)."},
                    "calculate_starting_fuel": {"type": "boolean", "description": "Whether Spansh calculates optimal starting fuel (default true)."},
                },
                "required": ["destination"],
            },
        )
        def plot_carrier_route(
            destination: str,
            source: Optional[str] = None,
            capacity_used: int = 1000,
            tritium_fuel: int = 1000,
            calculate_starting_fuel: bool = True,
        ) -> Dict[str, Any]:
            return ext.handle_bridge_action(
                "plot_spansh_route",
                {
                    "route_type": "carrier",
                    "destination": destination,
                    "source": source,
                    "capacity_used": capacity_used,
                    "tritium_fuel": tritium_fuel,
                    "calculate_starting_fuel": calculate_starting_fuel,
                },
                game_manager=game_manager,
                engine=engine,
            ) or {"success": False, "error": "Fleet Carrier route plotter unavailable."}

        @dispatcher.register(
            name="plot_road_to_riches",
            description=(
                "Plots a high-value Cartography Run (formerly Road to Riches) exploration route via Spansh "
                "(point-to-point or local loop) and copies the first system to the clipboard."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Optional starting star system (defaults to current system)."},
                    "destination": {"type": "string", "description": "Optional destination system (omit for loop mode)."},
                    "jump_range": {"type": "number", "description": "Optional custom jump range override in LY. OMIT unless the Commander explicitly specifies a custom jump range number — omitting uses the ship's exact computed flyable jump range (never pass Unladen/Max Jump from telemetry)."},
                    "radius": {"type": "integer", "description": "Search radius in LY (default 25)."},
                    "max_results": {"type": "integer", "description": "Number of stops/systems to include (1–100, default 25)."},
                    "min_value": {"type": "integer", "description": "Minimum body scan/map value in Cr (default 500000)."},
                    "use_mapping_value": {"type": "boolean", "description": "Use DSS mapping values (default true)."},
                    "max_ls": {"type": "integer", "description": "Max arrival distance in LS (default 5000)."},
                },
            },
        )
        def plot_road_to_riches(
            source: Optional[str] = None,
            destination: Optional[str] = None,
            jump_range: Optional[float] = None,
            radius: int = 25,
            max_results: int = 25,
            min_value: int = 500000,
            use_mapping_value: bool = True,
            max_ls: int = 5000,
        ) -> Dict[str, Any]:
            sanitized_jr = jump_range
            if jump_range is not None:
                try:
                    plotter = ext.plotter or (getattr(game_manager, "ed_plotter", None) if game_manager is not None else None)
                    adapter = getattr(game_manager, "active_telemetry_adapter", None) or getattr(game_manager, "ed_watcher", None) if game_manager is not None else None
                    live_tel = adapter.get_state() if (adapter is not None and hasattr(adapter, "get_state")) else {}
                    if plotter is not None and isinstance(live_tel, dict):
                        plotter.sync_telemetry_from_state(live_tel)
                        gid_cur = str(getattr(adapter, "game_id", "") or "elite_dangerous")
                        jr_info = ext._compute_live_jump_ranges(gid_cur, live_tel, game_manager=game_manager)
                        if jr_info.get("max_jump_range", 0.0) > 0:
                            plotter.sync_telemetry_from_state(jr_info)
                    sanitized_jr = ext._sanitize_llm_jump_range(plotter, jump_range, prefer_laden=False)
                except Exception:
                    sanitized_jr = jump_range
            return ext.handle_bridge_action(
                "plot_spansh_route",
                {
                    "route_type": "riches",
                    "source": source,
                    "destination": destination,
                    "jump_range": sanitized_jr,
                    "radius": radius,
                    "max_results": max_results,
                    "min_value": min_value,
                    "use_mapping_value": use_mapping_value,
                    "max_ls": max_ls,
                },
                game_manager=game_manager,
                engine=engine,
            ) or {"success": False, "error": "Road to Riches plotter unavailable."}

        @dispatcher.register(
            name="get_massacre_stack_status",
            description=(
                "Returns active pirate Massacre mission stacks: true minimum kills remaining under parallel attribution, "
                "overlap multiplier, which issuing faction to grab missions from next ('Grab Next'), payout totals, and session Cr/hour."
            ),
            parameters={
                "type": "object",
                "properties": {},
            },
        )
        def get_massacre_stack_status() -> Dict[str, Any]:
            snap = ext._ensure_massacre_tracker(game_manager).build_snapshot()
            return {"success": True, **snap}

        @dispatcher.register(
            name="get_active_missions",
            description=(
                "Returns all currently active in-game missions (combat, haulage, courier, passenger, Odyssey on-foot, "
                "mining, salvage, exploration) with destinations, rewards, deadlines, and progress."
            ),
            parameters={
                "type": "object",
                "properties": {},
            },
        )
        def get_active_missions() -> Dict[str, Any]:
            snap = ext._ensure_mission_tracker(game_manager).build_snapshot()
            return {"success": True, **snap}

        @dispatcher.register(
            name="get_material_trader_plan",
            description=(
                "Computes reserve-safe Horizons Material Trader swap/downgrade steps (Raw, Manufactured, Encoded) "
                "using surplus stock to cover missing materials in the Engineering Shopping List."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "trader_type": {
                        "type": "string",
                        "enum": ["all", "raw", "manufactured", "encoded"],
                        "description": "Optional Material Trader filter (default 'all').",
                    },
                },
            },
        )
        def get_material_trader_plan(trader_type: str = "all") -> Dict[str, Any]:
            t_clean = str(trader_type or "all").strip().lower()
            shop = ext._build_shopping_list_payload(game_manager)
            plan = ext._compute_material_trades_payload(shop)
            if plan is None:
                return {
                    "success": True,
                    "trader_type": t_clean,
                    "trades": [],
                    "by_trader": {"raw": [], "manufactured": [], "encoded": []},
                    "still_missing": {},
                    "fully_resolvable": True,
                    "total_trades": 0,
                    "message": "No missing Horizons materials on the active Engineering Shopping List.",
                }
            if t_clean in ("raw", "manufactured", "encoded"):
                filtered_trades = list(plan["by_trader"].get(t_clean) or [])
                return {
                    "success": True,
                    "trader_type": t_clean,
                    "trades": filtered_trades,
                    "by_trader": {t_clean: filtered_trades},
                    "still_missing": plan.get("still_missing") or {},
                    "fully_resolvable": bool(plan.get("fully_resolvable")),
                    "total_trades": len(filtered_trades),
                }
            return {"success": True, "trader_type": "all", **plan}

        @dispatcher.register(
            name="query_underworld",
            description=(
                "Full Elite Dangerous 4.5.0.0 Piracy & Underworld suite: live contraband/stock overview (`overview`), "
                "Criminal systems (`criminal_systems`), Lawful Black Markets (`black_markets`), Record Cleaners (`record_cleaners`), "
                "Smuggling Runs (`corridors`, `start_corridor`), multi-hop Shadow Runs (`shadow_run`, `start_shadow_run`), "
                "and active run controls (`run_status`, `advance_run`, `continue_shadow_run`, `clear_run`)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": [
                            "overview",
                            "criminal_systems",
                            "black_markets",
                            "record_cleaners",
                            "corridors",
                            "start_corridor",
                            "shadow_run",
                            "start_shadow_run",
                            "run_status",
                            "advance_run",
                            "continue_shadow_run",
                            "clear_run",
                        ],
                        "description": "Underworld query or run-control mode.",
                    },
                    "reference_system": {
                        "type": "string",
                        "description": "Optional anchor star system (defaults to live system).",
                    },
                    "radius_ly": {
                        "type": "number",
                        "description": "Search radius in LY (default 60; 80 for record_cleaners).",
                    },
                    "min_pad": {
                        "type": "string",
                        "enum": ["S", "M", "L"],
                        "description": "Minimum landing pad size override (defaults to active ship pad).",
                    },
                    "security_filter": {
                        "type": "string",
                        "enum": ["all", "high", "medium", "low"],
                        "description": "For criminal_systems: security tier filter (default 'all').",
                    },
                    "high_criminal_only": {
                        "type": "boolean",
                        "description": "For record_cleaners: only return High Criminal cleaners that clear Pilots' Fed Bounties (PFBs).",
                    },
                    "verified_only": {
                        "type": "boolean",
                        "description": "For black_markets: only return stations updated since 4.5.0.0.",
                    },
                    "copy_top_target": {
                        "type": "boolean",
                        "description": "If true on criminal_systems/black_markets/record_cleaners, copy the top matching system to clipboard.",
                    },
                    "max_source_ly": {
                        "type": "number",
                        "description": "For corridors/start_corridor: max buy-station radius in LY (default 40).",
                    },
                    "max_drop_ly": {
                        "type": "number",
                        "description": "For corridors/start_corridor: max sell-station leg distance in LY (default 45).",
                    },
                    "jump_range_ly": {
                        "type": "number",
                        "description": "Ship jump range override in LY.",
                    },
                    "cargo_capacity": {
                        "type": "integer",
                        "description": "Ship cargo capacity override in tons.",
                    },
                    "corridor_index": {
                        "type": "integer",
                        "description": "For start_corridor: 0-based index of planned corridor to start (default 0).",
                    },
                    "hops": {
                        "type": "integer",
                        "description": "For shadow_run / start_shadow_run: number of Buy->Sell hops (2–20, default 5).",
                    },
                    "max_leg_ly": {
                        "type": "number",
                        "description": "For shadow_run / start_shadow_run: max leg distance in LY (default 45).",
                    },
                    "delta": {
                        "type": "integer",
                        "description": "For advance_run: leg step increment (+1 next stop, -1 previous stop; default 1).",
                    },
                    "extra_hops": {
                        "type": "integer",
                        "description": "For continue_shadow_run: number of fresh non-repeating hops to append (2–20, default 5).",
                    },
                },
                "required": ["mode"],
            },
        )
        def query_underworld(
            mode: str,
            reference_system: str = "",
            radius_ly: Optional[float] = None,
            min_pad: str = "",
            security_filter: str = "all",
            high_criminal_only: bool = False,
            verified_only: bool = False,
            copy_top_target: bool = False,
            max_source_ly: Optional[float] = None,
            max_drop_ly: Optional[float] = None,
            jump_range_ly: Optional[float] = None,
            cargo_capacity: Optional[int] = None,
            corridor_index: int = 0,
            hops: int = 5,
            max_leg_ly: float = 45.0,
            delta: int = 1,
            extra_hops: int = 5,
        ) -> Dict[str, Any]:
            m = str(mode or "record_cleaners").strip().lower()
            ref_arg = str(reference_system or "").strip()

            def _maybe_copy_top(res_dict: Dict[str, Any], list_key: str, sys_keys: tuple) -> Dict[str, Any]:
                if not copy_top_target or not isinstance(res_dict, dict):
                    return res_dict
                items = res_dict.get(list_key) or []
                top_sys = ""
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    for k in sys_keys:
                        cand = str(items[0].get(k) or "").strip()
                        if cand:
                            top_sys = cand
                            break
                copied = ext._copy_system_to_clipboard(top_sys, game_manager) if top_sys else False
                return {**res_dict, "copied_system": top_sys, "clipboard_copied": copied}

            if m == "overview":
                return ext.handle_bridge_action(
                    "piracy_get_overview",
                    {"reference_system": ref_arg},
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Underworld overview unavailable."}

            if m == "criminal_systems":
                res = ext.handle_bridge_action(
                    "piracy_find_criminal_systems",
                    {
                        "reference_system": ref_arg,
                        "radius_ly": float(radius_ly or 60.0),
                        "security_filter": str(security_filter or "all").strip().lower(),
                    },
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Criminal systems lookup unavailable."}
                return _maybe_copy_top(res, "systems", ("name", "system", "system_name"))

            if m == "black_markets":
                res = ext.handle_bridge_action(
                    "piracy_find_black_markets",
                    {
                        "reference_system": ref_arg,
                        "radius_ly": float(radius_ly or 60.0),
                        "min_pad": str(min_pad or "").strip().upper(),
                        "verified_only": bool(verified_only),
                    },
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Black market lookup unavailable."}
                return _maybe_copy_top(res, "stations", ("system", "system_name", "name"))

            if m == "record_cleaners":
                res = ext.handle_bridge_action(
                    "piracy_find_record_cleaners",
                    {
                        "reference_system": ref_arg,
                        "radius_ly": max(60.0, float(radius_ly or 80.0)),
                        "min_pad": str(min_pad or "").strip().upper(),
                        "high_criminal_only": bool(high_criminal_only),
                    },
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Record cleaner lookup unavailable."}
                return _maybe_copy_top(res, "stations", ("system", "system_name", "name"))

            if m in ("corridors", "start_corridor"):
                plan_res = ext.handle_bridge_action(
                    "piracy_plan_smuggling_corridor",
                    {
                        "reference_system": ref_arg,
                        "min_pad": str(min_pad or "").strip().upper(),
                        "max_source_ly": float(max_source_ly or 40.0),
                        "max_drop_ly": float(max_drop_ly or 45.0),
                        "jump_range_ly": jump_range_ly,
                        "cargo_capacity": cargo_capacity,
                    },
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Smuggling corridor planner unavailable."}
                if m == "corridors":
                    return plan_res
                corridors = plan_res.get("corridors") or []
                if not corridors:
                    return {**plan_res, "started": False, "error": plan_res.get("error") or "No smuggling corridors found to start."}
                idx = max(0, min(len(corridors) - 1, int(corridor_index or 0)))
                selected = corridors[idx]
                start_res = ext.handle_bridge_action(
                    "piracy_start_run",
                    {"reference_system": ref_arg, "run": selected},
                    game_manager=game_manager,
                    engine=engine,
                ) or {}
                return {
                    **plan_res,
                    "selected_corridor": selected,
                    "started": bool(start_res.get("success")),
                    "active_smuggling_run": start_res.get("active_smuggling_run"),
                    "target_system": start_res.get("target_system") or start_res.get("copied_system") or "",
                    "clipboard_copied": bool(start_res.get("clipboard_copied")),
                }

            if m in ("shadow_run", "start_shadow_run"):
                plan_res = ext.handle_bridge_action(
                    "piracy_plan_shadow_run",
                    {
                        "reference_system": ref_arg,
                        "hops": max(2, min(20, int(hops or 5))),
                        "max_leg_ly": float(max_leg_ly or 45.0),
                        "min_pad": str(min_pad or "").strip().upper(),
                        "jump_range_ly": jump_range_ly,
                        "cargo_capacity": cargo_capacity,
                    },
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Shadow Run planner unavailable."}
                if m == "start_shadow_run" and plan_res.get("success"):
                    start_res = ext.handle_bridge_action(
                        "piracy_start_run",
                        {"reference_system": ref_arg, "run": plan_res},
                        game_manager=game_manager,
                        engine=engine,
                    ) or {}
                    return {
                        **plan_res,
                        "started": bool(start_res.get("success")),
                        "active_smuggling_run": start_res.get("active_smuggling_run"),
                        "target_system": start_res.get("target_system") or start_res.get("copied_system") or "",
                        "clipboard_copied": bool(start_res.get("clipboard_copied")),
                    }
                return plan_res

            if m == "run_status":
                uw = ext._ensure_underworld(game_manager)
                active = uw.get_active_run()
                if not active:
                    return {"success": True, "active": False, "active_smuggling_run": None, "message": "No active smuggling or Shadow Run."}
                cur_leg = active.get("current_leg") or {}
                return {
                    "success": True,
                    "active": True,
                    "run_id": active.get("run_id"),
                    "mode": active.get("mode"),
                    "current_stop_index": active.get("current_leg_index"),
                    "total_stops": active.get("total_legs"),
                    "current_stop": cur_leg,
                    "estimated_profit": active.get("estimated_profit"),
                    "active_smuggling_run": active,
                }

            if m == "advance_run":
                return ext.handle_bridge_action(
                    "piracy_advance_run",
                    {"delta": int(delta if delta is not None else 1)},
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Failed to advance active run."}

            if m == "continue_shadow_run":
                return ext.handle_bridge_action(
                    "piracy_continue_shadow_run",
                    {"reference_system": ref_arg, "extra_hops": max(2, min(20, int(extra_hops or 5)))},
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Failed to extend active Shadow Run."}

            if m == "clear_run":
                return ext.handle_bridge_action(
                    "piracy_clear_run",
                    {},
                    game_manager=game_manager,
                    engine=engine,
                ) or {"success": False, "error": "Failed to clear active run."}

            return {"success": False, "error": f"Unknown query_underworld mode '{mode}'."}

        @dispatcher.register(
            name="query_system_intel",
            description=(
                "Queries Elite Dangerous star system intel (bodies, exobiology/geo signals, pre-computed exobiology "
                "species/credit payout predictions in `bio_summary` and per-body `bio_value_estimate`, orbital stations) "
                "or nearest Horizons Material Traders (Raw, Manufactured, Encoded) for a system."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query_type": {
                        "type": "string",
                        "enum": ["system_summary", "material_traders"],
                        "description": "Type of system intel query (default 'system_summary').",
                    },
                    "system_name": {
                        "type": "string",
                        "description": "Star system name (defaults to live current system).",
                    },
                },
            },
        )
        def query_system_intel(
            query_type: str = "system_summary",
            system_name: str = "",
        ) -> Dict[str, Any]:
            from .system_intel import build_system_bio_summary, get_ed_system_intel_manager
            target_sys = str(system_name or "").strip()
            loc = ext._get_live_location_fields(game_manager)
            if not target_sys:
                target_sys = str(loc.get("system_name") or "").strip()
            if not target_sys:
                return {"success": False, "error": "No target or current star system available."}
            intel_mgr = get_ed_system_intel_manager()
            qt = str(query_type or "system_summary").strip().lower()
            if qt == "material_traders":
                res = intel_mgr.build_material_traders_sync(target_sys)
                return {"success": bool(res.get("traders") is not None), "query_type": "material_traders", "system": target_sys, **(res if isinstance(res, dict) else {"result": res})}
            cached = intel_mgr.get_cached_system_intel(target_sys)
            snap = cached if isinstance(cached, dict) and cached.get("bodies") is not None else intel_mgr.build_system_intel_sync(target_sys)
            if not isinstance(snap, dict):
                return {"success": True, "query_type": "system_summary", "system": target_sys, "intel": snap}
            raw_bodies = snap.get("bodies") if isinstance(snap.get("bodies"), list) else []
            bio_summary = snap.get("bio_summary")
            if bio_summary is None and raw_bodies:
                sys_pop_val = (snap.get("system_info") or {}).get("population") if isinstance(snap.get("system_info"), dict) else None
                bio_summary = build_system_bio_summary(raw_bodies, system_population=sys_pop_val)

            # Build compact LLM-ready projection (full snapshot remains cached in intel_mgr for HUD/UI)
            live_body_low = str(loc.get("body_name") or loc.get("body") or "").strip().lower()
            high_value_subtypes = ("earth-like", "earthlike", "water world", "ammonia world")
            compact_bodies: List[Dict[str, Any]] = []
            omitted_barren = 0
            include_all_limit = len(raw_bodies) <= 15
            for b in raw_bodies:
                if not isinstance(b, dict):
                    continue
                b_name = str(b.get("name") or "").strip()
                b_subtype = str(b.get("subtype") or b.get("type") or "").strip()
                b_sub_low = b_subtype.lower()
                is_notable = (
                    include_all_limit
                    or int(b.get("bio_signals") or 0) > 0
                    or bool(b.get("bio_species"))
                    or int(b.get("geo_signals") or 0) > 0
                    or bool(b.get("terraformable"))
                    or bool(b.get("rings"))
                    or any(k in b_sub_low for k in high_value_subtypes)
                    or (live_body_low and b_name.lower() == live_body_low)
                )
                if not is_notable:
                    omitted_barren += 1
                    continue
                cb: Dict[str, Any] = {
                    k: b.get(k)
                    for k in (
                        "name", "kind", "subtype", "distance_ls", "landable",
                        "atmosphere", "temp_k", "gravity_g", "volcanism",
                        "bio_signals", "bio_species", "geo_signals",
                        "was_footfalled", "terraformable",
                    )
                    if b.get(k) not in (None, "", [], {})
                }
                raw_est = b.get("bio_value_estimate")
                if isinstance(raw_est, dict):
                    cb["bio_value_estimate"] = {
                        k: raw_est.get(k)
                        for k in (
                            "worth_scanning", "tier", "first_footfall_eligible",
                            "predicted_high_value", "max_single_base_cr",
                            "max_single_ff_cr", "summary",
                        )
                        if k in raw_est
                    }
                compact_bodies.append(cb)

            raw_stations = snap.get("stations") if isinstance(snap.get("stations"), list) else []
            compact_stations: List[Dict[str, Any]] = []
            fleet_carrier_count = 0
            for st_rec in raw_stations:
                if not isinstance(st_rec, dict):
                    continue
                st_type = str(st_rec.get("type") or "").strip()
                if "carrier" in st_type.lower():
                    fleet_carrier_count += 1
                    continue
                if len(compact_stations) < 15:
                    compact_stations.append({
                        k: st_rec.get(k)
                        for k in ("name", "type", "distance_ls", "max_pad", "economy", "body_name")
                        if st_rec.get(k) not in (None, "")
                    })

            out: Dict[str, Any] = {
                "success": True,
                "query_type": "system_summary",
                "system": target_sys,
                "star_system": snap.get("star_system") or target_sys,
                "system_info": snap.get("system_info"),
                "body_count": snap.get("body_count", len(raw_bodies)),
                "known_bodies": snap.get("known_bodies", len(raw_bodies)),
                "station_count": snap.get("station_count", len(raw_stations)),
                "settlement_count": snap.get("settlement_count", 0),
                "bio_summary": bio_summary,
                "bodies": compact_bodies,
                "omitted_barren_bodies_count": omitted_barren,
                "stations": compact_stations,
                "fleet_carrier_count": fleet_carrier_count,
                "source": snap.get("source"),
            }

            plotter = ext.plotter or (getattr(game_manager, "ed_plotter", None) if game_manager is not None else None)
            if plotter is not None and hasattr(plotter, "get_snapshot"):
                try:
                    p_snap = plotter.get_snapshot() or {}
                    xeno_route = (p_snap.get("routes") or {}).get("xeno")
                    xeno_hops = xeno_route.get("hops") if isinstance(xeno_route, dict) else None
                    if isinstance(xeno_hops, list):
                        t_sys_low = target_sys.lower()
                        in_sys = [
                            {
                                "body": h.get("body"),
                                "body_full": h.get("body_full"),
                                "distance_ls": h.get("distance_ls"),
                                "est_payout": h.get("est_payout"),
                                "targets": h.get("targets"),
                                "status": h.get("status"),
                            }
                            for h in xeno_hops
                            if isinstance(h, dict) and str(h.get("system") or "").strip().lower() == t_sys_low
                        ]
                        if in_sys:
                            out["xeno_route_targets_in_system"] = in_sys
                except Exception:
                    pass
            return out

        @dispatcher.register(
            name="manage_active_route",
            description=(
                "Inspects the active Elite Dangerous plotter route status (including Shadow Run), copies the current next hop to "
                "the clipboard (`copy_next_hop`), advances/skips to the next hop (`skip_hop`), or sets Cargo Vector mode (`set_cargo_mode`)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "copy_next_hop", "skip_hop", "set_cargo_mode"],
                        "description": "Active route action (default 'status').",
                    },
                    "route_type": {
                        "type": "string",
                        "description": "Optional route type override ('neutron', 'cargo', 'xeno', 'carrier', 'riches', 'shadow').",
                    },
                    "cargo_route_mode": {
                        "type": "string",
                        "enum": ["loop", "multi_hop"],
                        "description": "Cargo Vector mode when action is 'set_cargo_mode': 'loop' (A<->B) or 'multi_hop'.",
                    },
                },
            },
        )
        def manage_active_route(action: str = "status", route_type: str = "", cargo_route_mode: str = "") -> Dict[str, Any]:
            plotter = ext.plotter or (getattr(game_manager, "ed_plotter", None) if game_manager is not None else None)
            if plotter is None:
                return {"success": False, "error": "Plotter is not initialized."}
            act = str(action or "status").strip().lower()
            rt = str(route_type or "").strip().lower() or None
            if act == "copy_next_hop":
                return plotter.copy_next_hop(rt)
            if act == "skip_hop":
                return plotter.skip_hop(rt)
            if act == "set_cargo_mode":
                mode_val = str(cargo_route_mode or "multi_hop").strip().lower()
                res = plotter.set_cargo_route_mode(mode_val)
                ge = getattr(game_manager, "_game_engine", None)
                if res.get("success") and ge and callable(getattr(ge, "on_notify", None)):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **res})
                    except Exception:
                        pass
                return res
            snap = plotter.get_snapshot()
            active_rt = rt or snap.get("active_route_type")
            active_route = (snap.get("routes") or {}).get(active_rt) if active_rt else None
            compact_route = None
            if isinstance(active_route, dict):
                all_hops = [h for h in (active_route.get("hops") or []) if isinstance(h, dict)]
                completed_hops = sum(1 for h in all_hops if str(h.get("status") or "").lower() in ("completed", "passed"))
                remaining_hops = max(0, len(all_hops) - completed_hops)
                cur_hop = next((h for h in all_hops if str(h.get("status") or "").lower() == "current"), None)
                if cur_hop is None:
                    cur_hop = next((h for h in all_hops if str(h.get("status") or "").lower() not in ("completed", "passed")), None)
                loc = ext._get_live_location_fields(game_manager)
                live_sys_low = str(loc.get("system_name") or "").strip().lower()
                cur_sys_low = str((cur_hop or {}).get("system") or "").strip().lower()
                match_systems = {s for s in (live_sys_low, cur_sys_low) if s}
                current_system_hops = [
                    h for h in all_hops
                    if str(h.get("system") or "").strip().lower() in match_systems
                ][:12] if match_systems else []
                upcoming_hops: List[Dict[str, Any]] = []
                seen_cur = False
                for h in all_hops:
                    if cur_hop is not None and h is cur_hop:
                        seen_cur = True
                        continue
                    if (seen_cur or cur_hop is None) and str(h.get("status") or "").lower() not in ("completed", "passed"):
                        upcoming_hops.append({
                            k: h.get(k)
                            for k in ("index", "system", "body", "body_full", "distance_ls", "distance_ly", "est_payout", "targets", "status", "station")
                            if h.get(k) not in (None, "", [])
                        })
                        if len(upcoming_hops) >= 6:
                            break
                compact_route = {
                    "route_type": active_route.get("route_type") or active_rt,
                    "start_system": active_route.get("start_system"),
                    "destination_system": active_route.get("destination_system"),
                    "total_hops": active_route.get("total_hops", len(all_hops)),
                    "completed_hops": completed_hops,
                    "remaining_hops": remaining_hops,
                    "total_distance_ly": active_route.get("total_distance_ly"),
                    "remaining_ly": active_route.get("remaining_ly"),
                    "est_survey_value": active_route.get("est_survey_value"),
                    "high_payout_only": active_route.get("high_payout_only"),
                    "min_payout_cr": active_route.get("min_payout_cr"),
                    "current_hop_index": active_route.get("current_hop_index"),
                    "current_hop": cur_hop,
                    "current_system_hops": current_system_hops,
                    "upcoming_hops": upcoming_hops,
                }
            return {
                "success": True,
                "active_route_type": active_rt,
                "route": compact_route,
                "last_copied_hop": snap.get("last_copied_hop"),
            }

        def _get_synced_plotter():
            if not game_manager:
                return None, "Game manager unavailable."
            active_id = game_manager.data.get("active_profile", "")
            prof = game_manager.get_profile(active_id) if active_id else None
            if not active_id or not ext.matches_game(active_id, prof):
                return None, "Spansh plotter tools are only available when Elite Dangerous is the active game."
            plotter = getattr(game_manager, "ed_plotter", None) or ext.plotter
            if plotter is None:
                return None, "Elite Dangerous plotter is not initialized."
            adapter = getattr(game_manager, "active_telemetry_adapter", None) or getattr(game_manager, "ed_watcher", None)
            if adapter and hasattr(adapter, "get_state"):
                try:
                    live_tel = adapter.get_state()
                    plotter.sync_telemetry_from_state(live_tel)
                    if isinstance(live_tel, dict):
                        jr_info = ext._compute_live_jump_ranges(active_id, live_tel, game_manager=game_manager)
                        if jr_info.get("max_jump_range", 0.0) > 0:
                            plotter.sync_telemetry_from_state(jr_info)
                except Exception:
                    pass
            return plotter, ""

        @dispatcher.register(
            name="plot_neutron_route",
            description=(
                "Plots an Elite Dangerous Neutron Superhighway route via Spansh using your ship's live "
                "StarSystem (or StarPos Nearest fallback) and laden jump range (with a -0.5 LY safety margin) "
                "via the Rolling Galaxy Plotter for single-jump hops and automatic KGBFOAM refuel stops. "
                "Use this automatically whenever a requested destination exceeds Elite's 20,000 LY in-game Galaxy Map plotting cap."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "destination": {
                        "type": "string",
                        "description": "Destination star system name (e.g. 'Colonia', 'Sagittarius A*').",
                    },
                    "source": {
                        "type": "string",
                        "description": "Optional starting star system (auto-filled from live telemetry if omitted).",
                    },
                    "jump_range": {
                        "type": "number",
                        "description": "Optional custom jump range override in LY. OMIT unless the Commander explicitly specifies a custom jump range number — omitting uses the ship's exact computed laden jump range (never pass Unladen/Max Jump from telemetry).",
                    },
                    "efficiency": {
                        "type": "integer",
                        "description": "Routing efficiency percentage 1-100 (default 60).",
                    },
                },
                "required": ["destination"],
            },
        )
        def plot_neutron_route(
            destination: str,
            source: str = "",
            jump_range: float = 0.0,
            efficiency: int = 60,
        ) -> Dict[str, Any]:
            plotter, err = _get_synced_plotter()
            if err:
                return {"status": "error", "message": err}
            res = plotter.plot_neutron_route(
                destination=destination,
                source=source or None,
                jump_range=ext._sanitize_llm_jump_range(plotter, jump_range, prefer_laden=True),
                efficiency=int(efficiency or 60),
                set_active=True,
            )
            if not res.get("success"):
                return {"status": "error", "message": res.get("error") or "Neutron route plotting failed."}
            ge = getattr(game_manager, "_game_engine", None)
            if ge and callable(getattr(ge, "on_notify", None)) and hasattr(plotter, "get_snapshot"):
                try:
                    ge.on_notify("ed_plotter_update", {"success": True, **plotter.get_snapshot()})
                except Exception:
                    pass
            safe_cap_str = ""
            if res.get("safe_jump_range") and res.get("max_boosted_ly"):
                safe_cap_str = f", safe cap {res.get('safe_jump_range')} LY / {res.get('max_boosted_ly')} LY boosted"
            return {
                "status": "success",
                "route_type": "neutron",
                "start_system": res.get("start_system"),
                "destination_system": res.get("destination_system"),
                "safe_jump_range": res.get("safe_jump_range"),
                "max_boosted_ly": res.get("max_boosted_ly"),
                "total_hops": res.get("total_hops"),
                "total_jumps": res.get("total_jumps"),
                "remaining_ly": res.get("remaining_ly"),
                "next_hop": res.get("next_hop"),
                "clipboard_copied": res.get("clipboard_copied"),
                "message": (
                    f"Plotted Neutron Superhighway from {res.get('start_system')} to {res.get('destination_system')} "
                    f"({res.get('total_jumps')} jumps, {res.get('remaining_ly')} LY{safe_cap_str}). "
                    f"Next hop '{res.get('next_hop')}' copied to clipboard."
                ),
            }

        @dispatcher.register(
            name="plot_cargo_vector",
            description=(
                "Plots an Elite Dangerous multi-hop Cargo Vector trade route via Spansh using your ship's live "
                "location, jump range, cargo capacity, and landing pad size, populating the Plotter tab."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "max_hops": {
                        "type": "integer",
                        "description": "Maximum trade hops to plan (default 5).",
                    },
                    "source_system": {
                        "type": "string",
                        "description": "Optional starting star system (auto-filled from live telemetry if omitted).",
                    },
                    "source_station": {
                        "type": "string",
                        "description": "Optional starting station name.",
                    },
                    "facility_filter": {
                        "type": "string",
                        "description": "Optional filter: 'ports_only', 'ports_and_settlements', or 'settlements_only'.",
                    },
                    "max_ls": {
                        "type": "integer",
                        "description": "Maximum supercruise distance in Ls from star (default 5000).",
                    },
                    "starting_capital": {
                        "type": "integer",
                        "description": "Optional trading capital in Credits (auto-filled from telemetry if omitted).",
                    },
                    "jump_range": {
                        "type": "number",
                        "description": "Optional custom jump range override in LY. OMIT unless the Commander explicitly specifies a custom jump range number — omitting uses the ship's exact computed laden jump range (never pass Unladen/Max Jump from telemetry).",
                    },
                    "cargo_capacity": {
                        "type": "integer",
                        "description": "Optional cargo capacity in tonnes (auto-filled from telemetry if omitted).",
                    },
                    "allow_loop": {
                        "type": "boolean",
                        "description": "Whether to loop back to the starting system (default true).",
                    },
                    "route_mode": {
                        "type": "string",
                        "enum": ["loop", "multi_hop"],
                        "description": "Optional Cargo Vector mode: 'loop' for A<->B trade loops (default 2 hops), 'multi_hop' for multi-hop trade runs (default 5 hops).",
                    },
                },
                "required": [],
            },
        )
        def plot_cargo_vector(
            max_hops: Optional[int] = None,
            source_system: str = "",
            source_station: str = "",
            facility_filter: str = "",
            max_ls: int = 5000,
            starting_capital: int = 0,
            jump_range: float = 0.0,
            cargo_capacity: int = 0,
            allow_loop: bool = True,
            route_mode: str = "",
        ) -> Dict[str, Any]:
            plotter, err = _get_synced_plotter()
            if err:
                return {"status": "error", "message": err}
            rm_clean = str(route_mode or "").strip().lower()
            if rm_clean == "loop":
                eff_loop = True
                eff_hops = int(max_hops) if max_hops is not None else 2
                if hasattr(plotter, "set_cargo_route_mode"):
                    plotter.set_cargo_route_mode("loop")
            elif rm_clean == "multi_hop":
                eff_loop = False
                cur_ui = plotter.get_snapshot().get("ui_state") or {}
                eff_hops = int(max_hops) if max_hops is not None else max(1, min(20, int(cur_ui.get("cargo_max_hops") or 10)))
                if hasattr(plotter, "set_cargo_route_mode"):
                    plotter.set_cargo_route_mode("multi_hop")
            else:
                eff_loop = bool(allow_loop)
                cur_ui = plotter.get_snapshot().get("ui_state") or {}
                eff_hops = int(max_hops) if max_hops is not None else (2 if eff_loop else max(1, min(20, int(cur_ui.get("cargo_max_hops") or 10))))
            res = plotter.plot_cargo_vector(
                source_system=source_system or None,
                source_station=source_station or None,
                max_hops=eff_hops,
                jump_range=ext._sanitize_llm_jump_range(plotter, jump_range, prefer_laden=True),
                cargo_capacity=(int(cargo_capacity) if cargo_capacity and int(cargo_capacity) > 0 else None),
                facility_filter=facility_filter or None,
                max_ls=int(max_ls or 5000),
                starting_capital=(int(starting_capital) if starting_capital and int(starting_capital) > 0 else None),
                allow_loop=eff_loop,
                set_active=True,
            )
            if not res.get("success"):
                return {"status": "error", "message": res.get("error") or "Cargo Vector plotting failed."}
            ge = getattr(game_manager, "_game_engine", None)
            if ge and callable(getattr(ge, "on_notify", None)) and hasattr(plotter, "get_snapshot"):
                try:
                    ge.on_notify("ed_plotter_update", {"success": True, **plotter.get_snapshot()})
                except Exception:
                    pass
            return {
                "status": "success",
                "route_type": "cargo",
                "start_system": res.get("start_system"),
                "start_station": res.get("start_station"),
                "destination_system": res.get("destination_system"),
                "destination_station": res.get("destination_station"),
                "total_hops": res.get("total_hops"),
                "est_total_profit": res.get("est_total_profit"),
                "facility_filter": res.get("facility_filter"),
                "next_hop": res.get("next_hop"),
                "clipboard_copied": res.get("clipboard_copied"),
                "message": (
                    f"Plotted Cargo Vector ({res.get('total_hops')} stops, est. profit {int(res.get('est_total_profit') or 0):,} Cr). "
                    f"Next hop '{res.get('next_hop')}' copied to clipboard."
                ),
            }

        @dispatcher.register(
            name="plot_xeno_survey",
            description=(
                "Plots an Elite Dangerous Xeno-Survey (Spansh Expressway to Exomastery) biological survey route "
                "using live ship jump range and location, populating the Plotter tab."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "destination": {
                        "type": "string",
                        "description": "Optional ending star system (leave empty for an open-ended survey).",
                    },
                    "source": {
                        "type": "string",
                        "description": "Optional starting star system (auto-filled from live telemetry if omitted).",
                    },
                    "radius": {
                        "type": "number",
                        "description": "Search corridor radius in LY (default 50).",
                    },
                    "max_systems": {
                        "type": "integer",
                        "description": "Maximum number of systems to include (default 25).",
                    },
                    "jump_range": {
                        "type": "number",
                        "description": "Optional custom jump range override in LY. OMIT unless the Commander explicitly specifies a custom jump range number — omitting uses the ship's exact computed flyable jump range (never pass Unladen/Max Jump from telemetry).",
                    },
                    "high_payout_only": {
                        "type": "boolean",
                        "description": "Filter out low-value biologicals below threshold (default true).",
                    },
                    "min_payout_cr": {
                        "type": "integer",
                        "description": "Minimum payout threshold in Credits when high_payout_only is true (default 7000000).",
                    },
                    "max_ls": {
                        "type": "integer",
                        "description": "Maximum supercruise distance in Ls from star (default 5000).",
                    },
                    "allow_loop": {
                        "type": "boolean",
                        "description": "Whether to loop back to the starting system (default false).",
                    },
                },
                "required": [],
            },
        )
        def plot_xeno_survey(
            destination: str = "",
            source: str = "",
            radius: float = 50.0,
            max_systems: int = 25,
            jump_range: float = 0.0,
            high_payout_only: bool = True,
            min_payout_cr: int = 7000000,
            max_ls: int = 5000,
            allow_loop: bool = False,
        ) -> Dict[str, Any]:
            plotter, err = _get_synced_plotter()
            if err:
                return {"status": "error", "message": err}
            res = plotter.plot_xeno_survey(
                source_system=source or None,
                destination_system=destination,
                jump_range=ext._sanitize_llm_jump_range(plotter, jump_range, prefer_laden=False),
                radius=float(radius or 50.0),
                max_systems=int(max_systems or 25),
                max_ls=int(max_ls or 5000),
                high_payout_only=bool(high_payout_only),
                min_payout_cr=int(min_payout_cr or 7000000),
                allow_loop=bool(allow_loop),
                set_active=True,
            )
            if not res.get("success"):
                return {"status": "error", "message": res.get("error") or "Xeno-Survey plotting failed."}
            ge = getattr(game_manager, "_game_engine", None)
            if ge and callable(getattr(ge, "on_notify", None)) and hasattr(plotter, "get_snapshot"):
                try:
                    ge.on_notify("ed_plotter_update", {"success": True, **plotter.get_snapshot()})
                except Exception:
                    pass
            next_body = res.get("next_body")
            next_body_full = res.get("next_body_full")
            next_targets = res.get("next_targets") or []
            next_est_payout = int(res.get("next_est_payout") or 0)
            target_desc = ""
            if next_body_full:
                sp_names = ", ".join(str(t.get("species")) for t in next_targets if isinstance(t, dict) and t.get("species"))
                target_desc = f" First body: {next_body_full}" + (f" ({sp_names})." if sp_names else ".")
            return {
                "status": "success",
                "route_type": "xeno",
                "start_system": res.get("start_system"),
                "destination_system": res.get("destination_system"),
                "total_hops": res.get("total_hops"),
                "est_survey_value": res.get("est_survey_value"),
                "high_payout_only": res.get("high_payout_only"),
                "next_hop": res.get("next_hop"),
                "next_body": next_body,
                "next_body_full": next_body_full,
                "next_targets": next_targets,
                "next_est_payout": next_est_payout,
                "clipboard_copied": res.get("clipboard_copied"),
                "message": (
                    f"Plotted Xeno-Survey ({res.get('total_hops')} bio stops, est. value {int(res.get('est_survey_value') or 0):,} Cr). "
                    f"Next hop '{res.get('next_hop')}' copied to clipboard.{target_desc}"
                ),
            }

        @dispatcher.register(
            name="clear_plotter_route",
            description=(
                "Removes/clears an active or specific Elite Dangerous Plotter route "
                "(neutron, cargo, xeno, carrier, riches, shadow, or 'all')."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "route_type": {
                        "type": "string",
                        "description": "Optional route to clear: 'neutron', 'cargo', 'xeno', 'carrier', 'riches', 'shadow', 'all', or empty for the active route.",
                    },
                },
                "required": [],
            },
        )
        def clear_plotter_route(route_type: str = "") -> Dict[str, Any]:
            plotter, err = _get_synced_plotter()
            if err:
                return {"status": "error", "message": err}
            rt = str(route_type or "").strip().lower()
            if rt == "all":
                for k in ("neutron", "cargo", "xeno", "carrier", "riches", "shadow"):
                    plotter.clear_route(k)
                snap = plotter.get_snapshot()
                ge = getattr(game_manager, "_game_engine", None)
                if ge and callable(getattr(ge, "on_notify", None)):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **snap})
                    except Exception:
                        pass
                return {"status": "success", "cleared": "all", "message": "Removed all plotted routes."}

            snap_before = plotter.get_snapshot() if hasattr(plotter, "get_snapshot") else {}
            target_rt = rt or str(snap_before.get("active_route_type") or "").strip().lower()
            routes_map = snap_before.get("routes") if isinstance(snap_before.get("routes"), dict) else {}
            target_route = routes_map.get(target_rt) if target_rt else None
            if not target_rt or not (isinstance(target_route, dict) and target_route.get("hops")):
                return {"status": "error", "message": "No active route is currently loaded in the plotter."}

            res = plotter.clear_route(target_rt)
            if not res.get("success"):
                return {"status": "error", "message": res.get("error") or "Failed to clear route."}
            ge = getattr(game_manager, "_game_engine", None)
            if ge and callable(getattr(ge, "on_notify", None)):
                try:
                    ge.on_notify("ed_plotter_update", res)
                except Exception:
                    pass
            return {
                "status": "success",
                "cleared": target_rt,
                "message": f"Removed the {target_rt} route from the plotter.",
            }

        return [
            "query_commander_history",
            "manage_commander_bookmarks",
            "manage_engineering_shopping_list",
            "get_bgs_powerplay_status",
            "manage_surface_waypoint",
            "plot_carrier_route",
            "plot_road_to_riches",
            "get_massacre_stack_status",
            "get_material_trader_plan",
            "query_underworld",
            "query_system_intel",
            "manage_active_route",
            "plot_neutron_route",
            "plot_cargo_vector",
            "plot_xeno_survey",
            "clear_plotter_route",
        ]

    def _copy_system_to_clipboard(self, sys_name: str, game_manager: Any = None) -> bool:
        clean = str(sys_name or "").strip()
        if not clean:
            return False
        gm = game_manager or self.game_manager
        plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
        if plotter is not None and hasattr(plotter, "copy_system_name"):
            try:
                res = plotter.copy_system_name(clean)
                if isinstance(res, dict) and res.get("success"):
                    return True
            except Exception:
                pass
        try:
            from tools.clipboard import set_clipboard_text
            return bool(set_clipboard_text(clean))
        except Exception:
            return False

    def _plot_system_in_galaxy_map(
        self,
        sys_name: str,
        game_manager: Any = None,
        engine: Any = None,
        async_run: bool = True,
    ) -> Dict[str, Any]:
        clean = str(sys_name or "").strip()
        if not clean:
            return {"success": False, "ok": False, "status": "error", "error": "System name is required."}

        gm = game_manager or self.game_manager
        eng = engine or self.engine or (getattr(gm, "engine", None) if gm is not None else None)
        gm_data = getattr(gm, "data", None) if gm is not None else None
        active_id = (
            str((gm_data.get("active_profile") if isinstance(gm_data, dict) else "") or "").strip()
            or "elite_dangerous"
        )
        if gm is not None and hasattr(gm, "get_input_mode"):
            try:
                if gm.get_input_mode(active_id) == "spotter_only":
                    return {
                        "success": False,
                        "ok": False,
                        "status": "blocked",
                        "error": "Blocked by Spotter-Only input safety mode.",
                    }
            except Exception:
                pass

        copied = self._copy_system_to_clipboard(clean, gm)
        prof = gm.get_profile(active_id) if (gm is not None and hasattr(gm, "get_profile")) else None
        merged_map_controls: Dict[str, Any] = {}
        module_execs: List[str] = []
        try:
            from core.game_modules import get_module_for_game
            mod = get_module_for_game(active_id, profile=prof)
            if isinstance(mod, dict):
                if isinstance(mod.get("map_controls"), dict):
                    merged_map_controls.update(mod["map_controls"])
                for ex in (mod.get("executables") or []):
                    sx = str(ex or "").strip()
                    if sx and sx not in module_execs:
                        module_execs.append(sx)
        except Exception:
            pass
        if isinstance(prof, dict) and isinstance(prof.get("map_controls"), dict):
            merged_map_controls.update(prof["map_controls"])

        client = (
            (getattr(eng, "genai_client", None) or getattr(eng, "client", None))
            if eng is not None
            else None
        ) or (getattr(gm, "vision_client", None) if gm is not None else None)

        model_endpoint = "gemini-3.8-flash"
        if eng is not None and hasattr(eng, "_get_tier2_game_model"):
            try:
                model_endpoint = eng._get_tier2_game_model() or model_endpoint
            except Exception:
                pass

        tel_adapter = (
            (getattr(gm, "active_telemetry_adapter", None) or getattr(gm, "ed_watcher", None))
            if gm is not None
            else None
        )

        from core.game_nav import GameNavigator
        nav = GameNavigator(
            client=client,
            model_endpoint=model_endpoint,
            target_process=(prof or {}).get("process_name") or (prof or {}).get("display_name") or "EliteDangerous64.exe",
            map_controls=merged_map_controls or None,
            game_name=(prof or {}).get("display_name") or "Elite Dangerous",
            keybinds=(prof or {}).get("keybinds") or {},
            telemetry_adapter=tel_adapter,
        )

        focus_candidates: List[str] = []
        if isinstance(prof, dict):
            for raw_c in [
                prof.get("process_name"),
                prof.get("executable"),
                *(prof.get("executables") or []),
                prof.get("display_name"),
            ]:
                sx = str(raw_c or "").strip()
                if sx and sx not in focus_candidates:
                    focus_candidates.append(sx)
        for sx in [*module_execs, "EliteDangerous64.exe"]:
            if sx not in focus_candidates:
                focus_candidates.append(sx)

        def _do_plot() -> Dict[str, Any]:
            try:
                try:
                    import tools.os_controls as os_controls
                    for cand in focus_candidates:
                        f_res = os_controls.focus_window(cand, auto_launch=False)
                        if isinstance(f_res, dict) and f_res.get("status") in ("success", "warning"):
                            time.sleep(0.15)
                            break
                except Exception:
                    pass
                res = nav.search_and_route_destination(destination_name=clean)
                logger.info("[UNDERWORLD] Plot Course '%s' -> %s", clean, res.get("status") if isinstance(res, dict) else res)
                return res if isinstance(res, dict) else {"status": "executed"}
            except Exception as exc:
                logger.warning("[UNDERWORLD] Plot Course '%s' failed: %s", clean, exc)
                return {"status": "error", "message": str(exc)}

        if async_run:
            threading.Thread(target=_do_plot, daemon=True, name="PiracyPlotCourse").start()
            return {
                "success": True,
                "ok": True,
                "status": "executed",
                "system": clean,
                "clipboard_copied": copied,
                "ack": f"Plotting course to {clean}.",
                "message": f"Plotting course to {clean}...",
            }

        nav_res = _do_plot()
        ok = nav_res.get("status") != "error"
        return {
            "success": ok,
            "ok": ok,
            "status": nav_res.get("status") or ("executed" if ok else "error"),
            "system": clean,
            "clipboard_copied": copied,
            "nav_result": nav_res,
            "message": nav_res.get("message") or (f"Plotted course to {clean}." if ok else f"Failed plotting course to {clean}."),
        }

    def _get_live_underworld_context(
        self,
        game_manager: Any = None,
        explicit_reference_system: str = "",
    ) -> Dict[str, Any]:
        gm = game_manager or self.game_manager
        loc = self._get_live_location_fields(gm)
        adapter = getattr(gm, "active_telemetry_adapter", None) if gm is not None else None
        st: Dict[str, Any] = {}
        if adapter is not None and hasattr(adapter, "get_state"):
            try:
                raw_st = adapter.get_state()
                if isinstance(raw_st, dict):
                    st = raw_st
            except Exception:
                st = {}
        jr_info = self._compute_live_jump_ranges("elite_dangerous", st, game_manager=gm)
        pad = str(st.get("ship_pad_size") or ("L" if st.get("needs_large_pad") else "M")).strip().upper() or "M"
        if pad not in ("S", "M", "L"):
            pad = "M"
        gov_blob = f"{st.get('station_government') or ''} {st.get('government') or ''}".lower()

        live_sys = str(st.get("star_system") or loc["system_name"] or "").strip()
        if live_sys.lower() in ("unknown", "—", "none"):
            live_sys = ""
        star_pos = st.get("star_pos") if isinstance(st.get("star_pos"), list) else None

        ref_sys = ""
        ref_source = "fallback"
        if live_sys:
            ref_sys = live_sys
            ref_source = "live"
        else:
            indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
            last_vis = (
                indexer.get_last_visited_system()
                if (indexer is not None and hasattr(indexer, "get_last_visited_system"))
                else None
            )
            if isinstance(last_vis, dict) and last_vis.get("name"):
                ref_sys = str(last_vis["name"]).strip()
                ref_source = "history"
                if star_pos is None and isinstance(last_vis.get("star_pos"), list):
                    star_pos = last_vis["star_pos"]

        if not ref_sys:
            exp_clean = str(explicit_reference_system or "").strip()
            if exp_clean and exp_clean.lower() not in ("unknown", "—", "none"):
                ref_sys = exp_clean
                ref_source = "override"
        if not ref_sys:
            ref_sys = "Sol"
            ref_source = "fallback"

        return {
            "system_name": ref_sys,
            "reference_source": ref_source,
            "station_name": str(st.get("station") or "").strip(),
            "station_is_criminal": bool(st.get("docked")) and ("anarchy" in gov_blob or "criminal" in gov_blob),
            "star_pos": star_pos,
            "min_pad": pad,
            "jump_range_ly": float(jr_info.get("laden_jump_range") or jr_info.get("max_jump_range") or 50.0),
            "cargo_capacity": int(jr_info.get("cargo_capacity") or st.get("cargo_capacity") or 256),
            "cargo_count": int(jr_info.get("cargo_count") or st.get("cargo_count") or 0),
            "ship_display_name": str(st.get("ship_display_name") or st.get("ship_type") or "").strip(),
            "has_scan_neutraliser": bool(st.get("has_scan_neutraliser") or st.get("has_manifest_scan_neutraliser")),
            "docked": bool(st.get("docked")),
        }

    def _get_live_location_fields(self, game_manager: Any = None) -> Dict[str, str]:
        gm = game_manager or self.game_manager
        sys_name = ""
        body_or_stn = ""
        adapter = getattr(gm, "active_telemetry_adapter", None) if gm is not None else None
        if adapter is not None and hasattr(adapter, "get_state"):
            try:
                st = adapter.get_state() or {}
                sys_name = str(st.get("star_system") or "").strip()
                body_or_stn = str(
                    st.get("station")
                    or st.get("status_body_name")
                    or st.get("body")
                    or ""
                ).strip()
            except Exception:
                pass
        if not sys_name and self.plotter is not None:
            try:
                snap = self.plotter.get_snapshot()
                sys_name = str(snap.get("current_system") or "").strip()
            except Exception:
                pass
        return {"system_name": sys_name, "body_or_station": body_or_stn}

    def handle_bridge_action(
        self,
        action: str,
        payload: Dict[str, Any],
        game_manager: Any = None,
        engine: Any = None,
    ) -> Optional[Dict[str, Any]]:
        gm = game_manager or self.game_manager
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        data = payload if isinstance(payload, dict) else {}

        if action == "get_commander_history_stats":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            if hasattr(indexer, "catch_up"):
                try:
                    indexer.catch_up()
                except Exception as exc:
                    logger.debug("[ED_EXT] Refresh catch_up error: %s", exc)
            res = indexer.get_stats()
            if isinstance(res, dict):
                res["ext_action"] = action
            return res

        if action == "set_auto_tab_pref":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            surface = str(data.get("surface") or "desktop").strip().lower()
            if surface not in ("desktop", "phone"):
                surface = "desktop"
            enabled = bool(data.get("enabled"))
            indexer.set_meta_value(f"ui_auto_tab_{surface}", "1" if enabled else "0")
            return {"success": True, "ext_action": action, "surface": surface, "enabled": enabled}

        if action == "list_bookmarks":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            raw_folder = data.get("folder")
            norm_folder = None
            if raw_folder is not None and str(raw_folder).strip() and str(raw_folder).strip().lower() != "all":
                norm_folder = _normalize_bookmark_folder(raw_folder)
            res = indexer.list_bookmarks(
                folder=norm_folder,
                search=data.get("search"),
            )
            loc = self._get_live_location_fields(gm)
            res["current_system"] = loc["system_name"]
            res["current_body_or_station"] = loc["body_or_station"]
            res["default_folders"] = list(DEFAULT_BOOKMARK_FOLDERS)
            res["ext_action"] = action
            return res

        if action == "save_bookmark":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            loc = self._get_live_location_fields(gm)
            sys_name = str(data.get("system_name") or "").strip()
            body_or_stn = str(data.get("body_or_station") or "").strip()
            if data.get("use_current_location") or not sys_name:
                sys_name = sys_name or loc["system_name"]
                if not body_or_stn:
                    body_or_stn = loc["body_or_station"]
            bm_name = str(data.get("name") or "").strip()
            if not bm_name and body_or_stn:
                bm_name = body_or_stn
            elif not bm_name and sys_name:
                bm_name = sys_name
            res = indexer.save_bookmark(
                name=bm_name,
                system_name=sys_name,
                body_or_station=body_or_stn,
                folder=_normalize_bookmark_folder(data.get("folder")),
                notes=str(data.get("notes") or ""),
                bookmark_id=data.get("bookmark_id"),
            )
            if isinstance(res, dict):
                res["ext_action"] = action
            return res

        if action == "delete_bookmark":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            bid = data.get("bookmark_id") or data.get("id")
            if bid is None and data.get("name"):
                match = indexer.find_bookmark(str(data.get("name")))
                if match:
                    bid = match.get("id")
            if bid is None:
                return {"success": False, "ext_action": action, "error": "Bookmark ID or matching name is required."}
            res = indexer.delete_bookmark(bid)
            if isinstance(res, dict):
                res["ext_action"] = action
            return res

        if action == "plot_bookmark":
            sys_name = str(data.get("system_name") or "").strip()
            bm_rec: Optional[Dict[str, Any]] = None
            if not sys_name and indexer is not None:
                bid = data.get("bookmark_id") or data.get("id")
                if bid is not None:
                    listing = indexer.list_bookmarks()
                    for bm in (listing.get("bookmarks") or []):
                        if str(bm.get("id")) == str(bid):
                            bm_rec = bm
                            sys_name = str(bm.get("system_name") or "").strip()
                            break
                if not sys_name and data.get("name"):
                    bm_rec = indexer.find_bookmark(str(data.get("name")))
                    if bm_rec:
                        sys_name = str(bm_rec.get("system_name") or "").strip()
            if not sys_name:
                return {"success": False, "ext_action": action, "error": "No matching bookmark or system_name found to plot."}

            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is not None and hasattr(plotter, "copy_system_name"):
                copy_res = plotter.copy_system_name(sys_name)
                return {
                    "success": True,
                    "ext_action": action,
                    "system": sys_name,
                    "clipboard_copied": bool(copy_res.get("success")),
                    "bookmark": bm_rec,
                    "message": f"Copied '{sys_name}' to clipboard for Galaxy Map plotting.",
                }
            return {
                "success": True,
                "ext_action": action,
                "system": sys_name,
                "clipboard_copied": False,
                "bookmark": bm_rec,
                "message": f"Target system resolved: {sys_name}.",
            }

        if action == "get_shopping_list":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            return self._build_shopping_list_payload(gm)

        if action == "add_shopping_list_item":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            norm_item = normalize_shopping_item_input(
                module_name=str(data.get("module_name") or ""),
                blueprint_name=str(data.get("blueprint_name") or ""),
                grade_from=data.get("grade_from", 1),
                grade_to=data.get("grade_to", 5),
                experimental_effect=str(data.get("experimental_effect") or ""),
                category=str(data.get("category") or "ship"),
            )
            add_res = indexer.add_shopping_list_item(
                module_name=norm_item["module_name"],
                blueprint_name=norm_item["blueprint_name"],
                grade_from=norm_item["grade_from"],
                grade_to=norm_item["grade_to"],
                experimental_effect=norm_item["experimental_effect"],
                engineer_name=str(data.get("engineer_name") or ""),
                category=norm_item["category"],
            )
            if not add_res.get("success"):
                return add_res
            return {**self._build_shopping_list_payload(gm), "added_item": add_res.get("item")}

        if action == "remove_shopping_list_item":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            iid = data.get("item_id") if data.get("item_id") is not None else data.get("id")
            rem_res = indexer.remove_shopping_list_item(iid)
            if not rem_res.get("success"):
                return rem_res
            return {**self._build_shopping_list_payload(gm), "removed_id": rem_res.get("removed_id")}

        if action == "clear_shopping_list":
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            clr_res = indexer.clear_shopping_list()
            if not clr_res.get("success"):
                return clr_res
            return {**self._build_shopping_list_payload(gm), "cleared_count": clr_res.get("cleared_count", 0)}

        if action == "get_bgs_powerplay_state":
            return {"success": True, **self.bgs_powerplay.get_state_snapshot()}

        if action == "set_surface_waypoint":
            lat_v = data.get("lat") if data.get("lat") is not None else data.get("latitude")
            lon_v = data.get("lon") if data.get("lon") is not None else data.get("longitude")
            res = self.surface_nav.set_waypoint(lat_v, lon_v, label=str(data.get("label") or ""))
            active_sample = (
                self.callouts.get_active_exobiology_sample()
                if (self.callouts is not None and hasattr(self.callouts, "get_active_exobiology_sample"))
                else None
            )
            snap = self.surface_nav.build_snapshot(active_sample=active_sample)
            return {**res, "ext_action": action, "ed_surface_nav": snap}

        if action == "clear_surface_waypoint":
            res = self.surface_nav.clear_waypoint()
            active_sample = (
                self.callouts.get_active_exobiology_sample()
                if (self.callouts is not None and hasattr(self.callouts, "get_active_exobiology_sample"))
                else None
            )
            snap = self.surface_nav.build_snapshot(active_sample=active_sample)
            return {**res, "ext_action": action, "ed_surface_nav": snap}

        if action == "import_spansh_neutron_route":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                plotter = ElitePlotterManager()
                self.plotter = plotter
            res = plotter.import_spansh_neutron_route(
                raw_text=str(data.get("raw_text") or ""),
                filename=str(data.get("filename") or ""),
                set_active=bool(data.get("set_active", True)),
            )
            return {**res, "ext_action": action}

        if action == "plot_spansh_route":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                plotter = ElitePlotterManager()
                self.plotter = plotter
            gid_cur = ""
            try:
                adapter = getattr(gm, "active_telemetry_adapter", None) or getattr(gm, "ed_watcher", None) if gm is not None else None
                live_tel = adapter.get_state() if (adapter is not None and hasattr(adapter, "get_state")) else (plotter.get_snapshot().get("telemetry") or {})
                if isinstance(live_tel, dict):
                    plotter.sync_telemetry_from_state(live_tel)
                gid_cur = str(getattr(adapter, "game_id", "") or "")
                gid_cur, _prof_tmp = self._resolve_active_ed_profile(gm, gid_cur)
                jr_info = self._compute_live_jump_ranges(gid_cur, live_tel if isinstance(live_tel, dict) else {}, game_manager=gm)
                if jr_info.get("max_jump_range", 0.0) > 0:
                    plotter.sync_telemetry_from_state(jr_info)
            except Exception:
                pass
            gid_cur, prof_resolved = self._resolve_active_ed_profile(gm, gid_cur)
            extras_resolved = self._get_profile_extras(gid_cur, gm)
            rt = str(data.get("route_type") or "neutron").strip().lower()
            if rt == "neutron":
                n_src = self._resolve_poi_system_name(data.get("source"), prof_resolved, extras_resolved) or None
                n_dest = self._resolve_poi_system_name(data.get("destination"), prof_resolved, extras_resolved)
                res = plotter.plot_neutron_route(
                    destination=n_dest,
                    source=n_src,
                    jump_range=data.get("jump_range"),
                    efficiency=int(data.get("efficiency") or 60),
                )
            elif rt == "cargo":
                cmode = str(data.get("cargo_route_mode") or "").strip().lower()
                raw_mh = data.get("max_hops")
                cur_ui = plotter.get_snapshot().get("ui_state") or {}
                pref_mh = max(1, min(20, int(cur_ui.get("cargo_max_hops") or 10)))
                if cmode == "loop":
                    eff_loop = True
                    eff_hops = int(raw_mh) if raw_mh not in (None, "") else 2
                    if hasattr(plotter, "update_ui_prefs"):
                        plotter.update_ui_prefs({
                            "cargo_route_mode": "loop",
                            **({"cargo_facility_filter": data["facility_filter"]} if data.get("facility_filter") else {}),
                        })
                elif cmode == "multi_hop":
                    eff_loop = False
                    eff_hops = max(1, min(20, int(raw_mh) if raw_mh not in (None, "") else pref_mh))
                    if hasattr(plotter, "update_ui_prefs"):
                        plotter.update_ui_prefs({
                            "cargo_route_mode": "multi_hop",
                            "cargo_max_hops": eff_hops,
                            **({"cargo_facility_filter": data["facility_filter"]} if data.get("facility_filter") else {}),
                        })
                else:
                    eff_loop = bool(data.get("allow_loop", True))
                    eff_hops = max(1, min(20, int(raw_mh) if raw_mh not in (None, "") else (2 if eff_loop else pref_mh)))
                res = plotter.plot_cargo_vector(
                    source_system=data.get("source") or data.get("source_system"),
                    source_station=data.get("source_station"),
                    max_hops=eff_hops,
                    jump_range=data.get("jump_range"),
                    cargo_capacity=data.get("cargo_capacity"),
                    starting_capital=data.get("starting_capital"),
                    facility_filter=data.get("facility_filter"),
                    max_ls=int(data.get("max_ls") or 5000),
                    allow_loop=eff_loop,
                )
            elif rt == "xeno":
                x_rad = int(data.get("radius") or 50)
                x_hp = bool(data.get("high_payout_only", True))
                if hasattr(plotter, "update_ui_prefs"):
                    plotter.update_ui_prefs({"xeno_radius": x_rad, "xeno_high_payout_only": x_hp})
                res = plotter.plot_xeno_survey(
                    source_system=data.get("source") or data.get("source_system"),
                    destination_system=data.get("destination") or data.get("destination_system"),
                    jump_range=data.get("jump_range"),
                    radius=x_rad,
                    max_systems=int(data.get("max_systems") or 30),
                    high_payout_only=x_hp,
                    min_payout_cr=data.get("min_payout_cr"),
                    max_ls=int(data.get("max_ls") or 5000),
                    allow_loop=bool(data.get("allow_loop", True)),
                )
            elif rt == "carrier":
                fc_extras = extras_resolved.get("ed_carrier") or {}
                carrier_poi = self._resolve_carrier_poi_info(prof_resolved, extras_resolved)
                default_fuel = int(fc_extras.get("fuel_level") or 1000)
                spc = fc_extras.get("space_usage") if isinstance(fc_extras.get("space_usage"), dict) else {}
                default_cap = int(spc.get("cargo") or 0) + int(spc.get("crew") or 0) + int(spc.get("ship_packs") or 0) + int(spc.get("module_packs") or 0)
                if default_cap <= 0:
                    default_cap = 1000
                c_src = self._resolve_poi_system_name(data.get("source"), prof_resolved, extras_resolved)
                if not c_src:
                    c_src = str(carrier_poi.get("system") or "").strip() or None
                c_dest = self._resolve_poi_system_name(data.get("destination"), prof_resolved, extras_resolved)
                res = plotter.plot_carrier_route(
                    destination=c_dest,
                    source=c_src,
                    capacity_used=int(data.get("capacity_used") if data.get("capacity_used") not in (None, "") else default_cap),
                    calculate_starting_fuel=bool(data.get("calculate_starting_fuel", True)),
                    tritium_fuel=int(data.get("tritium_fuel") if data.get("tritium_fuel") not in (None, "") else default_fuel),
                )
            elif rt == "riches":
                raw_max_res = data.get("max_results")
                max_res_val = max(1, min(100, int(raw_max_res) if raw_max_res not in (None, "") else 25))
                r_rad = int(data.get("radius") or 25)
                r_min_val = int(data.get("min_value") if data.get("min_value") not in (None, "") else 500_000)
                if hasattr(plotter, "update_ui_prefs"):
                    plotter.update_ui_prefs({
                        "riches_stops": max_res_val,
                        "riches_radius": r_rad,
                        "riches_min_value": r_min_val,
                    })
                res = plotter.plot_road_to_riches(
                    source=data.get("source"),
                    destination=data.get("destination"),
                    jump_range=data.get("jump_range"),
                    radius=r_rad,
                    max_results=max_res_val,
                    min_value=r_min_val,
                    use_mapping_value=bool(data.get("use_mapping_value", True)),
                    max_ls=int(data.get("max_ls") or 5000),
                )
            elif rt == "shadow":
                ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("source") or data.get("reference_system") or "").strip())
                uw = self._ensure_underworld(gm)
                sh_hops = max(2, min(20, int(data.get("hops") or data.get("max_hops") or 5)))
                sh_leg = max(10.0, min(180.0, float(data.get("max_leg_ly") or 45.0)))
                sh_jr = float(data.get("jump_range") or data.get("jump_range_ly") or ctx["jump_range_ly"] or 50.0)
                sh_cap = int(data.get("cargo_capacity") or ctx["cargo_capacity"] or 256)
                sh_pad = str(data.get("min_pad") or ctx["min_pad"] or "M").strip().upper()
                if hasattr(plotter, "update_ui_prefs"):
                    plotter.update_ui_prefs({"shadow_hops": sh_hops, "shadow_max_leg_ly": int(round(sh_leg))})
                planned = uw.plan_shadow_run(
                    ctx["system_name"],
                    hops=sh_hops,
                    jump_range_ly=sh_jr,
                    cargo_capacity=sh_cap,
                    min_pad=sh_pad,
                    max_leg_ly=sh_leg,
                    reference_pos=ctx["star_pos"],
                )
                if not planned.get("success") or not (planned.get("hops") or []):
                    return {
                        "success": False,
                        "ext_action": action,
                        "error": planned.get("error") or planned.get("warning") or "Unable to plan Shadow Run.",
                        "shadow_run": planned,
                        "plotter": plotter.get_snapshot(),
                    }
                started = uw.start_run(
                    planned,
                    current_system=ctx["system_name"],
                    current_station=ctx["station_name"],
                    docked=ctx["docked"],
                )
                active_run = started.get("active_smuggling_run")
                if isinstance(active_run, dict) and hasattr(plotter, "set_shadow_route"):
                    plotter.set_shadow_route(active_run, set_active=True)
                target_sys = str(started.get("target_system") or "").strip()
                if target_sys:
                    self._copy_system_to_clipboard(target_sys, gm)
                p_snap = plotter.get_snapshot()
                return {
                    "success": True,
                    "ext_action": action,
                    "route_type": "shadow",
                    "shadow_run": planned,
                    "active_smuggling_run": active_run,
                    "plotter": p_snap,
                    "broadcast_event": "ed_plotter_update",
                }
            else:
                res = {"success": False, "error": f"Unsupported route_type '{rt}'."}
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot(), "broadcast_event": "ed_plotter_update"}

        if action == "set_plotter_prefs":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                return {"success": False, "ext_action": action, "error": "Plotter unavailable."}
            res = plotter.update_ui_prefs(data) if hasattr(plotter, "update_ui_prefs") else {"success": True}
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot(), "broadcast_event": "ed_plotter_update"}

        if action == "set_cargo_facility_filter":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                return {"success": False, "ext_action": action, "error": "Plotter unavailable."}
            res = plotter.set_cargo_facility_filter(
                str(data.get("facility_filter") or data.get("filter") or ""),
                replot=bool(data.get("replot", False)),
            )
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot(), "broadcast_event": "ed_plotter_update"}

        if action == "set_xeno_high_payout":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                return {"success": False, "ext_action": action, "error": "Plotter unavailable."}
            res = plotter.set_xeno_high_payout_only(bool(data.get("enabled", True)))
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot(), "broadcast_event": "ed_plotter_update"}

        if action == "set_cargo_route_mode":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                return {"success": False, "ext_action": action, "error": "Plotter unavailable."}
            res = plotter.set_cargo_route_mode(str(data.get("mode") or ""))
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot(), "broadcast_event": "ed_plotter_update"}

        if action == "clear_active_route":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                return {"success": False, "ext_action": action, "error": "Plotter unavailable."}
            res = plotter.clear_route(data.get("route_type"))
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot(), "broadcast_event": "ed_plotter_update"}

        if action == "clear_massacre_stack":
            m_tracker = self._ensure_massacre_tracker(gm)
            res = m_tracker.clear_stack(
                target_faction=data.get("target_faction"),
                destination_system=data.get("destination_system"),
            )
            if self.callouts is not None and hasattr(self.callouts, "clear_massacre_callout_dedup"):
                self.callouts.clear_massacre_callout_dedup()
            return {**res, "ext_action": action}

        if action == "preview_ship_build_import":
            diff_ship = bool(data.get("diff_against_active_ship"))
            loadout = self._get_active_loadout_modules("elite_dangerous", gm) if diff_ship else None
            parsed = parse_ship_build_json(
                data.get("raw_json") if data.get("raw_json") is not None else data.get("build"),
                current_loadout=loadout,
                diff_against_active_ship=diff_ship,
            )
            return {**parsed, "ext_action": action}

        if action == "commit_ship_build_import":
            if indexer is None:
                return {"success": False, "ext_action": action, "error": "Commander history indexer is not initialized."}
            diff_ship = bool(data.get("diff_against_active_ship"))
            replace_existing = bool(data.get("replace_existing"))
            raw_payload = data.get("raw_json") if data.get("raw_json") is not None else data.get("build")
            parsed: Dict[str, Any]
            if raw_payload is not None and raw_payload != "":
                loadout = self._get_active_loadout_modules("elite_dangerous", gm) if diff_ship else None
                parsed = parse_ship_build_json(
                    raw_payload,
                    current_loadout=loadout,
                    diff_against_active_ship=diff_ship,
                )
                if not parsed.get("success"):
                    return {**parsed, "ext_action": action}
                items_to_add = list(parsed.get("matched_items") or [])
            else:
                items_to_add = list(data.get("items") or [])
                parsed = {
                    "success": True,
                    "ship_name": str(data.get("ship_name") or "Custom Build"),
                    "source_format": str(data.get("source_format") or "manual"),
                    "matched_items": items_to_add,
                    "skipped_unmapped": [],
                    "already_installed_count": 0,
                }

            if replace_existing:
                indexer.clear_shopping_list()

            imported_count = 0
            for it in items_to_add:
                if not isinstance(it, dict):
                    continue
                add_res = indexer.add_shopping_list_item(
                    module_name=str(it.get("module_name") or ""),
                    blueprint_name=str(it.get("blueprint_name") or ""),
                    grade_from=int(it.get("grade_from") or 1),
                    grade_to=int(it.get("grade_to") or 5),
                    experimental_effect=str(it.get("experimental_effect") or ""),
                    engineer_name=str(it.get("engineer_name") or ""),
                    category=str(it.get("category") or "ship"),
                )
                if add_res.get("success"):
                    imported_count += 1

            shop = self._build_shopping_list_payload(gm)
            trades = self._compute_material_trades_payload(shop)
            return {
                "success": True,
                "ext_action": action,
                "ship_name": parsed.get("ship_name"),
                "source_format": parsed.get("source_format"),
                "imported_count": imported_count,
                "replace_existing": replace_existing,
                "skipped_unmapped": parsed.get("skipped_unmapped") or [],
                "already_installed_count": parsed.get("already_installed_count", 0),
                "shopping_list": shop,
                "ed_material_trades": trades,
            }

        if action == "piracy_get_overview":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            cargo_items, market_items, market_meta = read_live_cargo_and_market()
            contraband = build_live_contraband_snapshot(cargo_items, market_items, market_meta=market_meta)
            local_places = (
                indexer.get_local_underworld_places(reference_pos=ctx["star_pos"], limit=25)
                if (indexer is not None and hasattr(indexer, "get_local_underworld_places"))
                else {"criminal_systems": [], "criminal_ports": [], "black_markets": [], "record_cleaners": []}
            )
            return {
                "success": True,
                "ext_action": action,
                "context": ctx,
                "contraband": contraband,
                "catalog": CONTRABAND_CATALOG,
                "local_places": local_places,
                "active_smuggling_run": uw.get_active_run(),
            }

        if action == "piracy_find_criminal_systems":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            ref_sys = ctx["system_name"]
            rad = float(data.get("radius_ly") or 60.0)
            sec_filter = str(data.get("security_filter") or "all").strip().lower()
            res = uw.find_criminal_systems(
                ref_sys,
                radius_ly=rad,
                security_filter=sec_filter,
                reference_pos=ctx["star_pos"],
            )
            return {**res, "ext_action": action, "reference_source": ctx.get("reference_source")}

        if action == "piracy_find_black_markets":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            ref_sys = ctx["system_name"]
            rad = float(data.get("radius_ly") or 60.0)
            min_pad = str(data.get("min_pad") or ctx["min_pad"]).strip().upper()
            verified_only = bool(data.get("verified_only", False))
            res = uw.find_lawful_black_markets(
                ref_sys,
                radius_ly=rad,
                min_pad=min_pad,
                verified_only=verified_only,
                reference_pos=ctx["star_pos"],
            )
            return {**res, "ext_action": action, "reference_source": ctx.get("reference_source")}

        if action == "piracy_find_record_cleaners":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            ref_sys = ctx["system_name"]
            rad = float(data.get("radius_ly") or 80.0)
            min_pad = str(data.get("min_pad") or ctx["min_pad"]).strip().upper()
            high_only = bool(data.get("high_criminal_only", False))
            res = uw.find_record_cleaners(
                ref_sys,
                radius_ly=rad,
                min_pad=min_pad,
                high_criminal_only=high_only,
                reference_pos=ctx["star_pos"],
            )
            return {**res, "ext_action": action, "reference_source": ctx.get("reference_source")}

        if action == "piracy_plan_smuggling_corridor":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            ref_sys = ctx["system_name"]
            jr = float(data.get("jump_range_ly") or ctx["jump_range_ly"] or 50.0)
            cap = int(data.get("cargo_capacity") or ctx["cargo_capacity"] or 256)
            min_pad = str(data.get("min_pad") or ctx["min_pad"]).strip().upper()
            max_src = float(data.get("max_source_ly") or 40.0)
            max_drop = float(data.get("max_drop_ly") or 45.0)
            res = uw.plan_smuggling_corridor(
                ref_sys,
                jump_range_ly=jr,
                cargo_capacity=cap,
                min_pad=min_pad,
                max_source_ly=max_src,
                max_drop_ly=max_drop,
                current_station=ctx["station_name"],
                current_station_is_criminal=ctx["station_is_criminal"],
                reference_pos=ctx["star_pos"],
            )
            return {**res, "ext_action": action, "reference_source": ctx.get("reference_source")}

        if action == "piracy_plan_shadow_run":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            hops_val = max(2, min(20, int(data.get("hops") or 5)))
            jr = float(data.get("jump_range_ly") or ctx["jump_range_ly"] or 50.0)
            cap = int(data.get("cargo_capacity") or ctx["cargo_capacity"] or 256)
            min_pad = str(data.get("min_pad") or ctx["min_pad"]).strip().upper()
            max_leg = float(data.get("max_leg_ly") or 45.0)
            res = uw.plan_shadow_run(
                ctx["system_name"],
                hops=hops_val,
                jump_range_ly=jr,
                cargo_capacity=cap,
                min_pad=min_pad,
                max_leg_ly=max_leg,
                reference_pos=ctx["star_pos"],
            )
            return {**res, "ext_action": action, "reference_source": ctx.get("reference_source")}

        if action == "piracy_start_run":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            run_payload = data.get("run") if isinstance(data.get("run"), dict) else data
            res = uw.start_run(
                run_payload,
                current_system=ctx["system_name"],
                current_station=ctx["station_name"],
                docked=ctx["docked"],
            )
            target_sys = str(res.get("target_system") or "").strip()
            copied = self._copy_system_to_clipboard(target_sys, gm) if target_sys else False
            out: Dict[str, Any] = {
                **res,
                "ext_action": action,
                "copied_system": target_sys,
                "clipboard_copied": copied,
            }
            active_run = res.get("active_smuggling_run")
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is not None and isinstance(active_run, dict) and active_run.get("run_type") == "shadow_run" and hasattr(plotter, "set_shadow_route"):
                plotter.set_shadow_route(active_run, set_active=True)
                p_snap = plotter.get_snapshot()
                out["plotter"] = p_snap
                out["broadcast_event"] = "ed_plotter_update"
                ge = engine or (getattr(gm, "_game_engine", None) if gm is not None else None)
                if ge and callable(getattr(ge, "on_notify", None)):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **p_snap})
                    except Exception:
                        pass
            return out

        if action == "piracy_advance_run":
            uw = self._ensure_underworld(gm)
            delta = int(data.get("delta") if data.get("delta") is not None else 1)
            res = uw.advance_run(delta=delta)
            target_sys = str(res.get("target_system") or "").strip()
            copied = self._copy_system_to_clipboard(target_sys, gm) if target_sys else False
            out = {
                **res,
                "ext_action": action,
                "copied_system": target_sys,
                "clipboard_copied": copied,
            }
            active_run = res.get("active_smuggling_run")
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is not None and isinstance(active_run, dict) and active_run.get("run_type") == "shadow_run" and hasattr(plotter, "set_shadow_route"):
                plotter.set_shadow_route(active_run, set_active=True)
                p_snap = plotter.get_snapshot()
                out["plotter"] = p_snap
                out["broadcast_event"] = "ed_plotter_update"
                ge = engine or (getattr(gm, "_game_engine", None) if gm is not None else None)
                if ge and callable(getattr(ge, "on_notify", None)):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **p_snap})
                    except Exception:
                        pass
            return out

        if action == "piracy_continue_shadow_run":
            ctx = self._get_live_underworld_context(gm, explicit_reference_system=str(data.get("reference_system") or "").strip())
            uw = self._ensure_underworld(gm)
            extra = max(2, min(20, int(data.get("extra_hops") or 5)))
            res = uw.continue_shadow_run(extra_hops=extra, current_system=ctx["system_name"])
            target_sys = str(res.get("target_system") or "").strip()
            copied = self._copy_system_to_clipboard(target_sys, gm) if target_sys else False
            out = {
                **res,
                "ext_action": action,
                "copied_system": target_sys,
                "clipboard_copied": copied,
            }
            active_run = res.get("active_smuggling_run")
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is not None and isinstance(active_run, dict) and active_run.get("run_type") == "shadow_run" and hasattr(plotter, "set_shadow_route"):
                plotter.set_shadow_route(active_run, set_active=True)
                p_snap = plotter.get_snapshot()
                out["plotter"] = p_snap
                out["broadcast_event"] = "ed_plotter_update"
                ge = engine or (getattr(gm, "_game_engine", None) if gm is not None else None)
                if ge and callable(getattr(ge, "on_notify", None)):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **p_snap})
                    except Exception:
                        pass
            return out

        if action == "piracy_clear_run":
            uw = self._ensure_underworld(gm)
            res = uw.clear_run()
            out = {**res, "ext_action": action}
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is not None and hasattr(plotter, "clear_route"):
                plotter.clear_route("shadow")
                p_snap = plotter.get_snapshot()
                out["plotter"] = p_snap
                out["broadcast_event"] = "ed_plotter_update"
                ge = engine or (getattr(gm, "_game_engine", None) if gm is not None else None)
                if ge and callable(getattr(ge, "on_notify", None)):
                    try:
                        ge.on_notify("ed_plotter_update", {"success": True, **p_snap})
                    except Exception:
                        pass
            return out

        if action == "piracy_copy_system":
            sys_name = str(data.get("system") or data.get("system_name") or "").strip()
            if not sys_name:
                return {"success": False, "ext_action": action, "error": "System name is required."}
            copied = self._copy_system_to_clipboard(sys_name, gm)
            return {
                "success": True,
                "ext_action": action,
                "system": sys_name,
                "clipboard_copied": copied,
                "message": f"Copied '{sys_name}' to clipboard." if copied else f"Target system: {sys_name}",
            }

        if action == "piracy_plot_course":
            sys_name = str(data.get("system") or data.get("system_name") or "").strip()
            async_run = bool(data.get("async_run", True))
            res = self._plot_system_in_galaxy_map(
                sys_name,
                game_manager=gm,
                engine=engine,
                async_run=async_run,
            )
            return {**res, "ext_action": action}

        if action == "refresh_community_goals":
            self.bgs_powerplay.refresh_community_goals(force=True, async_fetch=False)
            cg_snap = self.bgs_powerplay.get_community_goals_snapshot()
            return {
                "success": True,
                "ext_action": action,
                "community_goals": cg_snap,
            }

        if action == "plot_cg_course":
            sys_name = str(data.get("system") or data.get("system_name") or "").strip()
            async_run = bool(data.get("async_run", True))
            res = self._plot_system_in_galaxy_map(
                sys_name,
                game_manager=gm,
                engine=engine,
                async_run=async_run,
            )
            return {**res, "ext_action": action}

        if action == "refresh_missions":
            tracker = self._ensure_mission_tracker(gm)
            jdir_m = self._resolve_journal_dir(gm)
            replayed = tracker.rehydrate_from_journals(jdir_m) if jdir_m else 0
            snap = tracker.build_snapshot()
            return {
                "success": True,
                "ok": True,
                "ext_action": action,
                "replayed": replayed,
                "ed_active_missions": snap,
            }

        if action == "clear_missions":
            tracker = self._ensure_mission_tracker(gm)
            expired_only = bool(data.get("expired_only", False))
            removed = tracker.clear_missions(expired_only=expired_only)
            snap = tracker.build_snapshot()
            return {
                "success": True,
                "ok": True,
                "ext_action": action,
                "removed": removed,
                "ed_active_missions": snap,
            }

        if action == "plot_mission_course":
            sys_name = str(data.get("system") or data.get("system_name") or "").strip()
            async_run = bool(data.get("async_run", True))
            res = self._plot_system_in_galaxy_map(
                sys_name,
                game_manager=gm,
                engine=engine,
                async_run=async_run,
            )
            return {**res, "ext_action": action}

        return None


def create_extension() -> EliteDangerousExtension:
    return EliteDangerousExtension()
