"""
core/ed_plotter.py - Elite Dangerous Plotter (Spansh Integration, Route State & Journal Auto-Advance).

Strictly isolated to Elite Dangerous profiles (`elite_dangerous` / `elite_dangerous_64` / `EliteDangerous64.exe`).
Provides:
- Spansh API client (`route`, `trade/route`, `exobiology/route`, `nearest`, `results/<job>`)
- Persistent route state for Neutron Superhighway, Cargo Vector, and Xeno-Survey
- Live journal auto-advance (`FSDJump`, `Location`, `CarrierJump`, `Docked`, `Scan`, `FSSBodySignals`, `ScanOrganic`)
- Clipboard hop-queue syncing and UI accordion/filter persistence
"""

import copy
import csv
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.logger import get_logger
from core.paths import user_data_path
from core.version import APP_VERSION

logger = get_logger("ElitePlotter")

SPANSH_BASE_URL = "https://spansh.co.uk/api"
KGBFOAM_CLASSES = {"K", "G", "B", "F", "O", "A", "M"}
DEFAULT_XENO_MIN_PAYOUT_CR = 7_000_000
NEUTRON_RANGE_SAFETY_BUFFER_LY = 0.5
NEUTRON_DIRECT_GALAXY_MAX_LY = 5000.0
NEUTRON_ROLLING_WINDOW_LY = 4000.0
NEUTRON_INITIAL_ROLLING_WINDOW_LY = 2500.0
NEUTRON_ROLLING_EXPAND_THRESHOLD_HOPS = 3
NEUTRON_CONSTANT_MASS_SCALE = 100.0
NEUTRON_AUTO_REFUEL_PCT = 28.0
NEUTRON_AUTO_REFUEL_MIN_JUMPS = 2.5
NEUTRON_AUTO_REFUEL_RESET_PCT = 50.0
_KGBFOAM_SPANSH_SUBTYPES = [
    "O (Blue-White) Star",
    "B (Blue-White) Star",
    "A (Blue-White) Star",
    "F (White) Star",
    "G (White-Yellow) Star",
    "K (Yellow-Orange) Star",
    "M (Red dwarf) Star",
]
VALID_ROUTE_TYPES = ("neutron", "cargo", "xeno", "carrier", "riches", "shadow")
VALID_CARGO_FILTERS = ("ports_only", "ports_and_settlements", "settlements_only")
VALID_CARGO_ROUTE_MODES = ("loop", "multi_hop")
ROUTE_LABELS = {
    "neutron": "Neutron Superhighway",
    "cargo": "Cargo Vector",
    "xeno": "Xeno-Survey",
    "carrier": "Fleet Carrier Router",
    "riches": "Cartography Run",
    "shadow": "Shadow Run",
}

_ELITE_GAME_IDS = {"elite_dangerous", "elite_dangerous_64"}
_ELITE_EXECUTABLES = {"elitedangerous64.exe"}
_TRADE_CARRIER_CALLSIGN_RE = re.compile(r"\b[A-Z0-9]{3}-[A-Z0-9]{3}\b")
_SPANSH_ORBITAL_PORT_TYPES = [
    "Coriolis Starport",
    "Orbis Starport",
    "Ocellus Starport",
    "Dodec Starport",
    "Outpost",
    "Asteroid base",
]
_SPANSH_SURFACE_TRADE_TYPES = [
    "Settlement",
    "Surface Settlement",
    "Planetary Outpost",
    "Planetary Port",
    "Dockable Planet Station",
]
_SPANSH_ALL_TRADE_TYPES = _SPANSH_ORBITAL_PORT_TYPES + _SPANSH_SURFACE_TRADE_TYPES
_ILLEGAL_TRADE_KEYS = frozenset({
    "slaves",
    "imperial slaves",
    "narcotics",
    "battle weapons",
    "personal weapons",
    "nerve agents",
    "landmines",
    "combat stabilisers",
    "bootleg liquor",
    "tobacco",
    "onionhead",
    "onionhead alpha strain",
    "onionhead beta strain",
    "onionhead gamma strain",
})

# Standard approximate values for common high-value exobiology species if Spansh omits per-landmark payout
_DEFAULT_BIO_PAYOUTS = {
    "stratum tectonicas": 19_010_800,
    "stratum cucumisis": 16_202_800,
    "tussock virgam": 14_313_700,
    "clypeus speculumi": 16_202_800,
    "clypeus margaritus": 11_873_200,
    "fonticulua fluctuatus": 20_000_000,
    "recepta deltahedronix": 16_202_800,
    "recepta conditivus": 14_313_700,
    "tubus cavas": 11_873_200,
    "aleoida gravis": 12_934_900,
    "osseus discus": 12_934_900,
}


def is_elite_dangerous_game(game_id: str, profile: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True strictly for Elite Dangerous game profiles."""
    gid = re.sub(r"[^a-z0-9_]+", "_", str(game_id or "").strip().lower()).strip("_")
    if gid in _ELITE_GAME_IDS:
        return True
    if isinstance(profile, dict):
        mod_id = str(profile.get("module_id") or "").strip().lower()
        if mod_id in _ELITE_GAME_IDS:
            return True
        for key in ("process_name", "executable"):
            exe = os.path.basename(str(profile.get(key) or "").strip()).lower()
            if exe in _ELITE_EXECUTABLES:
                return True
    return False


def _default_clipboard_set(text: str) -> bool:
    try:
        from tools.clipboard import set_clipboard_text
        return bool(set_clipboard_text(text))
    except Exception:
        return False


def _default_spansh_http(
    method: str,
    url: str,
    data: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 15.0,
) -> Tuple[int, Dict[str, Any]]:
    """HTTPS-only request helper for Spansh API endpoints."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ("spansh.co.uk", "www.spansh.co.uk"):
        raise ValueError(f"Blocked non-Spansh HTTPS URL: {url}")

    headers = {
        "Accept": "application/json",
        "User-Agent": f"Soleneth/{APP_VERSION} (ElitePlotter)",
    }
    body_bytes = None
    req_url = url
    m_up = method.upper()
    if m_up == "GET" and data:
        qs = urllib.parse.urlencode([(k, v) for k, v in data.items() if v is not None and v != ""])
        if qs:
            req_url = f"{url}?{qs}"
    elif m_up == "POST" and data is not None:
        if parsed.path.rstrip("/").endswith("/search"):
            body_bytes = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        else:
            encoded = urllib.parse.urlencode(
                [(k, int(v) if isinstance(v, bool) else v) for k, v in data.items() if v is not None and v != ""],
                doseq=True,
            )
            body_bytes = encoded.encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(req_url, data=body_bytes, headers=headers, method=m_up)
    try:
        with urllib.request.urlopen(req, timeout=max(2.0, min(30.0, float(timeout_sec)))) as resp:
            raw = resp.read(12_000_000).decode("utf-8", errors="replace").strip()
            return int(getattr(resp, "status", 200)), (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as err:
        raw_err = ""
        try:
            raw_err = err.read(200_000).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        try:
            payload = json.loads(raw_err) if raw_err else {"error": str(err)}
        except Exception:
            payload = {"error": raw_err or str(err)}
        return int(err.code), payload


def _short_body_name(body_name: str, system_name: str) -> str:
    b = str(body_name or "").strip()
    s = str(system_name or "").strip()
    if b and s and b.lower().startswith(s.lower()):
        trimmed = b[len(s):].strip()
        if trimmed:
            return trimmed
    return b


def _normalize_pad_size(raw: Any) -> str:
    s = str(raw or "").strip().upper()
    if s in ("L", "LARGE"):
        return "L"
    if s in ("S", "SMALL"):
        return "S"
    if s in ("M", "MEDIUM"):
        return "M"
    return "M"


def _classify_facility(station_type: str, is_planetary: bool = False) -> Tuple[str, str]:
    st_raw = str(station_type or "").strip()
    st_low = st_raw.lower()
    if "settlement" in st_low or "odyssey" in st_low or ("surface" in st_low and "port" not in st_low):
        return "settlement", (st_raw or "Settlement")
    if "coriolis" in st_low:
        return "port", "Coriolis"
    if "orbis" in st_low:
        return "port", "Orbis"
    if "ocellus" in st_low:
        return "port", "Ocellus"
    if "outpost" in st_low:
        return "port", "Outpost"
    if "asteroid" in st_low:
        return "port", "Asteroid Base"
    if "mega" in st_low:
        return "port", "Megaship"
    if "carrier" in st_low:
        return "port", "Fleet Carrier"
    if "planetary" in st_low or is_planetary:
        return "port", (st_raw or "Planetary Port")
    return "port", (st_raw or "Starport")


def _extract_star_type(star_class: str, is_neutron: bool) -> str:
    if is_neutron:
        return "neutron"
    sc = str(star_class or "").strip().upper()
    # Spansh may return "K", "K5 V", "G2", "Neutron Star", etc.
    if "NEUTRON" in sc or sc == "N":
        return "neutron"
    first_char = sc[:1]
    if first_char in KGBFOAM_CLASSES:
        return "fuel"
    return "standard"


def _detect_supercharge_multiplier(ship_type: str = "", ship_name: str = "", has_mkii_fsd: bool = False) -> int:
    """Returns 6 for Mk II Overcharge FSD / Caspian Explorer (6x neutron boost), otherwise 4."""
    if has_mkii_fsd:
        return 6
    blob = f"{ship_type} {ship_name}".strip().lower()
    if "caspian" in blob or "explorer_nx" in blob:
        return 6
    return 4


_GUARDIAN_FSD_BOOSTER_BONUS: Dict[int, float] = {
    1: 4.0,
    2: 6.0,
    3: 7.75,
    4: 9.25,
    5: 10.5,
}

_FSD_MAX_FUEL_TABLE: Dict[int, Dict[int, float]] = {
    2: {5: 0.9, 4: 0.8, 3: 0.6, 2: 0.6, 1: 0.6},
    3: {5: 1.8, 4: 1.5, 3: 1.2, 2: 1.2, 1: 1.2},
    4: {5: 3.0, 4: 2.5, 3: 2.0, 2: 2.0, 1: 2.0},
    5: {5: 5.0, 4: 4.1, 3: 3.3, 2: 3.3, 1: 3.3},
    6: {5: 8.0, 4: 6.6, 3: 5.3, 2: 5.3, 1: 5.3},
    7: {5: 12.8, 4: 10.6, 3: 8.5, 2: 8.5, 1: 8.5},
    8: {5: 13.6, 4: 11.2, 3: 9.0, 2: 9.0, 1: 9.0},
}

_SCO_CLASS_A_MAX_FUEL: Dict[int, float] = {
    2: 1.0,
    3: 1.9,
    4: 3.2,
    5: 5.2,
    6: 8.4,
    7: 12.8,
    8: 13.6,
}

_FSD_FUEL_POWER_TABLE: Dict[int, float] = {
    2: 2.0,
    3: 2.15,
    4: 2.3,
    5: 2.45,
    6: 2.6,
    7: 2.75,
    8: 2.9,
}


def extract_fsd_loadout_specs(modules: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Extracts Guardian FSD Booster flat LY bonus, FSD max fuel, optimal mass, fuel power, and Mk II flag from Loadout Modules."""
    booster_bonus = 0.0
    max_fuel = 0.0
    opt_mass = 0.0
    fuel_power = 2.5
    is_mkii = False
    if not isinstance(modules, list):
        return {
            "fsd_booster_bonus": booster_bonus,
            "fsd_max_fuel": max_fuel,
            "fsd_optimal_mass": opt_mass,
            "fsd_fuel_power": fuel_power,
            "has_mkii_fsd": is_mkii,
        }

    for mod in modules:
        if not isinstance(mod, dict):
            continue
        item_low = str(mod.get("Item") or "").strip().lower()
        slot_low = str(mod.get("Slot") or "").strip().lower()

        if "guardianfsdbooster" in item_low and mod.get("On") is not False:
            m_sz = re.search(r"size(\d+)", item_low)
            if m_sz:
                sz = int(m_sz.group(1))
                booster_bonus = max(booster_bonus, float(_GUARDIAN_FSD_BOOSTER_BONUS.get(sz, 0.0)))
            continue

        if slot_low == "frameshiftdrive" or "hyperdrive" in item_low:
            eng = mod.get("Engineering") if isinstance(mod.get("Engineering"), dict) else {}
            mods = eng.get("Modifiers") if isinstance(eng.get("Modifiers"), list) else []
            mod_fuel = 0.0
            for mf in mods:
                if not isinstance(mf, dict):
                    continue
                lbl_low = str(mf.get("Label") or "").strip().lower()
                if lbl_low == "maxfuelperjump":
                    try:
                        v = float(mf.get("Value") or 0.0)
                        if v > 0:
                            mod_fuel = v
                    except (TypeError, ValueError):
                        pass
                elif lbl_low == "fsdoptimalmass":
                    try:
                        v = float(mf.get("Value") or 0.0)
                        if v > 0:
                            opt_mass = v
                    except (TypeError, ValueError):
                        pass

            m_sz = re.search(r"size(\d+)", item_low)
            m_cls = re.search(r"class(\d+)", item_low)
            sz = int(m_sz.group(1)) if m_sz else 0
            cls = int(m_cls.group(1)) if m_cls else 5
            if "overchargebooster_mkii" in item_low or ("mkii" in item_low and sz == 8):
                is_mkii = True
                fuel_power = 2.5
                base_fuel = 6.8
            elif "overcharge" in item_low and cls == 5 and sz in _SCO_CLASS_A_MAX_FUEL:
                fuel_power = float(_FSD_FUEL_POWER_TABLE.get(sz, 2.5))
                base_fuel = _SCO_CLASS_A_MAX_FUEL[sz]
            else:
                fuel_power = float(_FSD_FUEL_POWER_TABLE.get(sz, 2.5))
                base_fuel = float(_FSD_MAX_FUEL_TABLE.get(sz, {}).get(cls, 0.0))

            if mod_fuel > 0:
                max_fuel = mod_fuel
            elif base_fuel > 0:
                exp_eff = str(eng.get("ExperimentalEffect") or "").strip().lower()
                if "fsd_fuelcapacity" in exp_eff or "deep" in exp_eff:
                    base_fuel *= 1.10
                max_fuel = round(base_fuel, 3)

    return {
        "fsd_booster_bonus": round(booster_bonus, 2),
        "fsd_max_fuel": round(max_fuel, 3),
        "fsd_optimal_mass": round(opt_mass, 2),
        "fsd_fuel_power": round(fuel_power, 3),
        "has_mkii_fsd": is_mkii,
    }


def compute_ship_jump_ranges(
    max_jump_range: float,
    unladen_mass: float = 0.0,
    fuel_capacity_main: float = 0.0,
    fuel_capacity_reserve: float = 0.0,
    cargo_capacity: int = 0,
    cargo_count: float = 0.0,
    modules: Optional[List[Dict[str, Any]]] = None,
    fsd_booster_bonus: Optional[float] = None,
    fsd_max_fuel: Optional[float] = None,
) -> Dict[str, float]:
    """
    Computes flyable Current (full tank + current cargo) and Laden (full tank + max cargo)
    jump ranges from Loadout MaxJumpRange and mass telemetry.
    """
    try:
        r_max = float(max_jump_range or 0.0)
    except (TypeError, ValueError):
        r_max = 0.0
    if r_max <= 0:
        return {"max_jump_range": 0.0, "current_jump_range": 0.0, "laden_jump_range": 0.0}

    try:
        u_mass = float(unladen_mass or 0.0)
        f_main = float(fuel_capacity_main or 0.0)
        f_res = max(0.0, float(fuel_capacity_reserve or 0.0))
        c_cap = max(0.0, float(cargo_capacity or 0))
        c_cur = max(0.0, float(cargo_count or 0.0))
    except (TypeError, ValueError):
        u_mass, f_main, f_res, c_cap, c_cur = 0.0, 0.0, 0.0, 0.0, 0.0

    r_max_round = round(r_max, 2)
    if u_mass <= 0 or f_main <= 0:
        return {
            "max_jump_range": r_max_round,
            "current_jump_range": r_max_round,
            "laden_jump_range": r_max_round,
        }

    specs = extract_fsd_loadout_specs(modules) if modules else {}
    if fsd_booster_bonus is not None and float(fsd_booster_bonus or 0.0) >= 0:
        booster_ly = float(fsd_booster_bonus or 0.0)
    else:
        booster_ly = float(specs.get("fsd_booster_bonus") or 0.0)

    if fsd_max_fuel is not None and float(fsd_max_fuel or 0.0) > 0:
        f_max = float(fsd_max_fuel)
    else:
        f_max = float(specs.get("fsd_max_fuel") or 0.0)
    if f_max <= 0:
        f_max = min(f_main, 5.0)

    base = max(0.0, r_max - booster_ly)
    m_ref = u_mass + min(f_max, f_main)
    full_tank = f_main + f_res
    m_cur = u_mass + full_tank + c_cur
    m_laden = u_mass + full_tank + c_cap

    cur_rng = round(min(r_max, booster_ly + base * (m_ref / m_cur)), 2) if m_cur > 0 else r_max_round
    laden_rng = round(min(r_max, booster_ly + base * (m_ref / m_laden)), 2) if m_laden > 0 else r_max_round
    return {
        "max_jump_range": r_max_round,
        "current_jump_range": cur_rng,
        "laden_jump_range": laden_rng,
    }


class ElitePlotterManager:
    """Manages Elite Dangerous Spansh route plotting, clipboard queuing, and live journal progression."""

    def __init__(
        self,
        state_path: Optional[str] = None,
        clipboard_fn: Optional[Callable[[str], bool]] = None,
        http_fn: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None,
        poll_interval_sec: float = 1.0,
        on_route_updated: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self._lock = threading.RLock()
        self._using_default_state_path = not bool(state_path)
        self.state_path = state_path or user_data_path("data", "game_extensions", "elite_dangerous", "plotter_state.json")
        if self._using_default_state_path:
            self._migrate_legacy_state_file()
        self._clipboard_fn = clipboard_fn or _default_clipboard_set
        self._http_fn = http_fn or _default_spansh_http
        self._poll_interval_sec = max(0.01, float(poll_interval_sec))
        self._on_route_updated = on_route_updated
        self._on_refuel_injected: Optional[Callable[[Dict[str, Any]], None]] = None
        self._expanding_neutron: bool = False
        self._injecting_refuel: bool = False
        self.last_copied_hop: str = ""
        self._state: Dict[str, Any] = self._load_state()

    def set_route_updated_callback(self, cb: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        with self._lock:
            self._on_route_updated = cb

    def set_refuel_injected_callback(self, cb: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        with self._lock:
            self._on_refuel_injected = cb

    def _migrate_legacy_state_file(self) -> None:
        """One-time move out of data/games/ so GameManager never loads plotter state as a game profile."""
        legacy_path = user_data_path("data", "games", "elite_dangerous_plotter.json")
        if not os.path.isfile(legacy_path):
            return
        try:
            if not os.path.isfile(self.state_path):
                parent = os.path.dirname(self.state_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                os.replace(legacy_path, self.state_path)
            else:
                os.remove(legacy_path)
        except Exception as exc:
            logger.debug("Legacy plotter state migration skipped: %s", exc)

    def _default_state(self) -> Dict[str, Any]:
        return {
            "active_route_type": None,
            "ui_state": {
                "collapsed": {"neutron": False, "cargo": False, "xeno": False, "carrier": False, "riches": False, "shadow": False},
                "cargo_facility_filter": "ports_and_settlements",
                "cargo_route_mode": "multi_hop",
                "cargo_max_hops": 10,
                "xeno_high_payout_only": True,
                "xeno_min_payout_cr": DEFAULT_XENO_MIN_PAYOUT_CR,
                "xeno_radius": 50,
                "riches_stops": 25,
                "riches_radius": 25,
                "riches_min_value": 500_000,
                "shadow_hops": 5,
                "shadow_max_leg_ly": 45,
            },
            "telemetry": {
                "star_system": None,
                "station": None,
                "body": None,
                "docked": False,
                "star_pos": None,
                "max_jump_range": 0.0,
                "current_jump_range": 0.0,
                "laden_jump_range": 0.0,
                "unladen_mass": 0.0,
                "fuel_capacity": 0.0,
                "fuel_reserve_capacity": 0.0,
                "cargo_count": 0.0,
                "fsd_booster_bonus": 0.0,
                "fsd_max_fuel": 0.0,
                "fsd_optimal_mass": 0.0,
                "fsd_fuel_power": 2.5,
                "fuel_level": 0.0,
                "is_supercharged": False,
                "has_mkii_fsd": False,
                "cargo_capacity": 0,
                "ship_pad_size": "M",
                "ship_type": None,
                "ship_name": None,
                "credits": 0,
            },
            "routes": {
                "neutron": None,
                "cargo": None,
                "xeno": None,
                "carrier": None,
                "riches": None,
                "shadow": None,
            },
        }

    def _load_state(self) -> Dict[str, Any]:
        base = self._default_state()
        if os.path.isfile(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    if loaded.get("active_route_type") in VALID_ROUTE_TYPES:
                        base["active_route_type"] = loaded["active_route_type"]
                    if isinstance(loaded.get("ui_state"), dict):
                        ui = loaded["ui_state"]
                        if isinstance(ui.get("collapsed"), dict):
                            for k in VALID_ROUTE_TYPES:
                                base["ui_state"]["collapsed"][k] = bool(ui["collapsed"].get(k, False))
                        if ui.get("cargo_facility_filter") in VALID_CARGO_FILTERS:
                            base["ui_state"]["cargo_facility_filter"] = ui["cargo_facility_filter"]
                        if ui.get("cargo_route_mode") in VALID_CARGO_ROUTE_MODES:
                            base["ui_state"]["cargo_route_mode"] = ui["cargo_route_mode"]
                        for key_clamp in (
                            ("cargo_max_hops", 1, 20),
                            ("xeno_radius", 5, 250),
                            ("riches_stops", 1, 100),
                            ("riches_radius", 5, 250),
                            ("riches_min_value", 0, 10_000_000),
                            ("shadow_hops", 2, 20),
                            ("shadow_max_leg_ly", 10, 180),
                        ):
                            k_name, lo, hi = key_clamp
                            if ui.get(k_name) is not None:
                                try:
                                    base["ui_state"][k_name] = max(lo, min(hi, int(ui[k_name])))
                                except (TypeError, ValueError):
                                    pass
                        if "xeno_high_payout_only" in ui:
                            base["ui_state"]["xeno_high_payout_only"] = bool(ui["xeno_high_payout_only"])
                        if ui.get("xeno_min_payout_cr") is not None:
                            try:
                                base["ui_state"]["xeno_min_payout_cr"] = max(0, int(ui["xeno_min_payout_cr"]))
                            except (TypeError, ValueError):
                                pass
                    if isinstance(loaded.get("telemetry"), dict):
                        base["telemetry"].update(loaded["telemetry"])
                    if isinstance(loaded.get("routes"), dict):
                        for k in VALID_ROUTE_TYPES:
                            if isinstance(loaded["routes"].get(k), dict):
                                base["routes"][k] = loaded["routes"][k]
            except Exception as exc:
                logger.warning("Failed loading ED plotter state %s: %s", self.state_path, exc)
        return base

    def _save_state(self) -> None:
        with self._lock:
            parent = os.path.dirname(self.state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.state_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._state, f, indent=2)
            os.replace(tmp_path, self.state_path)

    @property
    def telemetry(self) -> Dict[str, Any]:
        with self._lock:
            return self._state["telemetry"]

    def _recompute_telemetry_jump_ranges(self, t: Dict[str, Any]) -> None:
        max_jr = float(t.get("max_jump_range") or 0.0)
        u_mass = float(t.get("unladen_mass") or 0.0)
        f_main = float(t.get("fuel_capacity") or 0.0)
        if max_jr <= 0:
            t["current_jump_range"] = 0.0
            t["laden_jump_range"] = 0.0
            return
        if u_mass > 0 and f_main > 0:
            res = compute_ship_jump_ranges(
                max_jump_range=max_jr,
                unladen_mass=u_mass,
                fuel_capacity_main=f_main,
                fuel_capacity_reserve=float(t.get("fuel_reserve_capacity") or 0.0),
                cargo_capacity=int(t.get("cargo_capacity") or 0),
                cargo_count=float(t.get("cargo_count") or 0.0),
                fsd_booster_bonus=float(t.get("fsd_booster_bonus") or 0.0),
                fsd_max_fuel=float(t.get("fsd_max_fuel") or 0.0),
            )
            t["current_jump_range"] = res["current_jump_range"]
            t["laden_jump_range"] = res["laden_jump_range"]
        else:
            if not float(t.get("current_jump_range") or 0.0):
                t["current_jump_range"] = round(max_jr, 2)
            if not float(t.get("laden_jump_range") or 0.0):
                t["laden_jump_range"] = round(max_jr, 2)

    def sync_telemetry_from_state(self, tel_state: Optional[Dict[str, Any]]) -> None:
        """Synchronizes relevant Elite Dangerous ship/location fields from telemetry adapter state."""
        if not isinstance(tel_state, dict):
            return
        with self._lock:
            t = self._state["telemetry"]
            sys_val = tel_state.get("star_system")
            if sys_val and str(sys_val).strip() and str(sys_val).strip() != "Unknown":
                t["star_system"] = str(sys_val).strip()
            if "docked" in tel_state:
                t["docked"] = bool(tel_state.get("docked"))
            if tel_state.get("docked"):
                if tel_state.get("station"):
                    t["station"] = str(tel_state["station"]).strip()
            else:
                if "station" in tel_state and tel_state.get("station") is None:
                    t["station"] = None
            if tel_state.get("body"):
                t["body"] = str(tel_state["body"]).strip()
            star_pos = tel_state.get("star_pos")
            if isinstance(star_pos, list) and len(star_pos) == 3:
                try:
                    t["star_pos"] = [float(star_pos[0]), float(star_pos[1]), float(star_pos[2])]
                except (TypeError, ValueError):
                    pass
            if tel_state.get("max_jump_range") is not None:
                try:
                    jr = float(tel_state["max_jump_range"])
                    if jr > 0:
                        t["max_jump_range"] = round(jr, 2)
                except (TypeError, ValueError):
                    pass
            if tel_state.get("unladen_mass") is not None:
                try:
                    um = float(tel_state["unladen_mass"])
                    if um > 0:
                        t["unladen_mass"] = um
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fuel_capacity") is not None:
                try:
                    fc = float(tel_state["fuel_capacity"])
                    if fc > 0:
                        t["fuel_capacity"] = fc
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fuel_reserve_capacity") is not None:
                try:
                    fr = float(tel_state["fuel_reserve_capacity"])
                    if fr >= 0:
                        t["fuel_reserve_capacity"] = fr
                except (TypeError, ValueError):
                    pass
            if tel_state.get("cargo_count") is not None:
                try:
                    cc = float(tel_state["cargo_count"])
                    if cc >= 0:
                        t["cargo_count"] = cc
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fsd_booster_bonus") is not None:
                try:
                    bb = float(tel_state["fsd_booster_bonus"])
                    if bb >= 0:
                        t["fsd_booster_bonus"] = bb
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fsd_max_fuel") is not None:
                try:
                    mf = float(tel_state["fsd_max_fuel"])
                    if mf >= 0:
                        t["fsd_max_fuel"] = mf
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fsd_optimal_mass") is not None:
                try:
                    om = float(tel_state["fsd_optimal_mass"])
                    if om >= 0:
                        t["fsd_optimal_mass"] = om
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fsd_fuel_power") is not None:
                try:
                    fp = float(tel_state["fsd_fuel_power"])
                    if fp > 0:
                        t["fsd_fuel_power"] = fp
                except (TypeError, ValueError):
                    pass
            if tel_state.get("fuel_level") is not None:
                try:
                    fl = float(tel_state["fuel_level"])
                    if fl >= 0:
                        t["fuel_level"] = fl
                except (TypeError, ValueError):
                    pass
            if "is_supercharged" in tel_state or "fsd_supercharged" in tel_state:
                sc_val = tel_state["is_supercharged"] if "is_supercharged" in tel_state else tel_state.get("fsd_supercharged")
                t["is_supercharged"] = bool(sc_val)
            if "has_mkii_fsd" in tel_state:
                t["has_mkii_fsd"] = bool(tel_state.get("has_mkii_fsd"))
            if tel_state.get("current_jump_range") is not None:
                try:
                    cjr = float(tel_state["current_jump_range"])
                    if cjr > 0:
                        t["current_jump_range"] = round(cjr, 2)
                except (TypeError, ValueError):
                    pass
            if tel_state.get("laden_jump_range") is not None:
                try:
                    ljr = float(tel_state["laden_jump_range"])
                    if ljr > 0:
                        t["laden_jump_range"] = round(ljr, 2)
                except (TypeError, ValueError):
                    pass
            if tel_state.get("cargo_capacity") is not None:
                try:
                    cap = int(tel_state["cargo_capacity"])
                    if cap >= 0:
                        t["cargo_capacity"] = cap
                except (TypeError, ValueError):
                    pass
            self._recompute_telemetry_jump_ranges(t)
            if tel_state.get("ship_pad_size"):
                t["ship_pad_size"] = _normalize_pad_size(tel_state["ship_pad_size"])
            if tel_state.get("ship_type"):
                t["ship_type"] = str(tel_state["ship_type"])
            if tel_state.get("ship_name"):
                t["ship_name"] = str(tel_state["ship_name"])
            if tel_state.get("credits") is not None:
                try:
                    t["credits"] = max(0, int(tel_state["credits"]))
                except (TypeError, ValueError):
                    pass
            if tel_state.get("carrier_poi_system"):
                t["carrier_poi_system"] = str(tel_state["carrier_poi_system"]).strip()
            if tel_state.get("carrier_poi_name"):
                t["carrier_poi_name"] = str(tel_state["carrier_poi_name"]).strip()
            if isinstance(tel_state.get("known_pois"), list):
                t["known_pois"] = list(tel_state["known_pois"])

    def _get_current_hop(self, route: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(route, dict):
            return None
        hops = route.get("hops") or []
        for h in hops:
            if isinstance(h, dict) and h.get("status") == "current":
                return h
        for h in hops:
            if isinstance(h, dict) and h.get("status") == "pending":
                h["status"] = "current"
                return h
        return None

    def _recompute_route_progress(self, route: Optional[Dict[str, Any]]) -> None:
        if not isinstance(route, dict):
            return
        hops = route.get("hops") or []
        has_current = False
        for idx, h in enumerate(hops):
            h["index"] = idx + 1
            if h.get("status") == "current":
                if not has_current:
                    has_current = True
                else:
                    h["status"] = "pending"
        if not has_current:
            for h in hops:
                if h.get("status") == "pending":
                    h["status"] = "current"
                    has_current = True
                    break

        cur_hop = self._get_current_hop(route)
        if cur_hop is not None:
            route["current_hop_index"] = cur_hop.get("index", 1)
            if cur_hop.get("remaining_ly") is not None:
                route["remaining_ly"] = round(float(cur_hop["remaining_ly"]), 2)
        else:
            # All hops completed or empty
            route["current_hop_index"] = len(hops)
            if hops and all(h.get("status") == "completed" for h in hops):
                route["remaining_ly"] = 0.0
        route["total_hops"] = len(hops)

    def _push_hop_to_clipboard(self, route_type: Optional[str] = None) -> Optional[str]:
        with self._lock:
            rt = route_type or self._state.get("active_route_type")
            if rt not in VALID_ROUTE_TYPES:
                return None
            route = self._state["routes"].get(rt)
            cur = self._get_current_hop(route)
            if not cur:
                return None
            sys_name = str(cur.get("system") or "").strip()
            if not sys_name:
                return None
        try:
            copied = bool(self._clipboard_fn(sys_name))
        except Exception:
            copied = False
        if copied:
            with self._lock:
                self.last_copied_hop = sys_name
        return sys_name if copied else None

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            snap = copy.deepcopy(self._state)
            active_rt = snap.get("active_route_type")
            active_route = snap["routes"].get(active_rt) if active_rt in VALID_ROUTE_TYPES else None
            cur_hop = self._get_current_hop(active_route) if active_route else None
            snap["active_route_label"] = ROUTE_LABELS.get(active_rt, "None")
            snap["active_next_hop"] = cur_hop
            snap["last_copied_hop"] = self.last_copied_hop
            return snap

    # --- Spansh API Helpers ---

    def resolve_nearest_system(self, star_pos: List[float]) -> Optional[str]:
        if not isinstance(star_pos, list) or len(star_pos) != 3:
            return None
        try:
            code, payload = self._http_fn(
                "GET",
                f"{SPANSH_BASE_URL}/nearest",
                {"x": float(star_pos[0]), "y": float(star_pos[1]), "z": float(star_pos[2])},
                10.0,
            )
            if code >= 400 or not isinstance(payload, dict):
                return None
            sys_obj = payload.get("system")
            if isinstance(sys_obj, dict) and sys_obj.get("name"):
                return str(sys_obj["name"]).strip()
            if payload.get("name"):
                return str(payload["name"]).strip()
        except Exception as exc:
            logger.warning("Spansh nearest system lookup failed: %s", exc)
        return None

    def _submit_and_poll_spansh(
        self,
        endpoint_path: str,
        params: Dict[str, Any],
        timeout_sec: float = 30.0,
    ) -> Dict[str, Any]:
        url = f"{SPANSH_BASE_URL}/{endpoint_path.lstrip('/')}"
        code, submit_res = self._http_fn("POST", url, params, 15.0)
        if code >= 400:
            err_msg = submit_res.get("error") if isinstance(submit_res, dict) else str(submit_res)
            raise RuntimeError(err_msg or f"Spansh HTTP {code}")
        if not isinstance(submit_res, dict):
            raise RuntimeError("Invalid Spansh response payload.")
        if submit_res.get("error"):
            raise RuntimeError(str(submit_res["error"]))

        # Some mocked or immediate endpoints might return result directly
        if "result" in submit_res and submit_res.get("status", "").lower() in ("ok", "completed", "finished"):
            return submit_res["result"]

        job_id = submit_res.get("job") or submit_res.get("job_id")
        if not job_id:
            raise RuntimeError("Spansh did not return a job ID.")

        deadline = time.time() + max(2.0, float(timeout_sec))
        results_url = f"{SPANSH_BASE_URL}/results/{urllib.parse.quote(str(job_id))}"
        while time.time() < deadline:
            r_code, r_data = self._http_fn("GET", results_url, None, 15.0)
            if r_code >= 400:
                err_msg = r_data.get("error") if isinstance(r_data, dict) else str(r_data)
                raise RuntimeError(err_msg or f"Spansh poll HTTP {r_code}")
            if isinstance(r_data, dict):
                if r_data.get("error"):
                    raise RuntimeError(str(r_data["error"]))
                status_str = str(r_data.get("status") or "").strip().lower()
                if status_str in ("ok", "completed", "finished") or ("result" in r_data and status_str not in ("queued", "running")):
                    res = r_data.get("result")
                    if isinstance(res, dict):
                        return res
                    if isinstance(res, list):
                        return {"result": res}
                    return r_data
            time.sleep(self._poll_interval_sec)

        raise TimeoutError(f"Spansh job {job_id} timed out.")

    def _query_spansh_with_nearest_fallback(
        self,
        endpoint_path: str,
        params: Dict[str, Any],
        source_param_key: str = "from",
        timeout_sec: float = 30.0,
    ) -> Tuple[Dict[str, Any], str]:
        """Executes a Spansh route query, falling back to /nearest via StarPos if source is unmapped."""
        orig_source = str(params.get(source_param_key) or "").strip()
        try:
            res = self._submit_and_poll_spansh(endpoint_path, params, timeout_sec=timeout_sec)
            return res, orig_source
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                raise
            star_pos = self.telemetry.get("star_pos")
            if isinstance(star_pos, list) and len(star_pos) == 3:
                nearest = self.resolve_nearest_system(star_pos)
                if nearest and nearest.lower() != orig_source.lower():
                    logger.info(
                        "Spansh fallback: '%s' -> nearest mapped system '%s' (%s)",
                        orig_source,
                        nearest,
                        exc,
                    )
                    retry_params = dict(params)
                    retry_params[source_param_key] = nearest
                    res = self._submit_and_poll_spansh(endpoint_path, retry_params, timeout_sec=timeout_sec)
                    return res, nearest
            raise

    # --- Plotter 1: Neutron Superhighway ---

    @staticmethod
    def _count_remaining_resolved_neutron_hops(route: Optional[Dict[str, Any]]) -> int:
        if not isinstance(route, dict):
            return 999
        hops = route.get("hops") or []
        spine_idx = None
        for idx, h in enumerate(hops):
            if isinstance(h, dict) and h.get("is_macro_spine"):
                spine_idx = idx
                break
        if spine_idx is None:
            return 999
        return sum(1 for h in hops[:spine_idx] if isinstance(h, dict) and h.get("status") != "completed")

    def _build_galaxy_plotter_params(
        self,
        source: str,
        destination: str,
        safe_laden_range: float,
        supercharge_multiplier: int,
        tel: Dict[str, Any],
        is_supercharged: bool = False,
    ) -> Dict[str, Any]:
        """
        Builds Spansh /api/generic/route parameters using constant-laden-mass scaling so every
        planned jump stays strictly within the ship's full-tank laden range while preserving real
        fuel tank consumption and automatic KGBFOAM refuel stops.
        """
        r_safe = max(5.0, float(safe_laden_range))
        tank_real = float(tel.get("fuel_capacity") or 0.0)
        if tank_real <= 0:
            tank_real = 32.0
        res_real = max(0.0, float(tel.get("fuel_reserve_capacity") or 0.63))
        f_max = float(tel.get("fsd_max_fuel") or 0.0)
        if f_max <= 0:
            f_max = min(tank_real, 5.0)
        booster = max(0.0, float(tel.get("fsd_booster_bonus") or 0.0))
        if booster >= r_safe * 0.85:
            booster = 0.0
        p = float(tel.get("fsd_fuel_power") or 2.5)
        p = max(1.5, min(3.5, p))

        u_mass = float(tel.get("unladen_mass") or 0.0)
        c_cap = max(0.0, float(tel.get("cargo_capacity") or 0.0))
        m_laden = (u_mass + c_cap + tank_real + res_real) if u_mass > 0 else 500.0
        opt_mass = float(tel.get("fsd_optimal_mass") or 0.0)
        if opt_mass <= 0:
            opt_mass = m_laden * 4.0

        m_virt = m_laden * NEUTRON_CONSTANT_MASS_SCALE
        opt_virt = opt_mass * NEUTRON_CONSTANT_MASS_SCALE
        m_full_virt = m_virt + tank_real + res_real
        base_safe = max(1.0, r_safe - booster)
        ratio = base_safe / (opt_virt / m_full_virt)
        fuel_mult = f_max / (ratio ** p)

        return {
            "source": source,
            "destination": destination,
            "cargo": 0,
            "is_supercharged": 1 if is_supercharged else 0,
            "use_supercharge": 1,
            "use_injections": 0,
            "exclude_secondary": 1,
            "refuel_every_scoopable": 0,
            "fuel_power": round(p, 4),
            "fuel_multiplier": round(fuel_mult, 8),
            "optimal_mass": round(opt_virt, 2),
            "base_mass": round(m_virt, 2),
            "tank_size": round(tank_real, 2),
            "internal_tank_size": round(res_real, 3),
            "max_fuel_per_jump": round(f_max, 3),
            "range_boost": round(booster, 2),
            "supercharge_multiplier": int(supercharge_multiplier),
            "algorithm": "optimistic",
        }

    @staticmethod
    def _parse_galaxy_plotter_jumps(
        raw_jumps: List[Dict[str, Any]],
        remaining_offset_ly: float = 0.0,
    ) -> List[Dict[str, Any]]:
        hops: List[Dict[str, Any]] = []
        for idx, j in enumerate(raw_jumps):
            if not isinstance(j, dict):
                continue
            sys_name = str(j.get("name") or j.get("system") or "").strip()
            if not sys_name:
                continue
            dist_ly = round(float(j.get("distance") or j.get("distance_jumped") or 0.0), 2)
            rem_raw = j.get("distance_to_destination")
            if rem_raw is None:
                rem_raw = j.get("distance_left")
            rem_ly = round(max(0.0, float(rem_raw or 0.0) + float(remaining_offset_ly or 0.0)), 2)

            has_n = bool(j.get("has_neutron") or j.get("is_neutron") or j.get("neutron_star"))
            must_ref = bool(j.get("must_refuel"))
            is_scoop = bool(j.get("is_scoopable"))
            if has_n:
                star_type = "neutron"
                star_cls = "Neutron"
            elif must_ref or is_scoop:
                star_type = "fuel"
                star_cls = "Fuel (Refuel)" if must_ref else "Fuel (KGBFOAM)"
            else:
                star_type = "standard"
                star_cls = "Standard"

            fuel_in_tank = None
            if j.get("fuel_in_tank") is not None:
                try:
                    fuel_in_tank = round(float(j["fuel_in_tank"]), 2)
                except (TypeError, ValueError):
                    pass
            fuel_used = None
            if j.get("fuel_used") is not None:
                try:
                    fuel_used = round(float(j["fuel_used"]), 2)
                except (TypeError, ValueError):
                    pass

            hops.append({
                "index": len(hops) + 1,
                "system": sys_name,
                "status": "pending",
                "star_type": star_type,
                "star_class": star_cls,
                "is_neutron": star_type == "neutron",
                "is_fuel_star": star_type == "fuel",
                "is_scoopable": is_scoop,
                "must_refuel": must_ref,
                "is_macro_spine": False,
                "fuel_in_tank": fuel_in_tank,
                "fuel_used": fuel_used,
                "distance_ly": dist_ly,
                "remaining_ly": rem_ly,
                "jumps_to_next": 0 if idx == 0 else 1,
            })
        return hops

    @staticmethod
    def _recompute_neutron_totals(route_obj: Dict[str, Any]) -> None:
        hops = route_obj.get("hops") or []
        route_obj["total_jumps"] = sum(int(h.get("jumps_to_next") or 1) for h in hops[1:]) if len(hops) > 1 else 0
        resolved_cnt = sum(1 for h in hops if not h.get("is_macro_spine"))
        spine_cnt = sum(1 for h in hops if h.get("is_macro_spine"))
        route_obj["resolved_hop_count"] = resolved_cnt
        route_obj["macro_spine_remaining"] = spine_cnt
        if spine_cnt == 0 and route_obj.get("routing_mode") == "galaxy_rolling":
            route_obj["routing_mode"] = "galaxy_exact"

    def expand_neutron_window(self, sync: bool = False) -> Dict[str, Any]:
        """Expands the next ~4,000 LY macro-spine segment of a rolling Neutron route via /api/generic/route."""
        with self._lock:
            n_route = self._state["routes"].get("neutron")
            if not isinstance(n_route, dict) or not n_route.get("hops"):
                return {"success": False, "reason": "no_neutron_route"}
            if n_route.get("routing_mode") != "galaxy_rolling":
                return {"success": False, "reason": "not_rolling"}
            if self._expanding_neutron:
                return {"success": False, "reason": "already_expanding"}

            hops = n_route["hops"]
            spine_start_idx = None
            for idx, h in enumerate(hops):
                if isinstance(h, dict) and h.get("is_macro_spine"):
                    spine_start_idx = idx
                    break
            if spine_start_idx is None or spine_start_idx < 1:
                return {"success": False, "reason": "no_macro_spine"}

            anchor_hop = hops[spine_start_idx - 1]
            rem_total = sum(float(h.get("distance_ly") or 0.0) for h in hops[spine_start_idx:])
            if rem_total <= NEUTRON_DIRECT_GALAXY_MAX_LY:
                next_anchor_idx = len(hops) - 1
            else:
                acc_ly = 0.0
                next_anchor_idx = spine_start_idx
                for idx in range(spine_start_idx, len(hops)):
                    step_d = float(hops[idx].get("distance_ly") or 0.0)
                    if idx > spine_start_idx and (acc_ly + step_d) > NEUTRON_DIRECT_GALAXY_MAX_LY:
                        break
                    acc_ly += step_d
                    next_anchor_idx = idx
                    if acc_ly >= NEUTRON_ROLLING_WINDOW_LY:
                        break

            next_anchor_hop = hops[next_anchor_idx]
            is_final_segment = next_anchor_idx >= len(hops) - 1
            anchor_rem = 0.0 if is_final_segment else float(next_anchor_hop.get("remaining_ly") or 0.0)
            anchor_sys = str(anchor_hop.get("system") or "").strip()
            next_anchor_sys = str(next_anchor_hop.get("system") or "").strip()
            anchor_is_neutron = bool(anchor_hop.get("is_neutron"))
            next_anchor_is_neutron = bool(next_anchor_hop.get("is_neutron"))
            route_stamp = n_route.get("updated_at")
            safe_rng = float(n_route.get("safe_jump_range") or (n_route.get("query_params") or {}).get("range") or 35.0)
            mult = int(n_route.get("supercharge_multiplier") or (n_route.get("query_params") or {}).get("supercharge_multiplier") or 4)
            tel_copy = dict(self._state["telemetry"])
            self._expanding_neutron = True

        def _worker() -> Dict[str, Any]:
            snap_to_notify = None
            try:
                g_params = self._build_galaxy_plotter_params(
                    source=anchor_sys,
                    destination=next_anchor_sys,
                    safe_laden_range=safe_rng,
                    supercharge_multiplier=mult,
                    tel=tel_copy,
                    is_supercharged=anchor_is_neutron,
                )
                g_res = self._submit_and_poll_spansh("generic/route", g_params, timeout_sec=35.0)
                g_jumps = g_res.get("jumps") or []
                if not isinstance(g_jumps, list) or len(g_jumps) < 2:
                    return {"success": False, "reason": "empty_galaxy_response"}

                new_resolved = self._parse_galaxy_plotter_jumps(g_jumps, remaining_offset_ly=anchor_rem)
                if len(new_resolved) < 2:
                    return {"success": False, "reason": "insufficient_hops"}
                if not is_final_segment and next_anchor_is_neutron:
                    new_resolved[-1]["is_neutron"] = True
                    new_resolved[-1]["star_type"] = "neutron"
                    new_resolved[-1]["star_class"] = "Neutron"

                with self._lock:
                    cur_route = self._state["routes"].get("neutron")
                    if not isinstance(cur_route, dict) or cur_route.get("updated_at") != route_stamp:
                        return {"success": False, "reason": "route_changed"}
                    cur_hops = cur_route.get("hops") or []
                    cur_spine_idx = None
                    for idx, h in enumerate(cur_hops):
                        if isinstance(h, dict) and h.get("is_macro_spine"):
                            cur_spine_idx = idx
                            break
                    if cur_spine_idx is None:
                        return {"success": False, "reason": "no_macro_spine"}
                    if cur_spine_idx < 1 or str(cur_hops[cur_spine_idx - 1].get("system") or "").strip().lower() != anchor_sys.lower():
                        return {"success": False, "reason": "anchor_moved"}
                    prev_cur_hop = self._get_current_hop(cur_route)
                    prev_cur_sys = str((prev_cur_hop or {}).get("system") or "").strip().lower()
                    cur_next_idx = None
                    for idx in range(cur_spine_idx, len(cur_hops)):
                        if str(cur_hops[idx].get("system") or "").strip().lower() == next_anchor_sys.lower():
                            cur_next_idx = idx
                            break
                    if cur_next_idx is None:
                        cur_next_idx = min(next_anchor_idx, len(cur_hops) - 1)

                    cur_route["hops"] = cur_hops[:cur_spine_idx] + new_resolved[1:] + cur_hops[cur_next_idx + 1:]
                    self._recompute_neutron_totals(cur_route)
                    self._recompute_route_progress(cur_route)
                    new_cur_hop = self._get_current_hop(cur_route)
                    new_cur_sys = str((new_cur_hop or {}).get("system") or "").strip().lower()
                    should_copy_hop = (
                        self._state.get("active_route_type") == "neutron"
                        and bool(new_cur_sys)
                        and new_cur_sys != prev_cur_sys
                    )
                    self._save_state()
                    cb = self._on_route_updated
                if should_copy_hop:
                    self._push_hop_to_clipboard("neutron")
                if cb is not None:
                    snap_to_notify = self.get_snapshot()
                    try:
                        cb(snap_to_notify)
                    except Exception as cb_exc:
                        logger.debug("Neutron expansion callback failed: %s", cb_exc)
                return {"success": True, "added_hops": len(new_resolved) - 1}
            except Exception as exc:
                logger.warning("Rolling Neutron window expansion failed (%s -> %s): %s", anchor_sys, next_anchor_sys, exc)
                return {"success": False, "error": str(exc)}
            finally:
                with self._lock:
                    self._expanding_neutron = False

        if sync:
            return _worker()
        threading.Thread(target=_worker, daemon=True, name="NeutronWindowExpand").start()
        return {"success": True, "started": True}

    def _find_on_course_refuel_star(
        self,
        target_next_sys: str,
        current_sys: str,
        current_star_pos: Optional[List[float]],
        max_first_leg_ly: float,
        max_unboosted_ly: float,
    ) -> Optional[Dict[str, Any]]:
        """Finds the closest KGBFOAM primary star to `target_next_sys` reachable in 1 jump from `current_star_pos`."""
        payload = {
            "filters": {
                "distance": {"min": 1, "max": round(max(10.0, float(max_unboosted_ly)), 2)},
                "is_main_star": {"value": True},
                "subtype": {"value": list(_KGBFOAM_SPANSH_SUBTYPES)},
            },
            "sort": [{"distance": {"direction": "asc"}}],
            "size": 15,
            "reference_system": target_next_sys,
        }
        try:
            code, body = self._http_fn("POST", f"{SPANSH_BASE_URL}/bodies/search", payload, 10.0)
        except Exception as exc:
            logger.warning("Spansh /bodies/search refuel lookup failed for '%s': %s", target_next_sys, exc)
            return None
        if code >= 400 or not isinstance(body, dict):
            return None
        results = body.get("results") or []
        if not isinstance(results, list):
            return None

        cur_low = str(current_sys or "").strip().lower()
        nxt_low = str(target_next_sys or "").strip().lower()
        has_pos = isinstance(current_star_pos, list) and len(current_star_pos) == 3
        if has_pos:
            try:
                cx, cy, cz = float(current_star_pos[0]), float(current_star_pos[1]), float(current_star_pos[2])
            except (TypeError, ValueError):
                has_pos = False

        for row in results:
            if not isinstance(row, dict):
                continue
            sys_name = str(row.get("system_name") or row.get("name") or "").strip()
            if not sys_name:
                continue
            sys_low = sys_name.lower()
            if sys_low in (cur_low, nxt_low):
                continue
            try:
                d_to_next = float(row.get("distance") or 0.0)
            except (TypeError, ValueError):
                continue
            if d_to_next < 0.5 or d_to_next > float(max_unboosted_ly):
                continue

            d_from_cur: Optional[float] = None
            if has_pos and row.get("system_x") is not None and row.get("system_y") is not None and row.get("system_z") is not None:
                try:
                    dx = float(row["system_x"]) - cx
                    dy = float(row["system_y"]) - cy
                    dz = float(row["system_z"]) - cz
                    d_from_cur = math.sqrt(dx * dx + dy * dy + dz * dz)
                except (TypeError, ValueError):
                    d_from_cur = None
            if d_from_cur is not None and d_from_cur > float(max_first_leg_ly):
                continue

            subtype = str(row.get("subtype") or "").strip()
            sc_char = subtype[:1].upper() if subtype else ""
            star_cls = sc_char if sc_char in KGBFOAM_CLASSES else "Fuel"
            return {
                "system": sys_name,
                "star_class": star_cls,
                "subtype": subtype or f"Class {star_cls}",
                "distance_from_current": round(d_from_cur if d_from_cur is not None else float(max_unboosted_ly), 2),
                "distance_to_next": round(d_to_next, 2),
            }
        return None

    def inject_live_refuel_stop(self, sync: bool = False) -> Dict[str, Any]:
        """Injects an on-course KGBFOAM refuel stop immediately ahead of the next hop when live fuel is low."""
        with self._lock:
            if self._state.get("active_route_type") != "neutron":
                return {"success": False, "reason": "neutron_not_active"}
            n_route = self._state["routes"].get("neutron")
            if not isinstance(n_route, dict) or not n_route.get("hops"):
                return {"success": False, "reason": "no_neutron_route"}
            if self._injecting_refuel:
                return {"success": False, "reason": "already_injecting"}

            hops = n_route["hops"]
            cur_idx = None
            for idx, h in enumerate(hops):
                if isinstance(h, dict) and h.get("status") != "completed":
                    cur_idx = idx
                    break
            if cur_idx is None:
                return {"success": False, "reason": "route_completed"}
            upcoming_chk = hops[cur_idx:]
            f_lvl_chk = float(self._state["telemetry"].get("fuel_level") or 0.0)
            f_max_chk = float(self._state["telemetry"].get("fsd_max_fuel") or 5.0)
            has_fuel_soon = bool(upcoming_chk[0].get("must_refuel") or upcoming_chk[0].get("is_fuel_star")) or (
                len(upcoming_chk) >= 2
                and bool(upcoming_chk[1].get("must_refuel"))
                and (f_lvl_chk <= 0 or f_lvl_chk >= f_max_chk * 1.5)
            )
            if has_fuel_soon:
                return {"success": False, "reason": "fuel_stop_already_upcoming"}

            tel = dict(self._state["telemetry"])
            next_hop = hops[cur_idx]
            next_sys = str(next_hop.get("system") or "").strip()
            if not next_sys:
                return {"success": False, "reason": "missing_next_system"}
            current_sys = str(tel.get("star_system") or "").strip()
            current_star_pos = list(tel["star_pos"]) if isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3 else None
            safe_rng = float(
                n_route.get("safe_jump_range")
                or (n_route.get("query_params") or {}).get("range")
                or tel.get("laden_jump_range")
                or tel.get("current_jump_range")
                or 35.0
            )
            mult = int(n_route.get("supercharge_multiplier") or (n_route.get("query_params") or {}).get("supercharge_multiplier") or 4)
            current_is_neutron = bool(tel.get("is_supercharged")) or (cur_idx > 0 and bool(hops[cur_idx - 1].get("is_neutron")))
            max_first_leg_ly = (safe_rng * mult) if current_is_neutron else safe_rng
            fuel_level = float(tel.get("fuel_level") or 0.0)
            fuel_cap = float(tel.get("fuel_capacity") or 0.0)
            fuel_pct = round((fuel_level / fuel_cap) * 100.0, 1) if fuel_cap > 0 else 0.0
            route_stamp = n_route.get("updated_at")
            self._injecting_refuel = True

        def _worker() -> Dict[str, Any]:
            injected_info: Optional[Dict[str, Any]] = None
            cb_route = None
            cb_refuel = None
            try:
                cand = self._find_on_course_refuel_star(
                    target_next_sys=next_sys,
                    current_sys=current_sys,
                    current_star_pos=current_star_pos,
                    max_first_leg_ly=max_first_leg_ly,
                    max_unboosted_ly=safe_rng,
                )
                if not cand:
                    return {"success": False, "reason": "no_reachable_refuel_star"}

                with self._lock:
                    cur_route = self._state["routes"].get("neutron")
                    if not isinstance(cur_route, dict) or cur_route.get("updated_at") != route_stamp:
                        return {"success": False, "reason": "route_changed"}
                    cur_hops = cur_route.get("hops") or []
                    insert_idx = None
                    for idx, h in enumerate(cur_hops):
                        if (
                            isinstance(h, dict)
                            and h.get("status") != "completed"
                            and str(h.get("system") or "").strip().lower() == next_sys.lower()
                        ):
                            insert_idx = idx
                            break
                    if insert_idx is None:
                        return {"success": False, "reason": "next_hop_already_passed"}
                    chk_slice = cur_hops[insert_idx:]
                    if bool(chk_slice[0].get("must_refuel") or chk_slice[0].get("is_fuel_star")) or (
                        len(chk_slice) >= 2 and bool(chk_slice[1].get("must_refuel"))
                    ):
                        return {"success": False, "reason": "fuel_stop_already_upcoming"}

                    target_hop = cur_hops[insert_idx]
                    rem_after = round(float(target_hop.get("remaining_ly") or 0.0) + float(cand["distance_to_next"]), 2)
                    refuel_hop = {
                        "index": insert_idx + 1,
                        "system": cand["system"],
                        "status": "current",
                        "star_type": "fuel",
                        "star_class": f"Fuel ({cand['star_class']} — Refuel)",
                        "is_neutron": False,
                        "is_fuel_star": True,
                        "is_scoopable": True,
                        "must_refuel": True,
                        "auto_refuel_inserted": True,
                        "is_macro_spine": False,
                        "distance_ly": cand["distance_from_current"],
                        "remaining_ly": rem_after,
                        "jumps_to_next": 1,
                    }
                    target_hop["status"] = "pending"
                    target_hop["distance_ly"] = cand["distance_to_next"]
                    cur_hops.insert(insert_idx, refuel_hop)
                    cur_route["auto_refuel_active"] = True
                    self._recompute_neutron_totals(cur_route)
                    self._recompute_route_progress(cur_route)
                    self._save_state()
                    cb_route = self._on_route_updated
                    cb_refuel = self._on_refuel_injected
                    injected_info = {
                        "system": cand["system"],
                        "star_class": cand["star_class"],
                        "subtype": cand["subtype"],
                        "distance_ly": cand["distance_from_current"],
                        "distance_to_next": cand["distance_to_next"],
                        "next_hop": next_sys,
                        "fuel_level": fuel_level,
                        "fuel_capacity": fuel_cap,
                        "fuel_pct": fuel_pct,
                    }

                self._push_hop_to_clipboard("neutron")
                if cb_route is not None:
                    try:
                        cb_route(self.get_snapshot())
                    except Exception as cb_exc:
                        logger.debug("Refuel route update callback failed: %s", cb_exc)
                if cb_refuel is not None and injected_info is not None:
                    try:
                        cb_refuel(injected_info)
                    except Exception as rf_exc:
                        logger.debug("Refuel callout callback failed: %s", rf_exc)
                return {"success": True, **injected_info}
            except Exception as exc:
                logger.warning("Live refuel stop injection failed: %s", exc)
                return {"success": False, "error": str(exc)}
            finally:
                with self._lock:
                    self._injecting_refuel = False

        if sync:
            return _worker()
        threading.Thread(target=_worker, daemon=True, name="NeutronAutoRefuel").start()
        return {"success": True, "started": True}

    def plot_neutron_route(
        self,
        destination: str,
        source: Optional[str] = None,
        jump_range: Optional[float] = None,
        efficiency: int = 60,
        set_active: bool = True,
        supercharge_multiplier: Optional[int] = None,
    ) -> Dict[str, Any]:
        dest_clean = str(destination or "").strip()
        if not dest_clean:
            return {"success": False, "error": "Destination star system is required."}

        with self._lock:
            tel = dict(self._state["telemetry"])
        src_clean = str(source or tel.get("star_system") or "").strip()
        if not src_clean and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_clean = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_clean:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}

        rng = float(
            jump_range
            or tel.get("laden_jump_range")
            or tel.get("current_jump_range")
            or tel.get("max_jump_range")
            or 35.0
        )
        safe_rng = round(max(5.0, rng - NEUTRON_RANGE_SAFETY_BUFFER_LY), 2)
        eff = max(1, min(100, int(efficiency or 60)))
        try:
            explicit_mult = int(supercharge_multiplier) if supercharge_multiplier is not None else 0
        except (TypeError, ValueError):
            explicit_mult = 0
        mult = explicit_mult if explicit_mult > 0 else _detect_supercharge_multiplier(
            str(tel.get("ship_type") or ""),
            str(tel.get("ship_name") or ""),
            has_mkii_fsd=bool(tel.get("has_mkii_fsd")),
        )

        params = {
            "from": src_clean,
            "to": dest_clean,
            "range": safe_rng,
            "efficiency": eff,
            "supercharge_multiplier": mult,
        }
        try:
            result, resolved_source = self._query_spansh_with_nearest_fallback("route", params, source_param_key="from")
        except Exception as exc:
            return {"success": False, "error": f"Spansh Neutron Plotter error: {exc}"}

        raw_jumps = result.get("system_jumps") or result.get("jumps") or []
        if not isinstance(raw_jumps, list) or not raw_jumps:
            return {"success": False, "error": "Spansh returned no jumps for that Neutron route."}

        total_dist = float(result.get("distance") or result.get("total_distance") or 0.0)
        if total_dist <= 0:
            total_dist = sum(float(j.get("distance_jumped") or j.get("distance") or 0.0) for j in raw_jumps if isinstance(j, dict))

        cur_sys_low = str(tel.get("star_system") or resolved_source).strip().lower()
        spine_hops: List[Dict[str, Any]] = []
        total_jump_count = 0
        for idx, j in enumerate(raw_jumps):
            if not isinstance(j, dict):
                continue
            sys_name = str(j.get("system") or j.get("name") or "").strip()
            dist_ly = round(float(j.get("distance_jumped") or j.get("distance") or 0.0), 2)
            rem_ly = j.get("distance_left")
            if rem_ly is None:
                rem_ly = max(0.0, total_dist - sum(h["distance_ly"] for h in spine_hops) - dist_ly)
            rem_ly = round(float(rem_ly), 2)
            is_neutron = bool(j.get("neutron_star") or j.get("is_neutron"))
            star_cls = str(j.get("star_class") or j.get("type") or "").strip()
            star_type = _extract_star_type(star_cls, is_neutron)
            jumps_step = int(j.get("jumps") or (0 if idx == 0 else 1))
            total_jump_count += jumps_step

            status = "pending"
            if idx == 0 and sys_name.lower() == cur_sys_low:
                status = "completed"
            spine_hops.append({
                "index": len(spine_hops) + 1,
                "system": sys_name,
                "status": status,
                "star_type": star_type,
                "star_class": star_cls or ("Neutron" if is_neutron else "Standard"),
                "is_neutron": star_type == "neutron",
                "is_fuel_star": star_type == "fuel",
                "must_refuel": False,
                "is_macro_spine": True,
                "distance_ly": dist_ly,
                "remaining_ly": rem_ly,
                "jumps_to_next": jumps_step,
            })

        hops: List[Dict[str, Any]] = []
        routing_mode = "spansh_spine"
        timed_out_refinement = False
        if len(spine_hops) >= 2:
            if total_dist <= NEUTRON_DIRECT_GALAXY_MAX_LY:
                anchor_idx = len(spine_hops) - 1
            else:
                acc_ly = 0.0
                anchor_idx = 1
                for idx in range(1, len(spine_hops)):
                    step_d = float(spine_hops[idx].get("distance_ly") or 0.0)
                    if idx > 1 and (acc_ly + step_d) > NEUTRON_DIRECT_GALAXY_MAX_LY:
                        break
                    acc_ly += step_d
                    anchor_idx = idx
                    if acc_ly >= NEUTRON_INITIAL_ROLLING_WINDOW_LY:
                        break

            anchor_hop = spine_hops[anchor_idx]
            is_full_route = anchor_idx >= len(spine_hops) - 1
            anchor_rem = 0.0 if is_full_route else float(anchor_hop.get("remaining_ly") or 0.0)
            start_supercharged = bool(tel.get("is_supercharged")) or bool(spine_hops[0].get("is_neutron"))
            try:
                g_params = self._build_galaxy_plotter_params(
                    source=spine_hops[0]["system"],
                    destination=anchor_hop["system"],
                    safe_laden_range=safe_rng,
                    supercharge_multiplier=mult,
                    tel=tel,
                    is_supercharged=start_supercharged,
                )
                g_res = self._submit_and_poll_spansh("generic/route", g_params, timeout_sec=18.0)
                g_jumps = g_res.get("jumps") or []
                if isinstance(g_jumps, list) and len(g_jumps) >= 2:
                    resolved_hops = self._parse_galaxy_plotter_jumps(g_jumps, remaining_offset_ly=anchor_rem)
                    if len(resolved_hops) >= 2:
                        if spine_hops[0].get("is_neutron"):
                            resolved_hops[0]["is_neutron"] = True
                            resolved_hops[0]["star_type"] = "neutron"
                            resolved_hops[0]["star_class"] = "Neutron"
                        if not is_full_route and anchor_hop.get("is_neutron"):
                            resolved_hops[-1]["is_neutron"] = True
                            resolved_hops[-1]["star_type"] = "neutron"
                            resolved_hops[-1]["star_class"] = "Neutron"
                        if resolved_hops[0]["system"].lower() == cur_sys_low:
                            resolved_hops[0]["status"] = "completed"
                        hops = resolved_hops + copy.deepcopy(spine_hops[anchor_idx + 1:])
                        routing_mode = "galaxy_exact" if is_full_route else "galaxy_rolling"
            except TimeoutError as exc:
                logger.info("Initial Galaxy Plotter refinement timed out; retrying in background (%s)", exc)
                timed_out_refinement = True
            except Exception as exc:
                logger.info("Galaxy Plotter refinement unavailable, using Spansh spine (%s)", exc)

        if not hops:
            if timed_out_refinement and len(spine_hops) >= 2:
                spine_hops[0]["is_macro_spine"] = False
                for sh in spine_hops[1:]:
                    sh["is_macro_spine"] = True
                hops = spine_hops
                routing_mode = "galaxy_rolling"
            else:
                for sh in spine_hops:
                    sh["is_macro_spine"] = False
                hops = spine_hops
                routing_mode = "spansh_spine"

        resolved_cnt = sum(1 for h in hops if not h.get("is_macro_spine"))
        spine_cnt = sum(1 for h in hops if h.get("is_macro_spine"))
        calc_total_jumps = (
            sum(int(h.get("jumps_to_next") or 1) for h in hops[1:])
            if routing_mode != "spansh_spine"
            else (total_jump_count or max(0, len(hops) - 1))
        )

        route_obj = {
            "route_type": "neutron",
            "routing_mode": routing_mode,
            "start_system": resolved_source or (hops[0]["system"] if hops else src_clean),
            "destination_system": dest_clean,
            "input_jump_range": round(rng, 2),
            "safe_jump_range": safe_rng,
            "supercharge_multiplier": mult,
            "max_boosted_ly": round(safe_rng * mult, 1),
            "resolved_hop_count": resolved_cnt,
            "macro_spine_remaining": spine_cnt,
            "total_jumps": calc_total_jumps,
            "total_hops": len(hops),
            "total_distance_ly": round(total_dist, 2),
            "remaining_ly": round(total_dist, 2),
            "query_params": params,
            "updated_at": time.time(),
            "hops": hops,
        }
        self._recompute_route_progress(route_obj)

        copied_sys = None
        with self._lock:
            self._state["routes"]["neutron"] = route_obj
            if set_active:
                self._state["active_route_type"] = "neutron"
            self._save_state()
        if set_active:
            copied_sys = self._push_hop_to_clipboard("neutron")
        if timed_out_refinement:
            self.expand_neutron_window(sync=False)

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "neutron",
            "routing_mode": routing_mode,
            "start_system": route_obj["start_system"],
            "destination_system": route_obj["destination_system"],
            "safe_jump_range": safe_rng,
            "max_boosted_ly": route_obj["max_boosted_ly"],
            "total_hops": len(hops),
            "total_jumps": route_obj["total_jumps"],
            "remaining_ly": route_obj["remaining_ly"],
            "next_hop": cur_hop["system"] if cur_hop else None,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
        }

    def import_spansh_neutron_route(
        self,
        raw_text: str,
        filename: str = "",
        set_active: bool = True,
    ) -> Dict[str, Any]:
        """Imports a Spansh Neutron Plotter route from exported CSV or JSON text."""
        text = str(raw_text or "").lstrip("\ufeff").strip()
        if not text:
            return {"success": False, "error": "Empty Spansh file."}

        fname_low = str(filename or "").strip().lower()
        is_json = fname_low.endswith(".json") or text.startswith("{") or text.startswith("[")
        raw_rows: List[Dict[str, Any]] = []
        json_meta: Dict[str, Any] = {}

        if is_json:
            try:
                parsed = json.loads(text)
            except Exception as exc:
                return {"success": False, "error": f"Invalid Spansh JSON: {exc}"}
            if isinstance(parsed, dict):
                res_obj = parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed
                json_meta = res_obj if isinstance(res_obj, dict) else {}
                cand_list = (
                    res_obj.get("system_jumps")
                    or res_obj.get("jumps")
                    or res_obj.get("hops")
                    or []
                )
                if isinstance(cand_list, list):
                    raw_rows = [r for r in cand_list if isinstance(r, dict)]
            elif isinstance(parsed, list):
                raw_rows = [r for r in parsed if isinstance(r, dict)]
        else:
            try:
                reader = csv.DictReader(io.StringIO(text))
                for row in reader:
                    if isinstance(row, dict):
                        norm_row = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
                        raw_rows.append(norm_row)
            except Exception as exc:
                return {"success": False, "error": f"Invalid Spansh CSV: {exc}"}

        if not raw_rows:
            return {"success": False, "error": "No route hops found in Spansh import."}

        def _pick(row: Dict[str, Any], *keys: str) -> Any:
            low_map = {str(k).strip().lower(): v for k, v in row.items()}
            for k in keys:
                val = low_map.get(k.lower())
                if val not in (None, ""):
                    return val
            return None

        def _to_float(val: Any, default: Optional[float] = None) -> Optional[float]:
            if val in (None, ""):
                return default
            try:
                return float(str(val).replace(",", "").strip())
            except (TypeError, ValueError):
                return default

        def _to_bool(val: Any) -> bool:
            if isinstance(val, bool):
                return val
            s = str(val or "").strip().lower()
            return s in ("1", "true", "yes", "y")

        with self._lock:
            tel = dict(self._state["telemetry"])
        cur_sys_low = str(tel.get("star_system") or "").strip().lower()

        hops: List[Dict[str, Any]] = []
        total_jump_count = 0
        for idx, row in enumerate(raw_rows):
            sys_name = str(_pick(row, "system", "name", "system name") or "").strip()
            if not sys_name:
                continue
            dist_ly = round(_to_float(_pick(row, "distance_jumped", "distance", "distance to arrival", "jump dist"), 0.0) or 0.0, 2)
            rem_raw = _to_float(_pick(row, "distance_left", "remaining_ly", "distance remaining", "remaining"), None)
            is_neutron = _to_bool(_pick(row, "neutron_star", "is_neutron", "neutron star", "neutron"))
            star_cls = str(_pick(row, "star_class", "star class", "type") or "").strip()
            star_type = _extract_star_type(star_cls, is_neutron)
            jumps_raw = _to_float(_pick(row, "jumps"), None)
            jumps_step = int(jumps_raw) if jumps_raw is not None else (0 if idx == 0 else 1)
            total_jump_count += jumps_step

            status = "pending"
            if idx == 0 and cur_sys_low and sys_name.lower() == cur_sys_low:
                status = "completed"
            hops.append({
                "index": len(hops) + 1,
                "system": sys_name,
                "status": status,
                "star_type": star_type,
                "star_class": star_cls or ("Neutron" if is_neutron else "Standard"),
                "is_neutron": star_type == "neutron",
                "is_fuel_star": star_type == "fuel",
                "distance_ly": dist_ly,
                "remaining_ly": round(rem_raw, 2) if rem_raw is not None else None,
                "jumps_to_next": jumps_step,
            })

        if not hops:
            return {"success": False, "error": "No valid star systems found in Spansh import."}

        total_dist = _to_float(json_meta.get("distance") or json_meta.get("total_distance"), None)
        if total_dist is None or total_dist <= 0:
            if hops[0].get("remaining_ly") is not None and hops[0]["remaining_ly"] > 0:
                total_dist = float(hops[0]["remaining_ly"])
            else:
                total_dist = sum(float(h.get("distance_ly") or 0.0) for h in hops)

        running_rem = total_dist
        for h in hops:
            if h.get("remaining_ly") is None:
                running_rem = max(0.0, running_rem - float(h.get("distance_ly") or 0.0))
                h["remaining_ly"] = round(running_rem, 2)

        start_sys = hops[0]["system"]
        dest_clean = hops[-1]["system"]
        route_obj = {
            "route_type": "neutron",
            "start_system": start_sys,
            "destination_system": dest_clean,
            "total_jumps": total_jump_count or max(0, len(hops) - 1),
            "total_hops": len(hops),
            "total_distance_ly": round(float(total_dist), 2),
            "remaining_ly": round(float(total_dist), 2),
            "imported_from": filename or "spansh_import",
            "updated_at": time.time(),
            "hops": hops,
        }
        self._recompute_route_progress(route_obj)

        copied_sys = None
        with self._lock:
            self._state["routes"]["neutron"] = route_obj
            if set_active:
                self._state["active_route_type"] = "neutron"
            self._save_state()
        if set_active:
            copied_sys = self._push_hop_to_clipboard("neutron")
        if timed_out_refinement:
            self.expand_neutron_window(sync=False)

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "neutron",
            "start_system": start_sys,
            "destination": dest_clean,
            "destination_system": dest_clean,
            "hops_count": len(hops),
            "total_hops": len(hops),
            "total_jumps": route_obj["total_jumps"],
            "remaining_ly": route_obj["remaining_ly"],
            "next_hop": cur_hop["system"] if cur_hop else None,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
            "plotter": self.get_snapshot(),
        }

    # --- Plotter 2: Cargo Vector (Trade Route Planner) ---

    @staticmethod
    def _filter_cargo_hops(raw_hops: List[Dict[str, Any]], facility_filter: str) -> List[Dict[str, Any]]:
        if facility_filter == "ports_only":
            filtered = [copy.deepcopy(h) for h in raw_hops if h.get("facility_type") != "settlement"]
        elif facility_filter == "settlements_only":
            filtered = [copy.deepcopy(h) for h in raw_hops if h.get("facility_type") == "settlement" or h.get("is_final_destination")]
        else:
            filtered = [copy.deepcopy(h) for h in raw_hops]
        for idx, h in enumerate(filtered):
            h["index"] = idx + 1
        return filtered

    @staticmethod
    def _is_trade_station_allowed(
        stn: Dict[str, Any],
        ship_pad: str,
        facility_filter: str,
        max_ls: int,
    ) -> bool:
        if not isinstance(stn, dict):
            return False
        sys_name = str(stn.get("system_name") or "").strip()
        stn_name = str(stn.get("name") or "").strip()
        if not sys_name or not stn_name:
            return False
        raw_mkt = stn.get("market")
        if not isinstance(raw_mkt, list) or not raw_mkt:
            return False
        stype = str(stn.get("type") or "").strip()
        stype_low = stype.lower()
        name_low = stn_name.lower()
        if any(tok in stype_low for tok in ("carrier", "megaship", "mega ship", "rescue ship")):
            return False
        if name_low.startswith("rescue ship") or _TRADE_CARRIER_CALLSIGN_RE.search(stn_name):
            return False
        ls_raw = stn.get("distance_to_arrival")
        try:
            ls_val = float(ls_raw) if ls_raw is not None else 0.0
        except (TypeError, ValueError):
            ls_val = 0.0
        if ls_val > 0 and max_ls > 0 and ls_val > float(max_ls):
            return False

        is_plan = bool(stn.get("is_planetary"))
        f_type, _ = _classify_facility(stype, is_plan)
        is_surface = is_plan or f_type == "settlement" or any(tok in stype_low for tok in ("settlement", "planetary", "surface"))
        if facility_filter == "ports_only" and is_surface:
            return False
        if facility_filter == "settlements_only" and not is_surface:
            return False

        large_pads = int(stn.get("large_pads") or 0)
        med_pads = int(stn.get("medium_pads") or 0)
        if large_pads > 0 or stn.get("has_large_pad") is True:
            pad = "L"
        elif med_pads > 0:
            pad = "M"
        elif is_surface:
            pad = "S"
        else:
            pad = "M"

        req_pad = _normalize_pad_size(ship_pad or "M")
        if req_pad == "L" and pad != "L":
            return False
        if req_pad == "M" and pad not in ("M", "L"):
            return False
        return True

    @staticmethod
    def _normalize_trade_station(stn: Dict[str, Any], default_pad: str = "M") -> Dict[str, Any]:
        sys_name = str(stn.get("system_name") or "").strip()
        stn_name = str(stn.get("name") or "").strip()
        stype = str(stn.get("type") or "").strip()
        is_plan = bool(stn.get("is_planetary"))
        f_type, stn_label = _classify_facility(stype, is_plan)
        large_pads = int(stn.get("large_pads") or 0)
        med_pads = int(stn.get("medium_pads") or 0)
        if large_pads > 0 or stn.get("has_large_pad") is True:
            pad = "L"
        elif med_pads > 0:
            pad = "M"
        elif is_plan or f_type == "settlement" or any(tok in stype.lower() for tok in ("settlement", "planetary", "surface")):
            pad = "S"
        else:
            pad = _normalize_pad_size(default_pad)

        coords: Optional[Tuple[float, float, float]] = None
        try:
            if stn.get("system_x") is not None and stn.get("system_y") is not None and stn.get("system_z") is not None:
                coords = (float(stn["system_x"]), float(stn["system_y"]), float(stn["system_z"]))
        except (TypeError, ValueError):
            coords = None

        proh_raw = stn.get("prohibited_commodities") or []
        prohibited = {str(p or "").strip().lower() for p in proh_raw if str(p or "").strip()}
        mkt_map: Dict[str, Dict[str, Any]] = {}
        for row in (stn.get("market") or []):
            if not isinstance(row, dict):
                continue
            cname = str(row.get("commodity") or row.get("name") or "").strip()
            if not cname:
                continue
            ckey = cname.lower()
            try:
                bp = int(row.get("buy_price") or 0)
                sp = int(row.get("sell_price") or 0)
                sup = int(row.get("supply") or 0)
                dem = int(row.get("demand") or 0)
            except (TypeError, ValueError):
                continue
            mkt_map[ckey] = {
                "name": cname,
                "buy_price": bp,
                "sell_price": sp,
                "supply": sup,
                "demand": dem,
            }

        return {
            "key": (sys_name.lower(), stn_name.lower()),
            "system": sys_name,
            "station": stn_name,
            "coords": coords,
            "distance_ref": float(stn.get("distance") or 0.0),
            "distance_ls": int(round(float(stn.get("distance_to_arrival") or 0.0))),
            "facility_type": f_type,
            "station_type_label": stn_label,
            "pad_size": pad,
            "prohibited": prohibited,
            "market_by_key": mkt_map,
        }

    @staticmethod
    def _station_distance_ly(stn_a: Dict[str, Any], stn_b: Dict[str, Any]) -> float:
        ca = stn_a.get("coords")
        cb = stn_b.get("coords")
        if ca and cb:
            return math.sqrt((ca[0] - cb[0]) ** 2 + (ca[1] - cb[1]) ** 2 + (ca[2] - cb[2]) ** 2)
        return abs(float(stn_a.get("distance_ref") or 0.0) - float(stn_b.get("distance_ref") or 0.0))

    def _fetch_trade_market_stations(
        self,
        reference_system: str,
        max_distance_ly: float,
        max_ls: int,
        ship_pad: str,
        facility_filter: str,
        pages: int = 1,
        allow_nearest_fallback: bool = True,
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen_keys = set()
        req_pad = _normalize_pad_size(ship_pad or "M")
        active_ref = reference_system
        used_nearest_fallback = False
        for page_idx in range(max(1, int(pages))):
            if facility_filter == "ports_only":
                allowed_types = _SPANSH_ORBITAL_PORT_TYPES
            elif facility_filter == "settlements_only":
                allowed_types = _SPANSH_SURFACE_TRADE_TYPES
            else:
                allowed_types = _SPANSH_ALL_TRADE_TYPES
            filters: Dict[str, Any] = {
                "distance": {"min": 0, "max": round(float(max_distance_ly), 2)},
                "distance_to_arrival": {"min": 0, "max": max(100, int(max_ls or 5000))},
                "has_market": {"value": True},
                "type": {"value": list(allowed_types)},
            }
            if req_pad == "L":
                filters["has_large_pad"] = {"value": True}
            payload = {
                "filters": filters,
                "sort": [{"distance": {"direction": "asc"}}],
                "size": 80,
                "page": page_idx,
                "reference_system": active_ref,
            }
            try:
                code, body = self._http_fn("POST", f"{SPANSH_BASE_URL}/stations/search", payload, 15.0)
            except Exception as exc:
                logger.warning("Spansh /stations/search trade fetch failed for '%s': %s", active_ref, exc)
                break
            if (
                page_idx == 0
                and allow_nearest_fallback
                and not used_nearest_fallback
                and (code == 400 or (code >= 400 and isinstance(body, dict) and body.get("error")))
            ):
                star_pos = self.telemetry.get("star_pos")
                if isinstance(star_pos, list) and len(star_pos) == 3:
                    nearest = self.resolve_nearest_system(star_pos)
                    if nearest and nearest.lower() != active_ref.lower():
                        logger.info(
                            "Spansh /stations/search fallback: '%s' -> nearest mapped system '%s' (HTTP %s)",
                            active_ref,
                            nearest,
                            code,
                        )
                        active_ref = nearest
                        used_nearest_fallback = True
                        payload["reference_system"] = active_ref
                        try:
                            code, body = self._http_fn("POST", f"{SPANSH_BASE_URL}/stations/search", payload, 15.0)
                        except Exception as exc:
                            logger.warning("Spansh /stations/search trade fetch failed for '%s': %s", active_ref, exc)
                            break
            if code >= 400 or not isinstance(body, dict):
                break
            results = body.get("results") or []
            if not isinstance(results, list) or not results:
                break
            for raw in results:
                if not self._is_trade_station_allowed(raw, req_pad, facility_filter, max_ls):
                    continue
                norm = self._normalize_trade_station(raw, default_pad=req_pad)
                if norm["key"] in seen_keys:
                    continue
                seen_keys.add(norm["key"])
                out.append(norm)
            if len(results) < 80:
                break
        return out

    @staticmethod
    def _best_trade_leg(
        stn_a: Dict[str, Any],
        stn_b: Dict[str, Any],
        cap: int,
        capital: int,
        allow_zero_demand_fallback: bool = False,
    ) -> Optional[Dict[str, Any]]:
        mkt_a = stn_a.get("market_by_key") or {}
        mkt_b = stn_b.get("market_by_key") or {}
        proh_b = stn_b.get("prohibited") or set()
        best: Optional[Dict[str, Any]] = None
        for ckey, src_item in mkt_a.items():
            if ckey in _ILLEGAL_TRADE_KEYS or ckey in proh_b:
                continue
            sup = int(src_item.get("supply") or 0)
            bp = int(src_item.get("buy_price") or 0)
            if sup < 1 or bp <= 0:
                continue
            dst_item = mkt_b.get(ckey)
            if not dst_item:
                continue
            sp = int(dst_item.get("sell_price") or 0)
            dem = int(dst_item.get("demand") or 0)
            if sp <= bp:
                continue
            if dem <= 0 and not allow_zero_demand_fallback:
                continue
            max_afford = max(0, int(capital) // bp)
            dem_cap = dem if dem > 0 else cap
            tons = min(int(cap), sup, dem_cap, max_afford)
            if tons <= 0:
                continue
            profit = (sp - bp) * tons
            if profit <= 0:
                continue
            if best is None or profit > best["profit"]:
                best = {
                    "commodity": src_item["name"],
                    "amount": tons,
                    "buy_price": bp,
                    "sell_price": sp,
                    "profit": profit,
                }
        return best

    def _finalize_cargo_route(
        self,
        raw_hops: List[Dict[str, Any]],
        chosen_filter: str,
        cargo_route_mode: str,
        resolved_source: str,
        src_stn: str,
        total_distance: float,
        total_profit: int,
        params: Dict[str, Any],
        set_active: bool = True,
        dest_sys_override: Optional[str] = None,
        dest_stn_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        hops = self._filter_cargo_hops(raw_hops, chosen_filter)
        if not hops and raw_hops:
            hops = [copy.deepcopy(h) for h in raw_hops]
            for idx, h in enumerate(hops):
                h["index"] = idx + 1
        running_rem = 0.0
        for h in reversed(hops):
            h["remaining_ly"] = round(running_rem, 2)
            running_rem += float(h.get("distance_ly") or 0.0)

        start_sys = hops[0]["system"] if hops else resolved_source
        start_stn = hops[0]["station"] if hops else src_stn
        dest_sys = dest_sys_override if dest_sys_override is not None else (hops[-1]["system"] if hops else "")
        dest_stn = dest_stn_override if dest_stn_override is not None else (hops[-1]["station"] if hops else "")

        route_obj = {
            "route_type": "cargo",
            "cargo_route_mode": cargo_route_mode,
            "start_system": start_sys,
            "start_station": start_stn,
            "destination_system": dest_sys,
            "destination_station": dest_stn,
            "total_hops": len(hops),
            "total_distance_ly": round(total_distance, 2),
            "remaining_ly": round(total_distance, 2),
            "est_total_profit": total_profit,
            "facility_filter": chosen_filter,
            "query_params": params,
            "updated_at": time.time(),
            "raw_hops": raw_hops,
            "hops": hops,
        }
        self._recompute_route_progress(route_obj)

        copied_sys = None
        with self._lock:
            self._state["ui_state"]["cargo_facility_filter"] = chosen_filter
            self._state["ui_state"]["cargo_route_mode"] = cargo_route_mode
            self._state["routes"]["cargo"] = route_obj
            if set_active:
                self._state["active_route_type"] = "cargo"
            self._save_state()
        if set_active:
            copied_sys = self._push_hop_to_clipboard("cargo")

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "cargo",
            "cargo_route_mode": cargo_route_mode,
            "start_system": start_sys,
            "start_station": start_stn,
            "destination_system": dest_sys,
            "destination_station": dest_stn,
            "total_hops": len(hops),
            "est_total_profit": total_profit,
            "facility_filter": chosen_filter,
            "next_hop": cur_hop["system"] if cur_hop else None,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
        }

    def _plot_cargo_ab_loop(
        self,
        src_sys: str,
        src_stn: str,
        rng: float,
        cap: int,
        capital: int,
        ship_pad: str,
        chosen_filter: str,
        max_ls: int,
        params: Dict[str, Any],
        set_active: bool = True,
        allow_nearest_fallback: bool = True,
    ) -> Optional[Dict[str, Any]]:
        search_rad = max(35.0, min(85.0, float(rng) * 1.8))
        pool = self._fetch_trade_market_stations(
            src_sys,
            search_rad,
            max_ls,
            ship_pad,
            chosen_filter,
            pages=1,
            allow_nearest_fallback=allow_nearest_fallback,
        )
        if len(pool) < 6:
            wider_rad = max(65.0, min(120.0, float(rng) * 2.5))
            extra = self._fetch_trade_market_stations(
                src_sys,
                wider_rad,
                max_ls,
                ship_pad,
                chosen_filter,
                pages=2,
                allow_nearest_fallback=allow_nearest_fallback,
            )
            seen = {s["key"] for s in pool}
            for ex in extra:
                if ex["key"] not in seen:
                    seen.add(ex["key"])
                    pool.append(ex)
        if len(pool) < 2:
            return None
        pool = pool[:50]

        best_pair: Optional[Tuple[float, Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any], float]] = None
        src_stn_low = str(src_stn or "").strip().lower()
        for allow_zd_leg1 in (False, True):
            for max_pair_dist in (float(rng), float(rng) * 1.8, float(rng) * 2.5):
                for i in range(len(pool)):
                    a = pool[i]
                    for j in range(i + 1, len(pool)):
                        b = pool[j]
                        if a["key"] == b["key"]:
                            continue
                        d_ab = self._station_distance_ly(a, b)
                        if d_ab > max_pair_dist:
                            continue
                        leg1 = self._best_trade_leg(a, b, cap, capital, allow_zero_demand_fallback=allow_zd_leg1)
                        if not leg1:
                            continue
                        leg2 = self._best_trade_leg(b, a, cap, capital + leg1["profit"], allow_zero_demand_fallback=True)
                        if not leg2:
                            continue
                        rt_profit = int(leg1["profit"]) + int(leg2["profit"])
                        avg_ref = (float(a["distance_ref"]) + float(b["distance_ref"])) / 2.0
                        docked_bonus = 1.08 if (src_stn_low and (a["station"].lower() == src_stn_low or b["station"].lower() == src_stn_low)) else 1.0
                        score = (rt_profit * docked_bonus) / (1.0 + avg_ref * 0.015)
                        if best_pair is None or score > best_pair[0]:
                            best_pair = (score, a, b, leg1, leg2, d_ab)
                if best_pair is not None:
                    break
            if best_pair is not None:
                break

        if best_pair is None:
            return None

        _, stn_a, stn_b, leg1, leg2, d_ab = best_pair
        # Ensure Station A is the docked station if present, else closer to reference system
        if src_stn_low and stn_b["station"].lower() == src_stn_low and stn_a["station"].lower() != src_stn_low:
            stn_a, stn_b = stn_b, stn_a
            leg1_swap = self._best_trade_leg(stn_a, stn_b, cap, capital, allow_zero_demand_fallback=True)
            leg2_swap = self._best_trade_leg(stn_b, stn_a, cap, capital + (leg1_swap["profit"] if leg1_swap else 0), allow_zero_demand_fallback=True)
            if leg1_swap and leg2_swap:
                leg1, leg2 = leg1_swap, leg2_swap
        elif stn_b["distance_ref"] < stn_a["distance_ref"] and not (src_stn_low and stn_a["station"].lower() == src_stn_low):
            stn_a, stn_b = stn_b, stn_a
            leg1_swap = self._best_trade_leg(stn_a, stn_b, cap, capital, allow_zero_demand_fallback=True)
            leg2_swap = self._best_trade_leg(stn_b, stn_a, cap, capital + (leg1_swap["profit"] if leg1_swap else 0), allow_zero_demand_fallback=True)
            if leg1_swap and leg2_swap:
                leg1, leg2 = leg1_swap, leg2_swap

        leg_ly = round(d_ab, 2)
        total_profit = int(leg1["profit"]) + int(leg2["profit"])
        raw_hops = [
            {
                "index": 1,
                "system": stn_a["system"],
                "station": stn_a["station"],
                "facility_type": stn_a["facility_type"],
                "station_type_label": stn_a["station_type_label"],
                "pad_size": stn_a["pad_size"],
                "distance_ls": stn_a["distance_ls"],
                "distance_ly": leg_ly,
                "remaining_ly": 0.0,
                "buy_manifest": [leg1],
                "buy_manifest_text": f"Buy {leg1['amount']}t {leg1['commodity']}",
                "is_final_destination": False,
                "est_profit": int(leg1["profit"]),
                "status": "pending",
            },
            {
                "index": 2,
                "system": stn_b["system"],
                "station": stn_b["station"],
                "facility_type": stn_b["facility_type"],
                "station_type_label": stn_b["station_type_label"],
                "pad_size": stn_b["pad_size"],
                "distance_ls": stn_b["distance_ls"],
                "distance_ly": leg_ly,
                "remaining_ly": 0.0,
                "buy_manifest": [leg2],
                "buy_manifest_text": f"Sell {leg1['commodity']} · Buy {leg2['amount']}t {leg2['commodity']}",
                "is_final_destination": False,
                "est_profit": int(leg2["profit"]),
                "status": "pending",
            },
            {
                "index": 3,
                "system": stn_a["system"],
                "station": stn_a["station"],
                "facility_type": stn_a["facility_type"],
                "station_type_label": stn_a["station_type_label"],
                "pad_size": stn_a["pad_size"],
                "distance_ls": stn_a["distance_ls"],
                "distance_ly": 0.0,
                "remaining_ly": 0.0,
                "buy_manifest": [leg1],
                "buy_manifest_text": f"Sell {leg2['commodity']} · Buy {leg1['amount']}t {leg1['commodity']} (Repeat A ↔ B)",
                "is_final_destination": False,
                "is_loop_repeat": True,
                "est_profit": 0,
                "status": "pending",
            },
        ]
        dest_label = f"{stn_a['system']} (↔ {stn_b['system']} Loop)"
        return self._finalize_cargo_route(
            raw_hops=raw_hops,
            chosen_filter=chosen_filter,
            cargo_route_mode="loop",
            resolved_source=stn_a["system"],
            src_stn=stn_a["station"],
            total_distance=round(leg_ly * 2.0, 2),
            total_profit=total_profit,
            params=params,
            set_active=set_active,
            dest_sys_override=dest_label,
            dest_stn_override=stn_a["station"],
        )

    def _plot_cargo_multihop_via_stations(
        self,
        src_sys: str,
        src_stn: str,
        max_hops: int,
        rng: float,
        cap: int,
        capital: int,
        ship_pad: str,
        chosen_filter: str,
        max_ls: int,
        params: Dict[str, Any],
        set_active: bool = True,
        allow_nearest_fallback: bool = True,
    ) -> Optional[Dict[str, Any]]:
        search_rad = max(40.0, min(90.0, float(rng) * 1.8))
        pages = 2 if max_hops >= 6 else 1
        pool = self._fetch_trade_market_stations(
            src_sys,
            search_rad,
            max_ls,
            ship_pad,
            chosen_filter,
            pages=pages,
            allow_nearest_fallback=allow_nearest_fallback,
        )
        if len(pool) < 4:
            wider_rad = max(65.0, min(120.0, float(rng) * 2.5))
            extra = self._fetch_trade_market_stations(
                src_sys,
                wider_rad,
                max_ls,
                ship_pad,
                chosen_filter,
                pages=2,
                allow_nearest_fallback=allow_nearest_fallback,
            )
            seen = {s["key"] for s in pool}
            for ex in extra:
                if ex["key"] not in seen:
                    seen.add(ex["key"])
                    pool.append(ex)
        if len(pool) < 2:
            return None

        src_sys_low = src_sys.strip().lower()
        src_stn_low = str(src_stn or "").strip().lower()
        pool_map: Dict[Tuple[str, str], Dict[str, Any]] = {s["key"]: s for s in pool}
        target_legs = max(1, int(max_hops))

        def _best_continuation_profit(
            node: Dict[str, Any],
            blocked_keys: set,
            max_d: float,
            run_cap: int,
        ) -> int:
            best_p = 0
            for nxt in pool:
                if nxt["key"] in blocked_keys:
                    continue
                if self._station_distance_ly(node, nxt) > max_d:
                    continue
                leg = self._best_trade_leg(node, nxt, cap, run_cap, allow_zero_demand_fallback=True)
                if leg and int(leg["profit"]) > best_p:
                    best_p = int(leg["profit"])
            return best_p

        start_node: Optional[Dict[str, Any]] = None
        if src_stn_low and (src_sys_low, src_stn_low) in pool_map:
            cand = pool_map[(src_sys_low, src_stn_low)]
            if any(
                self._station_distance_ly(cand, other) <= rng * 1.65
                and self._best_trade_leg(cand, other, cap, capital, allow_zero_demand_fallback=False) is not None
                for other in pool
                if other["key"] != cand["key"]
            ):
                start_node = cand

        if start_node is None:
            best_start_score = -1.0
            for cand in pool[:30]:
                for other in pool[:50]:
                    if other["key"] == cand["key"]:
                        continue
                    if self._station_distance_ly(cand, other) > rng * 1.65:
                        continue
                    leg = self._best_trade_leg(cand, other, cap, capital, allow_zero_demand_fallback=False)
                    if not leg:
                        continue
                    cont = (
                        _best_continuation_profit(other, {cand["key"], other["key"]}, rng * 1.65, capital + int(leg["profit"]))
                        if target_legs >= 2
                        else 0
                    )
                    base_val = float(leg["profit"]) + 0.35 * float(cont)
                    if target_legs >= 2 and cont <= 0:
                        base_val *= 0.05
                    score = base_val / (1.0 + float(cand["distance_ref"]) * 0.04)
                    if score > best_start_score:
                        best_start_score = score
                        start_node = cand

        if start_node is None:
            return None

        visited_keys = {start_node["key"]}
        last_visit_step: Dict[Tuple[str, str], int] = {start_node["key"]: 0}
        cur = start_node
        prev_key: Optional[Tuple[str, str]] = None
        running_capital = int(capital)
        legs_out: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], float]] = []
        expanded_systems = {src_sys_low}

        for step_idx in range(target_legs):
            need_more_legs = (step_idx < target_legs - 1)

            def _find_next_from(
                node: Dict[str, Any],
                allow_revisit: bool = False,
            ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], float]]:
                for max_d in (float(rng), float(rng) * 1.65, float(rng) * 2.5):
                    for allow_zd in (False, True):
                        cands: List[Tuple[float, Dict[str, Any], Dict[str, Any], float]] = []
                        for cand in pool:
                            ck = cand["key"]
                            if ck == node["key"]:
                                continue
                            if not allow_revisit:
                                if ck in visited_keys:
                                    continue
                            else:
                                if prev_key is not None and ck == prev_key and len(pool) >= 3:
                                    continue
                            d = self._station_distance_ly(node, cand)
                            if d > max_d:
                                continue
                            leg = self._best_trade_leg(node, cand, cap, running_capital, allow_zero_demand_fallback=allow_zd)
                            if not leg:
                                continue
                            base_profit = float(leg["profit"])
                            if allow_revisit:
                                # Strongly favor least-recently-visited stations when wrapping in a small cluster
                                age = max(1, step_idx + 1 - int(last_visit_step.get(ck, -10)))
                                score = (base_profit * (0.5 + 0.15 * min(age, 10))) / (1.0 + d * 0.02)
                            else:
                                score = base_profit / (1.0 + d * 0.02)
                            cands.append((score, cand, leg, d))
                        if not cands:
                            continue
                        cands.sort(key=lambda t: t[0], reverse=True)
                        if need_more_legs:
                            # 1-step lookahead across top candidates to avoid dead-end sink stations
                            best_la: Optional[Tuple[float, Dict[str, Any], Dict[str, Any], float]] = None
                            for raw_sc, cand, leg, d in cands[:12]:
                                blocked = ({cand["key"]} if allow_revisit else (visited_keys | {cand["key"]}))
                                cont = _best_continuation_profit(
                                    cand,
                                    blocked,
                                    max(float(rng) * 1.65, max_d),
                                    running_capital + int(leg["profit"]),
                                )
                                la_profit = float(leg["profit"]) + 0.35 * float(cont)
                                if cont <= 0:
                                    la_profit *= 0.05
                                if allow_revisit:
                                    age = max(1, step_idx + 1 - int(last_visit_step.get(cand["key"], -10)))
                                    la_profit *= (0.5 + 0.15 * min(age, 10))
                                la_sc = la_profit / (1.0 + d * 0.02)
                                if best_la is None or la_sc > best_la[0]:
                                    best_la = (la_sc, cand, leg, d)
                            if best_la is not None:
                                if not allow_revisit and best_la[0] > 0:
                                    # Check if chosen candidate is a dead-end when more legs are still needed
                                    la_blocked = visited_keys | {best_la[1]["key"]}
                                    if _best_continuation_profit(
                                        best_la[1],
                                        la_blocked,
                                        max(float(rng) * 1.65, max_d),
                                        running_capital + int(best_la[2]["profit"]),
                                    ) <= 0:
                                        continue
                                return best_la[1], best_la[2], best_la[3]
                        return cands[0][1], cands[0][2], cands[0][3]
                return None

            picked = _find_next_from(cur, allow_revisit=False)
            if picked is None and cur["system"].lower() not in expanded_systems:
                expanded_systems.add(cur["system"].lower())
                extra = self._fetch_trade_market_stations(cur["system"], search_rad, max_ls, ship_pad, chosen_filter, pages=1, allow_nearest_fallback=False)
                added = 0
                for ex in extra:
                    if ex["key"] not in pool_map:
                        pool_map[ex["key"]] = ex
                        pool.append(ex)
                        added += 1
                if added == 0:
                    wider = max(65.0, min(120.0, float(rng) * 2.4))
                    extra_w = self._fetch_trade_market_stations(cur["system"], wider, max_ls, ship_pad, chosen_filter, pages=1, allow_nearest_fallback=False)
                    for ex in extra_w:
                        if ex["key"] not in pool_map:
                            pool_map[ex["key"]] = ex
                            pool.append(ex)
                picked = _find_next_from(cur, allow_revisit=False)

            if picked is None:
                # Region exhausted of unvisited profitable stops (e.g. Colonia 10-20 hops); allow clean revisits
                picked = _find_next_from(cur, allow_revisit=True)

            if picked is None:
                break

            nxt, leg, d_ly = picked
            legs_out.append((cur, nxt, leg, d_ly))
            prev_key = cur["key"]
            visited_keys.add(nxt["key"])
            last_visit_step[nxt["key"]] = step_idx + 1
            running_capital += int(leg["profit"])
            cur = nxt

        if not legs_out:
            return None

        raw_hops: List[Dict[str, Any]] = []
        total_profit = 0
        total_distance = 0.0
        for idx, (s_node, d_node, leg, d_ly) in enumerate(legs_out):
            leg_ly = round(d_ly, 2)
            total_profit += int(leg["profit"])
            total_distance += d_ly
            if idx == 0:
                manifest_txt = f"Buy {leg['amount']}t {leg['commodity']}"
            else:
                prev_comm = legs_out[idx - 1][2]["commodity"]
                manifest_txt = f"Sell {prev_comm} · Buy {leg['amount']}t {leg['commodity']}"
            raw_hops.append({
                "index": len(raw_hops) + 1,
                "system": s_node["system"],
                "station": s_node["station"],
                "facility_type": s_node["facility_type"],
                "station_type_label": s_node["station_type_label"],
                "pad_size": s_node["pad_size"],
                "distance_ls": s_node["distance_ls"],
                "distance_ly": leg_ly,
                "remaining_ly": 0.0,
                "buy_manifest": [leg],
                "buy_manifest_text": manifest_txt,
                "is_final_destination": False,
                "est_profit": int(leg["profit"]),
                "status": "pending",
            })
            if idx == len(legs_out) - 1:
                raw_hops.append({
                    "index": len(raw_hops) + 1,
                    "system": d_node["system"],
                    "station": d_node["station"],
                    "facility_type": d_node["facility_type"],
                    "station_type_label": d_node["station_type_label"],
                    "pad_size": d_node["pad_size"],
                    "distance_ls": d_node["distance_ls"],
                    "distance_ly": 0.0,
                    "remaining_ly": 0.0,
                    "buy_manifest": [],
                    "buy_manifest_text": f"SELL ALL ({leg['commodity']} — Final Destination)",
                    "is_final_destination": True,
                    "est_profit": 0,
                    "status": "pending",
                })

        return self._finalize_cargo_route(
            raw_hops=raw_hops,
            chosen_filter=chosen_filter,
            cargo_route_mode="multi_hop",
            resolved_source=raw_hops[0]["system"],
            src_stn=raw_hops[0]["station"],
            total_distance=round(total_distance, 2),
            total_profit=total_profit,
            params=params,
            set_active=set_active,
        )

    def plot_cargo_vector(
        self,
        source_system: Optional[str] = None,
        source_station: Optional[str] = None,
        max_hops: Optional[int] = None,
        jump_range: Optional[float] = None,
        cargo_capacity: Optional[int] = None,
        starting_capital: Optional[int] = None,
        pad_size: Optional[str] = None,
        facility_filter: Optional[str] = None,
        max_ls: int = 5000,
        allow_loop: bool = False,
        set_active: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            tel = dict(self._state["telemetry"])
            pref_filter = self._state["ui_state"].get("cargo_facility_filter", "ports_and_settlements")
            pref_hops = int(self._state["ui_state"].get("cargo_max_hops") or 10)

        resolved_max_hops = (
            max(1, min(20, int(max_hops)))
            if max_hops is not None
            else (2 if allow_loop else max(1, min(20, pref_hops)))
        )

        chosen_filter = facility_filter if facility_filter in VALID_CARGO_FILTERS else pref_filter
        explicit_src = str(source_system or "").strip()
        src_sys = str(source_system or tel.get("star_system") or "").strip()
        if not src_sys and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_sys = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_sys:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}
        use_nearest_fb = (not explicit_src) or (src_sys.lower() == str(tel.get("star_system") or "").strip().lower())

        src_stn = str(source_station or tel.get("station") or "").strip()
        rng = float(jump_range or tel.get("laden_jump_range") or tel.get("current_jump_range") or tel.get("max_jump_range") or 30.0)
        cap = int(cargo_capacity if (cargo_capacity is not None and int(cargo_capacity) > 0) else (tel.get("cargo_capacity") or 100))
        cap = max(1, cap)
        capital = int(starting_capital if (starting_capital is not None and int(starting_capital) > 0) else (tel.get("credits") or 10_000_000))
        capital = max(10_000, capital)
        ship_pad = _normalize_pad_size(pad_size or tel.get("ship_pad_size") or "M")
        requires_large = 1 if ship_pad == "L" else 0
        allow_planetary = 0 if chosen_filter == "ports_only" else 1

        params: Dict[str, Any] = {
            "system": src_sys,
            "max_hops": resolved_max_hops,
            "max_hop_distance": round(rng, 2),
            "max_cargo": cap,
            "starting_capital": capital,
            "max_system_distance": max(100, int(max_ls or 5000)),
            "requires_large_pad": requires_large,
            "allow_planetary": allow_planetary,
            "allow_player_owned": 0,
            "allow_prohibited": 0,
            "unique": 1,
            "permit": 0,
        }
        if src_stn:
            params["station"] = src_stn
        if allow_loop:
            params["loop"] = 1

        if allow_loop:
            loop_res = self._plot_cargo_ab_loop(
                src_sys=src_sys,
                src_stn=src_stn,
                rng=rng,
                cap=cap,
                capital=capital,
                ship_pad=ship_pad,
                chosen_filter=chosen_filter,
                max_ls=max_ls,
                params=params,
                set_active=set_active,
                allow_nearest_fallback=use_nearest_fb,
            )
            if isinstance(loop_res, dict) and loop_res.get("success"):
                return loop_res
            if not src_stn:
                return {
                    "success": False,
                    "error": f"No profitable A ↔ B trade loop found near '{src_sys}' with the selected filters.",
                }
        elif self._http_fn is _default_spansh_http and resolved_max_hops >= 4:
            fast_res = self._plot_cargo_multihop_via_stations(
                src_sys=src_sys,
                src_stn=src_stn,
                max_hops=resolved_max_hops,
                rng=rng,
                cap=cap,
                capital=capital,
                ship_pad=ship_pad,
                chosen_filter=chosen_filter,
                max_ls=max_ls,
                params=params,
                set_active=set_active,
                allow_nearest_fallback=use_nearest_fb,
            )
            if isinstance(fast_res, dict) and fast_res.get("success"):
                return fast_res

        trade_timeout = 10.0 if (self._http_fn is _default_spansh_http) else 30.0
        try:
            result, resolved_source = self._query_spansh_with_nearest_fallback(
                "trade/route",
                params,
                source_param_key="system",
                timeout_sec=trade_timeout,
            )
        except Exception as exc:
            if allow_loop:
                loop_fb = self._plot_cargo_ab_loop(
                    src_sys=src_sys,
                    src_stn=src_stn,
                    rng=rng,
                    cap=cap,
                    capital=capital,
                    ship_pad=ship_pad,
                    chosen_filter=chosen_filter,
                    max_ls=max_ls,
                    params=params,
                    set_active=set_active,
                    allow_nearest_fallback=use_nearest_fb,
                )
                if isinstance(loop_fb, dict) and loop_fb.get("success"):
                    return loop_fb
            else:
                multi_fb = self._plot_cargo_multihop_via_stations(
                    src_sys=src_sys,
                    src_stn=src_stn,
                    max_hops=resolved_max_hops,
                    rng=rng,
                    cap=cap,
                    capital=capital,
                    ship_pad=ship_pad,
                    chosen_filter=chosen_filter,
                    max_ls=max_ls,
                    params=params,
                    set_active=set_active,
                    allow_nearest_fallback=use_nearest_fb,
                )
                if isinstance(multi_fb, dict) and multi_fb.get("success"):
                    return multi_fb
            return {"success": False, "error": f"Spansh Cargo Vector error: {exc}"}

        raw_legs = result.get("result") if isinstance(result.get("result"), list) else (result.get("route") or result.get("hops") or [])
        if not isinstance(raw_legs, list) or not raw_legs:
            if not allow_loop:
                multi_fb = self._plot_cargo_multihop_via_stations(
                    src_sys=src_sys,
                    src_stn=src_stn,
                    max_hops=resolved_max_hops,
                    rng=rng,
                    cap=cap,
                    capital=capital,
                    ship_pad=ship_pad,
                    chosen_filter=chosen_filter,
                    max_ls=max_ls,
                    params=params,
                    set_active=set_active,
                    allow_nearest_fallback=use_nearest_fb,
                )
                if isinstance(multi_fb, dict) and multi_fb.get("success"):
                    return multi_fb
            return {"success": False, "error": "Spansh returned no trade stops for those parameters."}

        raw_hops: List[Dict[str, Any]] = []
        total_profit = 0
        total_distance = 0.0

        for idx, leg in enumerate(raw_legs):
            if not isinstance(leg, dict):
                continue
            src_obj = leg.get("source") if isinstance(leg.get("source"), dict) else None
            dst_obj = leg.get("destination") if isinstance(leg.get("destination"), dict) else None

            if src_obj is not None and dst_obj is not None:
                # Pair format: {source: {...}, destination: {...}, commodities: [...], total_profit: ...}
                commodities_raw = leg.get("commodities") or []
                manifest = []
                parts = []
                leg_profit = int(leg.get("total_profit") or leg.get("profit") or 0)
                for c in commodities_raw:
                    if not isinstance(c, dict):
                        continue
                    cname = str(c.get("name") or c.get("commodity") or "").strip()
                    amt = int(c.get("amount") or c.get("count") or 0)
                    cprof = int(c.get("profit") or 0)
                    if not leg_profit and cprof and amt:
                        pass
                    if cname and amt > 0:
                        manifest.append({
                            "commodity": cname,
                            "amount": amt,
                            "buy_price": int(c.get("buy_price") or 0),
                            "sell_price": int(c.get("sell_price") or 0),
                            "profit": cprof,
                        })
                        parts.append(f"{amt}t {cname}")
                if not leg_profit and manifest:
                    leg_profit = sum(m.get("profit", 0) for m in manifest)
                total_profit += leg_profit
                leg_dist = float(leg.get("distance") or 0.0)
                total_distance += leg_dist

                s_sys = str(src_obj.get("system") or "").strip()
                s_stn = str(src_obj.get("station") or "").strip()
                f_type, stn_label = _classify_facility(
                    str(src_obj.get("station_type") or src_obj.get("type") or ""),
                    bool(src_obj.get("is_planetary")),
                )
                s_pad = _normalize_pad_size(src_obj.get("max_landing_pad_size") or src_obj.get("pad_size") or ship_pad)
                s_ls = int(round(float(src_obj.get("distance_to_arrival") or src_obj.get("distance_ls") or 0)))

                raw_hops.append({
                    "index": len(raw_hops) + 1,
                    "system": s_sys,
                    "station": s_stn,
                    "facility_type": f_type,
                    "station_type_label": stn_label,
                    "pad_size": s_pad,
                    "distance_ls": s_ls,
                    "distance_ly": round(leg_dist, 2),
                    "remaining_ly": 0.0,
                    "buy_manifest": manifest,
                    "buy_manifest_text": ("Buy " + ", ".join(parts)) if parts else "Load Cargo",
                    "is_final_destination": False,
                    "est_profit": leg_profit,
                    "status": "pending",
                })
                # Append final sell destination on last leg
                if idx == len(raw_legs) - 1:
                    d_sys = str(dst_obj.get("system") or "").strip()
                    d_stn = str(dst_obj.get("station") or "").strip()
                    df_type, dstn_label = _classify_facility(
                        str(dst_obj.get("station_type") or dst_obj.get("type") or ""),
                        bool(dst_obj.get("is_planetary")),
                    )
                    d_pad = _normalize_pad_size(dst_obj.get("max_landing_pad_size") or dst_obj.get("pad_size") or ship_pad)
                    d_ls = int(round(float(dst_obj.get("distance_to_arrival") or dst_obj.get("distance_ls") or 0)))
                    raw_hops.append({
                        "index": len(raw_hops) + 1,
                        "system": d_sys,
                        "station": d_stn,
                        "facility_type": df_type,
                        "station_type_label": dstn_label,
                        "pad_size": d_pad,
                        "distance_ls": d_ls,
                        "distance_ly": round(leg_dist, 2),
                        "remaining_ly": 0.0,
                        "buy_manifest": [],
                        "buy_manifest_text": "SELL ALL (Final Destination)",
                        "is_final_destination": True,
                        "est_profit": 0,
                        "status": "pending",
                    })
            else:
                # Flat stop format: {system, station, station_type, max_landing_pad_size, distance_to_arrival, commodities, profit, distance}
                is_final = (idx == len(raw_legs) - 1)
                commodities_raw = leg.get("commodities") or leg.get("buy_manifest") or []
                manifest = []
                parts = []
                for c in commodities_raw:
                    if not isinstance(c, dict):
                        continue
                    cname = str(c.get("name") or c.get("commodity") or "").strip()
                    amt = int(c.get("amount") or c.get("count") or 0)
                    if cname and amt > 0:
                        manifest.append({
                            "commodity": cname,
                            "amount": amt,
                            "buy_price": int(c.get("buy_price") or 0),
                            "sell_price": int(c.get("sell_price") or 0),
                            "profit": int(c.get("profit") or 0),
                        })
                        parts.append(f"{amt}t {cname}")
                leg_profit = int(leg.get("total_profit") or leg.get("profit") or 0)
                total_profit += leg_profit
                leg_dist = float(leg.get("distance") or 0.0)
                total_distance += leg_dist
                f_type, stn_label = _classify_facility(
                    str(leg.get("station_type") or leg.get("type") or ""),
                    bool(leg.get("is_planetary")),
                )
                raw_hops.append({
                    "index": len(raw_hops) + 1,
                    "system": str(leg.get("system") or "").strip(),
                    "station": str(leg.get("station") or "").strip(),
                    "facility_type": f_type,
                    "station_type_label": stn_label,
                    "pad_size": _normalize_pad_size(leg.get("max_landing_pad_size") or leg.get("pad_size") or ship_pad),
                    "distance_ls": int(round(float(leg.get("distance_to_arrival") or leg.get("distance_ls") or 0))),
                    "distance_ly": round(leg_dist, 2),
                    "remaining_ly": 0.0,
                    "buy_manifest": manifest,
                    "buy_manifest_text": "SELL ALL (Final Destination)" if (is_final and not parts) else ("Buy " + ", ".join(parts) if parts else "SELL ALL (Final Destination)"),
                    "is_final_destination": is_final and not parts,
                    "est_profit": leg_profit,
                    "status": "pending",
                })

        if not raw_hops:
            return {"success": False, "error": "Could not parse trade stops from Spansh response."}

        return self._finalize_cargo_route(
            raw_hops=raw_hops,
            chosen_filter=chosen_filter,
            cargo_route_mode=("loop" if allow_loop else "multi_hop"),
            resolved_source=resolved_source,
            src_stn=src_stn,
            total_distance=total_distance,
            total_profit=total_profit,
            params=params,
            set_active=set_active,
        )

    # --- Plotter 3: Xeno-Survey (Exobiology Plotter) ---

    @staticmethod
    def _filter_xeno_hops(
        raw_hops: List[Dict[str, Any]],
        high_payout_only: bool,
        min_payout_cr: int = DEFAULT_XENO_MIN_PAYOUT_CR,
    ) -> Tuple[List[Dict[str, Any]], int]:
        filtered: List[Dict[str, Any]] = []
        total_val = 0
        pending_sys_dist: Dict[str, float] = {}
        for h in raw_hops:
            sys_key = str(h.get("system") or "").strip().lower()
            h_dist_ly = float(h.get("distance_ly") or 0.0)
            if h_dist_ly > 0.0:
                pending_sys_dist[sys_key] = h_dist_ly
            h_copy = copy.deepcopy(h)
            targets = h_copy.get("targets") or []
            if high_payout_only:
                kept_targets = [t for t in targets if int(t.get("value") or 0) >= min_payout_cr]
                if not kept_targets:
                    continue
                h_copy["targets"] = kept_targets
                h_copy["est_payout"] = sum(int(t.get("value") or 0) for t in kept_targets)
            else:
                h_copy["est_payout"] = sum(int(t.get("value") or 0) for t in targets) if targets else int(h_copy.get("est_payout") or 0)
            if sys_key in pending_sys_dist:
                h_copy["distance_ly"] = round(pending_sys_dist.pop(sys_key), 2)
            else:
                h_copy["distance_ly"] = 0.0
            total_val += int(h_copy["est_payout"] or 0)
            h_copy["index"] = len(filtered) + 1
            filtered.append(h_copy)
        return filtered, total_val

    def plot_xeno_survey(
        self,
        source_system: Optional[str] = None,
        destination_system: str = "",
        jump_range: Optional[float] = None,
        radius: float = 50.0,
        max_systems: int = 25,
        max_ls: int = 5000,
        high_payout_only: Optional[bool] = None,
        min_payout_cr: Optional[int] = None,
        allow_loop: bool = False,
        set_active: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            tel = dict(self._state["telemetry"])
            pref_hp = bool(self._state["ui_state"].get("xeno_high_payout_only", True))
            pref_min = int(self._state["ui_state"].get("xeno_min_payout_cr") or DEFAULT_XENO_MIN_PAYOUT_CR)

        hp_only = pref_hp if high_payout_only is None else bool(high_payout_only)
        min_cr = int(min_payout_cr) if (min_payout_cr is not None and int(min_payout_cr) > 0) else pref_min
        src_sys = str(source_system or tel.get("star_system") or "").strip()
        if not src_sys and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_sys = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_sys:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}

        rng = float(jump_range or tel.get("current_jump_range") or tel.get("max_jump_range") or 40.0)
        params: Dict[str, Any] = {
            "from": src_sys,
            "range": round(rng, 2),
            "radius": round(float(radius or 50.0), 1),
            "max_results": max(1, min(100, int(max_systems or 25))),
            "max_distance": max(100, int(max_ls or 5000)),
            "min_value": max(1_000_000, int(min_cr)) if hp_only else 1_000_000,
            "avoid_thargoids": 1,
            "loop": 1 if allow_loop else 0,
        }
        dest_clean = str(destination_system or "").strip()
        if dest_clean:
            params["to"] = dest_clean

        try:
            result, resolved_source = self._query_spansh_with_nearest_fallback("exobiology/route", params, source_param_key="from")
        except Exception as exc:
            return {"success": False, "error": f"Spansh Xeno-Survey error: {exc}"}

        raw_systems = result.get("result") if isinstance(result.get("result"), list) else (result.get("systems") or [])
        if not isinstance(raw_systems, list) or not raw_systems:
            return {"success": False, "error": "Spansh returned no exobiology targets for that search."}

        raw_hops: List[Dict[str, Any]] = []
        total_distance = 0.0

        for sys_entry in raw_systems:
            if not isinstance(sys_entry, dict):
                continue
            sys_name = str(sys_entry.get("name") or sys_entry.get("system") or "").strip()
            sys_dist = float(sys_entry.get("distance") or 0.0)
            total_distance += sys_dist
            bodies = sys_entry.get("bodies") or []
            if not isinstance(bodies, list):
                continue

            sys_hops: List[Dict[str, Any]] = []
            for b in bodies:
                if not isinstance(b, dict):
                    continue
                body_full = str(b.get("name") or b.get("body") or "").strip()
                body_short = _short_body_name(body_full, sys_name)
                landmarks = b.get("landmarks") or b.get("targets") or []
                targets: List[Dict[str, Any]] = []
                for lm in landmarks:
                    if not isinstance(lm, dict):
                        continue
                    sp_name = str(lm.get("subtype") or lm.get("species") or lm.get("type") or lm.get("name") or "").strip()
                    val = int(lm.get("value") or lm.get("payout") or 0)
                    if not val and sp_name:
                        val = _DEFAULT_BIO_PAYOUTS.get(sp_name.lower(), 1_000_000)
                    if sp_name:
                        targets.append({
                            "species": sp_name,
                            "value": val,
                            "samples": int(lm.get("samples") or 0),
                            "required": 3,
                        })

                if not targets and (b.get("species") or b.get("value")):
                    sp_name = str(b.get("species") or "Unknown Exobiology").strip()
                    targets.append({
                        "species": sp_name,
                        "value": int(b.get("value") or 0),
                        "samples": 0,
                        "required": 3,
                    })

                if not targets:
                    continue

                first_ff = bool(
                    b.get("first_footfall")
                    or b.get("first_footfall_bonus")
                    or (b.get("was_footfalled") is False)
                    or (b.get("footfalled") is False)
                )
                est_payout = sum(t["value"] for t in targets)
                dist_ls = int(round(float(b.get("distance_to_arrival") or b.get("distance_ls") or 0)))
                sys_hops.append({
                    "index": 0,
                    "system": sys_name,
                    "body": body_short or body_full,
                    "body_full": body_full or f"{sys_name} {body_short}".strip(),
                    "first_footfall_bonus": first_ff,
                    "targets": targets,
                    "est_payout": est_payout,
                    "samples_done": 0,
                    "samples_required": 3,
                    "distance_ls": dist_ls,
                    "distance_ly": 0.0,
                    "remaining_ly": 0.0,
                    "status": "pending",
                })

            sys_hops.sort(
                key=lambda h: (
                    -sum(int(t.get("value") or 0) for t in (h.get("targets") or []) if (not hp_only or int(t.get("value") or 0) >= min_cr)),
                    -int(h.get("est_payout") or 0),
                    int(h.get("distance_ls") or 0),
                )
            )
            for s_idx, sh in enumerate(sys_hops):
                sh["distance_ly"] = round(sys_dist if s_idx == 0 else 0.0, 2)
                sh["index"] = len(raw_hops) + 1
                raw_hops.append(sh)

        if not raw_hops:
            return {"success": False, "error": "No biological bodies found in Spansh response."}

        hops, est_survey_value = self._filter_xeno_hops(raw_hops, hp_only, min_cr)
        running_rem = 0.0
        for h in reversed(hops):
            h["remaining_ly"] = round(running_rem, 2)
            running_rem += float(h.get("distance_ly") or 0.0)

        dest_resolved = dest_clean or (hops[-1]["system"] if hops else (raw_hops[-1]["system"] if raw_hops else ""))
        route_obj = {
            "route_type": "xeno",
            "start_system": resolved_source or src_sys,
            "destination_system": dest_resolved,
            "total_hops": len(hops),
            "total_distance_ly": round(total_distance, 2),
            "remaining_ly": round(total_distance, 2),
            "est_survey_value": est_survey_value,
            "high_payout_only": hp_only,
            "min_payout_cr": min_cr,
            "query_params": params,
            "updated_at": time.time(),
            "raw_hops": raw_hops,
            "hops": hops,
        }
        self._recompute_route_progress(route_obj)

        copied_sys = None
        with self._lock:
            self._state["ui_state"]["xeno_high_payout_only"] = hp_only
            self._state["ui_state"]["xeno_min_payout_cr"] = min_cr
            self._state["routes"]["xeno"] = route_obj
            if set_active:
                self._state["active_route_type"] = "xeno"
            self._save_state()
        if set_active:
            copied_sys = self._push_hop_to_clipboard("xeno")

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "xeno",
            "start_system": route_obj["start_system"],
            "destination_system": route_obj["destination_system"],
            "total_hops": len(hops),
            "est_survey_value": est_survey_value,
            "high_payout_only": hp_only,
            "next_hop": cur_hop["system"] if cur_hop else None,
            "next_body": cur_hop.get("body") if cur_hop else None,
            "next_body_full": cur_hop.get("body_full") if cur_hop else None,
            "next_targets": cur_hop.get("targets") if cur_hop else [],
            "next_est_payout": cur_hop.get("est_payout") if cur_hop else 0,
            "next_distance_ls": cur_hop.get("distance_ls") if cur_hop else 0,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
        }

    # --- Plotter 4: Fleet Carrier Router ---

    def plot_carrier_route(
        self,
        destination: str,
        source: Optional[str] = None,
        capacity_used: int = 1000,
        calculate_starting_fuel: bool = True,
        tritium_fuel: int = 1000,
        set_active: bool = True,
    ) -> Dict[str, Any]:
        dest_clean = str(destination or "").strip()
        if not dest_clean:
            return {"success": False, "error": "Destination star system is required."}

        with self._lock:
            tel = dict(self._state["telemetry"])
        src_clean = str(source or tel.get("carrier_poi_system") or tel.get("star_system") or "").strip()
        if not src_clean and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_clean = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_clean:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}

        cap_used = max(0, int(capacity_used if capacity_used is not None else 1000))
        trit_fuel = max(0, int(tritium_fuel if tritium_fuel is not None else 1000))
        calc_start = bool(calculate_starting_fuel)

        params = {
            "source": src_clean,
            "destinations": [dest_clean],
            "capacity_used": cap_used,
            "calculate_starting_fuel": 1 if calc_start else 0,
            "tritium_fuel": trit_fuel,
        }
        try:
            result, resolved_source = self._query_spansh_with_nearest_fallback(
                "fleetcarrier/route",
                params,
                source_param_key="source",
            )
        except Exception as exc:
            return {"success": False, "error": f"Spansh Fleet Carrier Plotter error: {exc}"}

        raw_jumps = (
            result.get("jumps")
            or result.get("route")
            or result.get("result")
            or []
        )
        if not isinstance(raw_jumps, list) or not raw_jumps:
            return {"success": False, "error": "Spansh returned no jumps for that Fleet Carrier route."}

        cur_sys_low = str(tel.get("star_system") or resolved_source).strip().lower()
        hops: List[Dict[str, Any]] = []
        total_tritium_used = 0
        restock_stops = 0
        total_dist = 0.0

        for j in raw_jumps:
            if isinstance(j, dict):
                total_dist += float(j.get("distance") or 0.0)
        if isinstance(result.get("distance"), (int, float)) and float(result["distance"]) > 0:
            total_dist = float(result["distance"])

        cum_dist = 0.0
        for idx, j in enumerate(raw_jumps):
            if not isinstance(j, dict):
                continue
            sys_name = str(j.get("name") or j.get("system") or "").strip()
            dist_ly = round(float(j.get("distance") or 0.0), 2)
            cum_dist += dist_ly
            rem_ly = j.get("distance_to_destination")
            if rem_ly is None:
                rem_ly = max(0.0, total_dist - cum_dist)
            rem_ly = round(float(rem_ly), 2)
            fuel_used = int(round(float(j.get("fuel_used") or 0)))
            fuel_tank = j.get("fuel_in_tank")
            fuel_tank_val = int(round(float(fuel_tank))) if isinstance(fuel_tank, (int, float)) else None
            trit_market = int(j.get("tritium_in_market") or 0)
            restock_flag = bool(j.get("restock_tritium") or j.get("must_restock") or trit_market > 0)
            has_icy_ring = bool(j.get("has_icy_ring") or j.get("icy_ring"))

            total_tritium_used += fuel_used
            if restock_flag:
                restock_stops += 1

            status = "pending"
            if idx == 0 and sys_name.lower() == cur_sys_low:
                status = "completed"

            hops.append({
                "index": len(hops) + 1,
                "system": sys_name,
                "status": status,
                "distance_ly": dist_ly,
                "remaining_ly": rem_ly,
                "fuel_used": fuel_used,
                "fuel_in_tank": fuel_tank_val,
                "tritium_in_market": trit_market,
                "restock_tritium": restock_flag,
                "has_icy_ring": has_icy_ring,
            })

        route_obj = {
            "route_type": "carrier",
            "start_system": resolved_source or (hops[0]["system"] if hops else src_clean),
            "destination_system": dest_clean,
            "total_hops": len(hops),
            "total_jumps": max(0, len(hops) - 1),
            "total_distance_ly": round(total_dist, 2),
            "remaining_ly": round(total_dist, 2),
            "total_tritium_used": total_tritium_used,
            "restock_stops": restock_stops,
            "starting_tritium_fuel": trit_fuel,
            "capacity_used": cap_used,
            "query_params": params,
            "updated_at": time.time(),
            "hops": hops,
        }
        self._recompute_route_progress(route_obj)

        copied_sys = None
        with self._lock:
            self._state["routes"]["carrier"] = route_obj
            if set_active:
                self._state["active_route_type"] = "carrier"
            self._save_state()
        if set_active:
            copied_sys = self._push_hop_to_clipboard("carrier")

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "carrier",
            "start_system": route_obj["start_system"],
            "destination_system": route_obj["destination_system"],
            "total_hops": len(hops),
            "total_jumps": route_obj["total_jumps"],
            "total_tritium_used": total_tritium_used,
            "restock_stops": restock_stops,
            "remaining_ly": route_obj["remaining_ly"],
            "next_hop": cur_hop["system"] if cur_hop else None,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
        }

    # --- Plotter 5: Road to Riches ---

    def plot_road_to_riches(
        self,
        source: Optional[str] = None,
        destination: Optional[str] = None,
        jump_range: Optional[float] = None,
        radius: int = 25,
        max_results: int = 25,
        min_value: int = 500_000,
        use_mapping_value: bool = True,
        max_ls: int = 5000,
        set_active: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            tel = dict(self._state["telemetry"])
        src_clean = str(source or tel.get("carrier_poi_system") or tel.get("star_system") or "").strip()
        if not src_clean and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_clean = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_clean:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}

        dest_clean = str(destination or "").strip()
        rng = float(jump_range or tel.get("current_jump_range") or tel.get("max_jump_range") or 35.0)
        rad_ly = max(5, min(200, int(radius or 25)))
        max_res = max(1, min(100, int(max_results or 25)))
        min_val = max(0, int(min_value if min_value is not None else 500_000))
        max_arr_ls = max(0, int(max_ls if max_ls is not None else 5000))

        params: Dict[str, Any] = {
            "from": src_clean,
            "range": round(rng, 2),
            "radius": rad_ly,
            "max_results": max_res,
            "min_value": min_val,
            "use_mapping_value": 1 if use_mapping_value else 0,
            "max_distance": max_arr_ls,
        }
        if dest_clean:
            params["to"] = dest_clean
        else:
            params["loop"] = 1

        try:
            result, resolved_source = self._query_spansh_with_nearest_fallback(
                "riches/route",
                params,
                source_param_key="from",
            )
        except Exception as exc:
            return {"success": False, "error": f"Spansh Road to Riches error: {exc}"}

        if isinstance(result, list):
            raw_items = result
        elif isinstance(result, dict):
            raw_items = (
                result.get("result")
                if isinstance(result.get("result"), list)
                else (result.get("systems") or result.get("jumps") or [])
            )
        else:
            raw_items = []
        if not isinstance(raw_items, list) or not raw_items:
            return {"success": False, "error": "Spansh returned no systems for Road to Riches."}

        cur_sys_low = str(tel.get("star_system") or resolved_source).strip().lower()
        hops: List[Dict[str, Any]] = []
        est_total_value = 0

        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            sys_name = str(item.get("name") or item.get("system") or "").strip()
            if not sys_name:
                continue
            jumps_step = int(item.get("jumps") or (0 if idx == 0 else 1))
            dist_ly = round(float(item.get("distance") or 0.0), 2)

            bodies_out: List[Dict[str, Any]] = []
            sys_val = 0
            for b in (item.get("bodies") or []):
                if not isinstance(b, dict):
                    continue
                b_full = str(b.get("name") or b.get("body") or "").strip()
                b_short = _short_body_name(b_full, sys_name)
                scan_val = int(round(float(b.get("estimated_scan_value") or b.get("scan_value") or 0)))
                map_val = int(round(float(b.get("estimated_mapping_value") or b.get("mapping_value") or 0)))
                best_val = (map_val if (use_mapping_value and map_val > 0) else scan_val) or int(round(float(b.get("value") or 0)))
                sys_val += best_val
                bodies_out.append({
                    "name": b_full,
                    "short_name": b_short,
                    "subtype": str(b.get("subtype") or b.get("type") or "").strip(),
                    "distance_ls": round(float(b.get("distance_to_arrival") or b.get("distance") or 0.0), 1),
                    "scan_value": scan_val,
                    "mapping_value": map_val,
                    "value": best_val,
                })

            est_total_value += sys_val
            status = "pending"
            if idx == 0 and sys_name.lower() == cur_sys_low and not bodies_out:
                status = "completed"

            hops.append({
                "index": len(hops) + 1,
                "system": sys_name,
                "status": status,
                "jumps_to_next": jumps_step,
                "distance_ly": dist_ly,
                "bodies": bodies_out,
                "est_system_value": sys_val,
            })

        if not hops:
            return {"success": False, "error": "Spansh returned no valid Road to Riches hops."}

        route_obj = {
            "route_type": "riches",
            "start_system": resolved_source or hops[0]["system"],
            "destination_system": dest_clean or f"Loop ({hops[-1]['system']})",
            "total_hops": len(hops),
            "est_total_value": est_total_value,
            "query_params": params,
            "updated_at": time.time(),
            "hops": hops,
        }
        self._recompute_route_progress(route_obj)

        copied_sys = None
        with self._lock:
            self._state["routes"]["riches"] = route_obj
            if set_active:
                self._state["active_route_type"] = "riches"
            self._save_state()
        if set_active:
            copied_sys = self._push_hop_to_clipboard("riches")

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "riches",
            "start_system": route_obj["start_system"],
            "destination_system": route_obj["destination_system"],
            "total_hops": len(hops),
            "est_total_value": est_total_value,
            "next_hop": cur_hop["system"] if cur_hop else None,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
        }

    # --- Journal Event Auto-Advance ---

    def handle_journal_event(
        self,
        event_type: str,
        raw_event: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ev = raw_event if isinstance(raw_event, dict) else {}
        ev_name = str(event_type or ev.get("event") or "").strip()
        changed = False
        advanced_types: List[str] = []
        should_expand_neutron = False
        should_inject_refuel = False

        with self._lock:
            if state_snapshot:
                self.sync_telemetry_from_state(state_snapshot)

            tel = self._state["telemetry"]
            ev_sys = str(ev.get("StarSystem") or tel.get("star_system") or "").strip()
            ev_stn = str(ev.get("StationName") or tel.get("station") or "").strip()
            ev_body = str(ev.get("Body") or ev.get("BodyName") or tel.get("body") or "").strip()

            if ev_name in ("FSDJump", "Location", "CarrierJump"):
                if ev_sys:
                    tel["star_system"] = ev_sys
                if isinstance(ev.get("StarPos"), list) and len(ev["StarPos"]) == 3:
                    tel["star_pos"] = ev["StarPos"]
                if ev_name == "FSDJump":
                    tel["docked"] = False
                    tel["station"] = None
                    tel["is_supercharged"] = False
                    if ev.get("FuelLevel") is not None:
                        try:
                            fl = float(ev["FuelLevel"])
                            if fl >= 0:
                                tel["fuel_level"] = fl
                        except (TypeError, ValueError):
                            pass
                    changed = True

                # Advance Neutron Superhighway on matching StarSystem arrival
                n_route = self._state["routes"].get("neutron")
                arrived_is_fuel = False
                if isinstance(n_route, dict) and n_route.get("hops") and ev_sys:
                    ev_sys_low = ev_sys.lower()
                    matched_idx = None
                    for idx, h in enumerate(n_route["hops"]):
                        if str(h.get("system") or "").strip().lower() == ev_sys_low and h.get("status") != "completed":
                            matched_idx = idx
                            break
                    if matched_idx is not None:
                        arrived_is_fuel = bool(n_route["hops"][matched_idx].get("must_refuel") or n_route["hops"][matched_idx].get("is_fuel_star"))
                        for i in range(matched_idx + 1):
                            n_route["hops"][i]["status"] = "completed"
                        self._recompute_route_progress(n_route)
                        changed = True
                        advanced_types.append("neutron")
                        if (
                            n_route.get("routing_mode") == "galaxy_rolling"
                            and self._count_remaining_resolved_neutron_hops(n_route) <= NEUTRON_ROLLING_EXPAND_THRESHOLD_HOPS
                            and not self._expanding_neutron
                        ):
                            should_expand_neutron = True

                # Live fuel monitor: auto-insert an on-course KGBFOAM refuel stop when tank drops low
                if (
                    ev_name == "FSDJump"
                    and self._state.get("active_route_type") == "neutron"
                    and isinstance(n_route, dict)
                    and n_route.get("hops")
                    and not n_route.get("auto_refuel_active")
                    and not self._injecting_refuel
                    and not arrived_is_fuel
                ):
                    f_cap = float(tel.get("fuel_capacity") or 0.0)
                    f_lvl = float(tel.get("fuel_level") or 0.0)
                    f_max = float(tel.get("fsd_max_fuel") or 5.0)
                    if f_cap > 0 and f_lvl > 0:
                        f_pct = (f_lvl / f_cap) * 100.0
                        is_low_fuel = (f_pct <= NEUTRON_AUTO_REFUEL_PCT) or (f_max > 0 and f_lvl <= f_max * NEUTRON_AUTO_REFUEL_MIN_JUMPS)
                        upcoming = [h for h in n_route["hops"] if isinstance(h, dict) and h.get("status") != "completed"]
                        has_fuel_soon = bool(upcoming) and (
                            bool(upcoming[0].get("must_refuel") or upcoming[0].get("is_fuel_star"))
                            or (len(upcoming) >= 2 and bool(upcoming[1].get("must_refuel")) and f_lvl >= f_max * 1.5)
                        )
                        needs_refuel_hop = len(upcoming) >= 2 or (len(upcoming) == 1 and f_lvl < f_max * 1.25)
                        if is_low_fuel and not has_fuel_soon and needs_refuel_hop:
                            should_inject_refuel = True

                # Advance Fleet Carrier Router on matching CarrierJump / Location arrival
                if ev_name in ("CarrierJump", "Location") and ev_sys:
                    fc_route = self._state["routes"].get("carrier")
                    if isinstance(fc_route, dict) and fc_route.get("hops"):
                        ev_sys_low = ev_sys.lower()
                        matched_idx = None
                        for idx, h in enumerate(fc_route["hops"]):
                            if str(h.get("system") or "").strip().lower() == ev_sys_low and h.get("status") != "completed":
                                matched_idx = idx
                                break
                        if matched_idx is not None:
                            for i in range(matched_idx + 1):
                                fc_route["hops"][i]["status"] = "completed"
                            self._recompute_route_progress(fc_route)
                            changed = True
                            advanced_types.append("carrier")

                # Advance Road to Riches on matching FSDJump / Location arrival
                if ev_name in ("FSDJump", "Location") and ev_sys:
                    r_route = self._state["routes"].get("riches")
                    if isinstance(r_route, dict) and r_route.get("hops"):
                        ev_sys_low = ev_sys.lower()
                        matched_idx = None
                        for idx, h in enumerate(r_route["hops"]):
                            if str(h.get("system") or "").strip().lower() == ev_sys_low and h.get("status") != "completed":
                                matched_idx = idx
                                break
                        if matched_idx is not None:
                            for i in range(matched_idx + 1):
                                r_route["hops"][i]["status"] = "completed"
                            self._recompute_route_progress(r_route)
                            changed = True
                            advanced_types.append("riches")

            elif ev_name == "Docked":
                tel["docked"] = True
                if ev_sys:
                    tel["star_system"] = ev_sys
                if ev_stn:
                    tel["station"] = ev_stn

                # Advance Cargo Vector on matching Docked stop
                c_route = self._state["routes"].get("cargo")
                if isinstance(c_route, dict) and c_route.get("hops") and ev_sys:
                    ev_sys_low = ev_sys.lower()
                    ev_stn_low = ev_stn.lower()
                    matched_idx = None
                    for idx, h in enumerate(c_route["hops"]):
                        if h.get("status") == "completed":
                            continue
                        h_sys = str(h.get("system") or "").strip().lower()
                        h_stn = str(h.get("station") or "").strip().lower()
                        if h_sys == ev_sys_low and (not h_stn or not ev_stn_low or h_stn == ev_stn_low):
                            matched_idx = idx
                            break
                    if matched_idx is not None:
                        if (
                            c_route.get("cargo_route_mode") == "loop"
                            and matched_idx == len(c_route["hops"]) - 1
                            and len(c_route["hops"]) >= 3
                        ):
                            # Endless A <-> B loop repeat: keep A (hop #1) completed, cycle to B (hop #2)
                            c_route["hops"][0]["status"] = "completed"
                            for i in range(1, len(c_route["hops"])):
                                c_route["hops"][i]["status"] = "pending"
                            c_route["loop_cycles_completed"] = int(c_route.get("loop_cycles_completed") or 0) + 1
                        else:
                            for i in range(matched_idx + 1):
                                c_route["hops"][i]["status"] = "completed"
                        self._recompute_route_progress(c_route)
                        changed = True
                        advanced_types.append("cargo")

                # Advance Shadow Run on matching Docked stop
                s_route = self._state["routes"].get("shadow")
                if isinstance(s_route, dict) and s_route.get("hops") and ev_sys:
                    ev_sys_low = ev_sys.lower()
                    ev_stn_low = ev_stn.lower()
                    matched_idx = None
                    for idx, h in enumerate(s_route["hops"]):
                        if h.get("status") == "completed":
                            continue
                        h_sys = str(h.get("system") or "").strip().lower()
                        h_stn = str(h.get("station") or "").strip().lower()
                        if h_sys == ev_sys_low and (not h_stn or not ev_stn_low or h_stn == ev_stn_low):
                            matched_idx = idx
                            break
                    if matched_idx is not None:
                        for i in range(matched_idx + 1):
                            s_route["hops"][i]["status"] = "completed"
                        self._recompute_route_progress(s_route)
                        changed = True
                        advanced_types.append("shadow")

            elif ev_name == "JetConeBoost":
                tel["is_supercharged"] = True
                changed = True

            elif ev_name == "FuelScoop":
                if ev.get("Total") is not None:
                    try:
                        fl = float(ev["Total"])
                        if fl >= 0:
                            tel["fuel_level"] = fl
                            changed = True
                            n_route = self._state["routes"].get("neutron")
                            f_cap = float(tel.get("fuel_capacity") or 0.0)
                            if (
                                isinstance(n_route, dict)
                                and n_route.get("auto_refuel_active")
                                and f_cap > 0
                                and (fl / f_cap) * 100.0 >= NEUTRON_AUTO_REFUEL_RESET_PCT
                            ):
                                n_route["auto_refuel_active"] = False
                    except (TypeError, ValueError):
                        pass

            elif ev_name in ("LoadGame", "RefuelAll"):
                if ev.get("FuelLevel") is not None:
                    try:
                        fl = float(ev["FuelLevel"])
                        if fl >= 0:
                            tel["fuel_level"] = fl
                            changed = True
                            if ev_name == "RefuelAll":
                                n_route = self._state["routes"].get("neutron")
                                if isinstance(n_route, dict) and n_route.get("auto_refuel_active"):
                                    n_route["auto_refuel_active"] = False
                    except (TypeError, ValueError):
                        pass

            elif ev_name == "Undocked":
                tel["docked"] = False
                tel["station"] = None

            elif ev_name == "Loadout":
                if ev.get("MaxJumpRange"):
                    try:
                        tel["max_jump_range"] = round(float(ev["MaxJumpRange"]), 2)
                    except (TypeError, ValueError):
                        pass
                if ev.get("CargoCapacity") is not None:
                    try:
                        tel["cargo_capacity"] = int(ev["CargoCapacity"])
                    except (TypeError, ValueError):
                        pass
                if ev.get("UnladenMass"):
                    try:
                        tel["unladen_mass"] = float(ev["UnladenMass"])
                    except (TypeError, ValueError):
                        pass
                f_cap = ev.get("FuelCapacity")
                if isinstance(f_cap, dict):
                    if f_cap.get("Main") is not None:
                        try:
                            tel["fuel_capacity"] = float(f_cap["Main"])
                        except (TypeError, ValueError):
                            pass
                    if f_cap.get("Reserve") is not None:
                        try:
                            tel["fuel_reserve_capacity"] = float(f_cap["Reserve"])
                        except (TypeError, ValueError):
                            pass
                if isinstance(ev.get("Modules"), list):
                    specs = extract_fsd_loadout_specs(ev["Modules"])
                    tel["fsd_booster_bonus"] = specs["fsd_booster_bonus"]
                    tel["fsd_max_fuel"] = specs["fsd_max_fuel"]
                    tel["fsd_optimal_mass"] = specs["fsd_optimal_mass"]
                    tel["fsd_fuel_power"] = specs["fsd_fuel_power"]
                    tel["has_mkii_fsd"] = bool(specs.get("has_mkii_fsd"))
                self._recompute_telemetry_jump_ranges(tel)
                changed = True

            elif ev_name == "Cargo":
                c_count: Optional[float] = None
                if ev.get("Count") is not None:
                    try:
                        c_count = max(0.0, float(ev["Count"]))
                    except (TypeError, ValueError):
                        c_count = None
                elif isinstance(ev.get("Inventory"), list):
                    try:
                        c_count = max(
                            0.0,
                            sum(float(item.get("Count") or 0.0) for item in ev["Inventory"] if isinstance(item, dict)),
                        )
                    except (TypeError, ValueError):
                        c_count = None
                if c_count is not None:
                    tel["cargo_count"] = c_count
                    self._recompute_telemetry_jump_ranges(tel)
                    changed = True

            elif ev_name == "Scan":
                if ev.get("WasFootfalled") is False:
                    pop_raw = tel.get("system_population")
                    sys_populated = False
                    if pop_raw is not None:
                        try:
                            sys_populated = int(pop_raw) > 0
                        except (TypeError, ValueError):
                            sys_populated = False
                    if not sys_populated:
                        x_route = self._state["routes"].get("xeno")
                        scan_body = str(ev.get("BodyName") or "").strip().lower()
                        if isinstance(x_route, dict) and scan_body:
                            for h in (x_route.get("hops") or []) + (x_route.get("raw_hops") or []):
                                hb_full = str(h.get("body_full") or "").strip().lower()
                                hb_short = str(h.get("body") or "").strip().lower()
                                if scan_body in (hb_full, hb_short) or (ev_sys and scan_body == f"{ev_sys.lower()} {hb_short}"):
                                    h["first_footfall_bonus"] = True
                                    changed = True

            elif ev_name == "ScanOrganic":
                x_route = self._state["routes"].get("xeno")
                if isinstance(x_route, dict) and x_route.get("hops"):
                    scan_type = str(ev.get("ScanType") or "").strip().lower()
                    sample_count = {"log": 1, "sample": 2, "analyse": 3}.get(scan_type, 0)
                    species_loc = str(ev.get("Species_Localised") or ev.get("Species") or "").strip().lower()
                    ev_sys_low = ev_sys.lower()
                    ev_body_low = ev_body.lower()

                    if sample_count > 0:
                        target_hop = None
                        for h in x_route["hops"]:
                            if h.get("status") == "completed":
                                continue
                            h_sys_low = str(h.get("system") or "").strip().lower()
                            h_body_full = str(h.get("body_full") or "").strip().lower()
                            h_body_short = str(h.get("body") or "").strip().lower()
                            sys_match = (not ev_sys_low) or (h_sys_low == ev_sys_low)
                            body_match = (not ev_body_low) or (ev_body_low in (h_body_full, h_body_short)) or ev_body_low.endswith(f" {h_body_short}")
                            if sys_match and body_match:
                                target_hop = h
                                break
                        if target_hop is not None:
                            targets = target_hop.get("targets") or []
                            matched_target = None
                            if species_loc:
                                for t in targets:
                                    sp_l = str(t.get("species") or "").strip().lower()
                                    if sp_l == species_loc or species_loc in sp_l or sp_l in species_loc:
                                        matched_target = t
                                        break
                            if matched_target is None and targets:
                                for t in targets:
                                    if int(t.get("samples") or 0) < 3:
                                        matched_target = t
                                        break
                            if matched_target is not None:
                                matched_target["samples"] = max(int(matched_target.get("samples") or 0), sample_count)
                            target_hop["samples_done"] = max(int(target_hop.get("samples_done") or 0), sample_count)
                            # Mirror to raw_hops too so toggling filter preserves sample counts
                            for rh in (x_route.get("raw_hops") or []):
                                if rh.get("system") == target_hop.get("system") and rh.get("body") == target_hop.get("body"):
                                    rh["samples_done"] = target_hop["samples_done"]
                                    if matched_target is not None:
                                        for rt in (rh.get("targets") or []):
                                            if rt.get("species") == matched_target.get("species"):
                                                rt["samples"] = matched_target["samples"]

                            all_done = all(int(t.get("samples") or 0) >= 3 for t in targets) if targets else (sample_count >= 3)
                            if all_done or (len(targets) <= 1 and sample_count >= 3):
                                target_hop["status"] = "completed"
                                self._recompute_route_progress(x_route)
                                advanced_types.append("xeno")
                            changed = True

            if changed:
                self._save_state()

        active_rt = self._state.get("active_route_type")
        copied = None
        if active_rt and active_rt in advanced_types:
            copied = self._push_hop_to_clipboard(active_rt)
        if should_expand_neutron:
            self.expand_neutron_window(sync=False)
        if should_inject_refuel:
            self.inject_live_refuel_stop(sync=False)
        return {"changed": changed, "advanced": advanced_types, "clipboard_copied": copied}

    # --- UI & Quick Actions ---

    def set_active_route(self, route_type: Optional[str]) -> Dict[str, Any]:
        with self._lock:
            if not route_type:
                self._state["active_route_type"] = None
                self._save_state()
                return {"success": True, **self.get_snapshot()}
            rt = str(route_type).strip().lower()
            if rt not in VALID_ROUTE_TYPES:
                return {"success": False, "error": f"Unknown route type '{route_type}'."}
            if not self._state["routes"].get(rt):
                return {"success": False, "error": f"No {ROUTE_LABELS[rt]} route is currently plotted."}
            self._state["active_route_type"] = rt
            self._save_state()
        copied = self._push_hop_to_clipboard(rt)
        return {"success": True, "clipboard_copied": copied, **self.get_snapshot()}

    def copy_next_hop(self, route_type: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            rt = (str(route_type).strip().lower() if route_type else None) or self._state.get("active_route_type")
            if not rt or rt not in VALID_ROUTE_TYPES:
                return {"success": False, "error": "No active route selected."}
            route = self._state["routes"].get(rt)
            cur = self._get_current_hop(route)
            if not cur or not cur.get("system"):
                return {"success": False, "error": "No remaining hop to copy."}
            sys_name = str(cur["system"]).strip()
        copied = self._push_hop_to_clipboard(rt)
        return {"success": bool(copied), "system": sys_name, **self.get_snapshot()}

    def copy_system_name(self, system_name: str) -> Dict[str, Any]:
        sys_clean = str(system_name or "").strip()
        if not sys_clean:
            return {"success": False, "error": "System name is empty."}
        try:
            ok = bool(self._clipboard_fn(sys_clean))
        except Exception:
            ok = False
        if ok:
            with self._lock:
                self.last_copied_hop = sys_clean
        return {"success": ok, "system": sys_clean}

    def skip_hop(self, route_type: Optional[str] = None) -> Dict[str, Any]:
        should_expand_neutron = False
        with self._lock:
            rt = (str(route_type).strip().lower() if route_type else None) or self._state.get("active_route_type")
            if not rt or rt not in VALID_ROUTE_TYPES:
                return {"success": False, "error": "No active route selected."}
            route = self._state["routes"].get(rt)
            if not isinstance(route, dict) or not route.get("hops"):
                return {"success": False, "error": "No hops in active route."}
            cur = self._get_current_hop(route)
            if cur is None:
                return {"success": False, "error": "All hops already completed."}
            cur["status"] = "completed"
            self._recompute_route_progress(route)
            if (
                rt == "neutron"
                and route.get("routing_mode") == "galaxy_rolling"
                and self._count_remaining_resolved_neutron_hops(route) <= NEUTRON_ROLLING_EXPAND_THRESHOLD_HOPS
                and not self._expanding_neutron
            ):
                should_expand_neutron = True
            self._save_state()
        copied = self._push_hop_to_clipboard(rt)
        if should_expand_neutron:
            self.expand_neutron_window(sync=False)
        return {"success": True, "clipboard_copied": copied, **self.get_snapshot()}

    def clear_route(self, route_type: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            rt = (str(route_type).strip().lower() if route_type else None) or self._state.get("active_route_type")
            if not rt or rt not in VALID_ROUTE_TYPES:
                self._state["active_route_type"] = None
                self._save_state()
                return {"success": True, **self.get_snapshot()}
            self._state["routes"][rt] = None
            if self._state.get("active_route_type") == rt:
                # Fall back to another populated route if any, else None
                fallback = next((cand for cand in VALID_ROUTE_TYPES if self._state["routes"].get(cand)), None)
                self._state["active_route_type"] = fallback
            self._save_state()
        return {"success": True, **self.get_snapshot()}

    def set_section_collapsed(self, section: str, collapsed: bool) -> Dict[str, Any]:
        sec = str(section or "").strip().lower()
        if sec not in VALID_ROUTE_TYPES:
            return {"success": False, "error": f"Unknown plotter section '{section}'."}
        with self._lock:
            self._state["ui_state"]["collapsed"][sec] = bool(collapsed)
            self._save_state()
        return {"success": True, **self.get_snapshot()}

    def set_cargo_facility_filter(self, facility_filter: str, replot: bool = True) -> Dict[str, Any]:
        ff = str(facility_filter or "").strip().lower()
        if ff not in VALID_CARGO_FILTERS:
            return {"success": False, "error": f"Invalid cargo facility filter '{facility_filter}'."}
        with self._lock:
            self._state["ui_state"]["cargo_facility_filter"] = ff
            existing_cargo = self._state["routes"].get("cargo")
            qparams = dict(existing_cargo.get("query_params") or {}) if isinstance(existing_cargo, dict) else None
            is_active = (self._state.get("active_route_type") == "cargo")

        if isinstance(existing_cargo, dict):
            if replot and qparams:
                replot_res = self.plot_cargo_vector(
                    source_system=qparams.get("system"),
                    source_station=qparams.get("station"),
                    max_hops=int(qparams.get("max_hops") or 5),
                    jump_range=qparams.get("max_hop_distance"),
                    cargo_capacity=qparams.get("max_cargo"),
                    starting_capital=qparams.get("starting_capital"),
                    pad_size=("L" if qparams.get("requires_large_pad") else "M"),
                    facility_filter=ff,
                    max_ls=int(qparams.get("max_system_distance") or 5000),
                    allow_loop=bool(qparams.get("loop")),
                    set_active=is_active,
                )
                if replot_res.get("success"):
                    return {"success": True, "replotted": True, **self.get_snapshot()}

            # Fallback to local filtering of cached raw_hops if offline or no query params
            with self._lock:
                raw_hops = existing_cargo.get("raw_hops") or existing_cargo.get("hops") or []
                existing_cargo["hops"] = self._filter_cargo_hops(raw_hops, ff)
                existing_cargo["facility_filter"] = ff
                self._recompute_route_progress(existing_cargo)
                self._save_state()
                return {"success": True, "replotted": False, **self.get_snapshot()}

        with self._lock:
            self._save_state()
        return {"success": True, **self.get_snapshot()}

    def update_ui_prefs(self, prefs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not isinstance(prefs, dict):
            return {"success": True, **self.get_snapshot()}
        replot_xeno = False
        replot_cargo_filter = False
        with self._lock:
            ui = self._state["ui_state"]
            if prefs.get("cargo_route_mode") in VALID_CARGO_ROUTE_MODES:
                ui["cargo_route_mode"] = str(prefs["cargo_route_mode"]).strip().lower()
            if prefs.get("cargo_facility_filter") in VALID_CARGO_FILTERS:
                ff = str(prefs["cargo_facility_filter"]).strip().lower()
                if ff != ui.get("cargo_facility_filter"):
                    ui["cargo_facility_filter"] = ff
                    replot_cargo_filter = True
            for k_name, lo, hi in (
                ("cargo_max_hops", 1, 20),
                ("xeno_radius", 5, 250),
                ("riches_stops", 1, 100),
                ("riches_radius", 5, 250),
                ("riches_min_value", 0, 10_000_000),
                ("shadow_hops", 2, 20),
                ("shadow_max_leg_ly", 10, 180),
            ):
                if prefs.get(k_name) not in (None, ""):
                    try:
                        ui[k_name] = max(lo, min(hi, int(round(float(prefs[k_name])))))
                    except (TypeError, ValueError):
                        pass
            if "xeno_high_payout_only" in prefs and prefs["xeno_high_payout_only"] is not None:
                hp = bool(prefs["xeno_high_payout_only"])
                if hp != bool(ui.get("xeno_high_payout_only", True)):
                    ui["xeno_high_payout_only"] = hp
                    replot_xeno = True
            if replot_cargo_filter:
                c_route = self._state["routes"].get("cargo")
                if isinstance(c_route, dict):
                    raw_hops = c_route.get("raw_hops") or c_route.get("hops") or []
                    c_route["hops"] = self._filter_cargo_hops(raw_hops, ui["cargo_facility_filter"])
                    c_route["facility_filter"] = ui["cargo_facility_filter"]
                    self._recompute_route_progress(c_route)
            if replot_xeno:
                x_route = self._state["routes"].get("xeno")
                if isinstance(x_route, dict):
                    raw_hops = x_route.get("raw_hops") or x_route.get("hops") or []
                    min_cr = int(ui.get("xeno_min_payout_cr") or DEFAULT_XENO_MIN_PAYOUT_CR)
                    hops, total_val = self._filter_xeno_hops(raw_hops, ui["xeno_high_payout_only"], min_cr)
                    x_route["hops"] = hops
                    x_route["est_survey_value"] = total_val
                    x_route["high_payout_only"] = ui["xeno_high_payout_only"]
                    self._recompute_route_progress(x_route)
            self._save_state()
        return {"success": True, **self.get_snapshot()}

    def set_cargo_route_mode(self, mode: str) -> Dict[str, Any]:
        m = str(mode or "").strip().lower()
        if m not in VALID_CARGO_ROUTE_MODES:
            return {"success": False, "error": f"Invalid cargo route mode '{mode}'. Use 'loop' or 'multi_hop'."}
        with self._lock:
            self._state["ui_state"]["cargo_route_mode"] = m
            self._save_state()
        return {"success": True, "cargo_route_mode": m, **self.get_snapshot()}

    def set_shadow_route(self, run_snapshot: Dict[str, Any], set_active: bool = True) -> Dict[str, Any]:
        if not isinstance(run_snapshot, dict):
            return {"success": False, "error": "Invalid Shadow Run snapshot."}
        legs = run_snapshot.get("legs") or []
        if not isinstance(legs, list) or not legs:
            return {"success": False, "error": "Shadow Run has no legs."}

        cur_leg_idx = int(run_snapshot.get("current_leg_index") or 0)
        raw_hops = run_snapshot.get("hops") if isinstance(run_snapshot.get("hops"), list) else []
        hop_jumps_map: Dict[int, int] = {}
        for rh in raw_hops:
            if isinstance(rh, dict) and rh.get("hop_index") is not None:
                hop_jumps_map[int(rh["hop_index"])] = int(rh.get("jumps") or 1)

        total_dist_ly = 0.0
        for leg in legs:
            if isinstance(leg, dict) and isinstance(leg.get("distance_ly"), (int, float)):
                total_dist_ly += float(leg["distance_ly"])
        if total_dist_ly <= 0.0 and isinstance(run_snapshot.get("total_ly"), (int, float)):
            total_dist_ly = float(run_snapshot["total_ly"])

        running_remaining = total_dist_ly
        hops_out: List[Dict[str, Any]] = []
        for idx, leg in enumerate(legs):
            if not isinstance(leg, dict):
                continue
            status = "completed" if idx < cur_leg_idx else ("current" if idx == cur_leg_idx else "pending")
            d_ly = float(leg.get("distance_ly") or 0.0)
            hop_rem = max(0.0, running_remaining)
            running_remaining = max(0.0, running_remaining - d_ly)
            hops_out.append({
                "index": len(hops_out) + 1,
                "system": str(leg.get("system") or "").strip(),
                "station": str(leg.get("station") or "").strip(),
                "status": status,
                "leg_type": str(leg.get("leg_type") or ("illegal" if leg.get("action") == "buy" else "sell")),
                "action": str(leg.get("action") or ""),
                "sell_hint": str(leg.get("sell_hint") or ""),
                "buy_hint": str(leg.get("buy_hint") or ""),
                "cargo_hint": str(leg.get("cargo_hint") or ""),
                "destination_system": str(leg.get("destination_system") or ""),
                "destination_station": str(leg.get("destination_station") or ""),
                "pad_size": str(leg.get("pad") or "M").strip(),
                "distance_ls": leg.get("distance_ls"),
                "distance_ly": round(d_ly, 2),
                "remaining_ly": round(hop_rem, 2),
                "risk_level": str(leg.get("risk_level") or "medium"),
                "drop_security": str(leg.get("drop_security") or ""),
                "est_profit_label": str(leg.get("est_profit_label") or ""),
                "is_final_destination": bool(leg.get("is_final_destination")),
            })

        if not hops_out:
            return {"success": False, "error": "Shadow Run contains no navigable stops."}

        total_jumps = sum(hop_jumps_map.values()) if hop_jumps_map else len(hops_out)
        route_obj = {
            "route_type": "shadow",
            "start_system": hops_out[0]["system"],
            "destination_system": hops_out[-1]["system"],
            "total_hops": len(hops_out),
            "total_jumps": total_jumps,
            "total_distance_ly": round(total_dist_ly, 2),
            "remaining_ly": round(total_dist_ly, 2),
            "est_total_profit_label": str(run_snapshot.get("total_est_profit_label") or ""),
            "hops": hops_out,
        }
        self._recompute_route_progress(route_obj)
        with self._lock:
            self._state["routes"]["shadow"] = route_obj
            if run_snapshot.get("requested_hops") is not None:
                try:
                    self._state["ui_state"]["shadow_hops"] = max(2, min(20, int(run_snapshot["requested_hops"])))
                except (TypeError, ValueError):
                    pass
            elif run_snapshot.get("total_hops") is not None:
                try:
                    self._state["ui_state"]["shadow_hops"] = max(2, min(20, int(run_snapshot["total_hops"])))
                except (TypeError, ValueError):
                    pass
            if run_snapshot.get("max_leg_ly") is not None:
                try:
                    self._state["ui_state"]["shadow_max_leg_ly"] = max(10, min(180, int(round(float(run_snapshot["max_leg_ly"])))))
                except (TypeError, ValueError):
                    pass
            if set_active:
                self._state["active_route_type"] = "shadow"
            self._save_state()
        copied = self._push_hop_to_clipboard("shadow")
        return {"success": True, "clipboard_copied": copied, **self.get_snapshot()}

    def set_xeno_high_payout_only(
        self,
        enabled: bool,
        min_payout_cr: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            hp = bool(enabled)
            self._state["ui_state"]["xeno_high_payout_only"] = hp
            if min_payout_cr is not None:
                self._state["ui_state"]["xeno_min_payout_cr"] = max(0, int(min_payout_cr))
            min_cr = int(self._state["ui_state"].get("xeno_min_payout_cr") or DEFAULT_XENO_MIN_PAYOUT_CR)
            x_route = self._state["routes"].get("xeno")
            if isinstance(x_route, dict):
                raw_hops = x_route.get("raw_hops") or x_route.get("hops") or []
                hops, total_val = self._filter_xeno_hops(raw_hops, hp, min_cr)
                x_route["hops"] = hops
                x_route["est_survey_value"] = total_val
                x_route["high_payout_only"] = hp
                x_route["min_payout_cr"] = min_cr
                self._recompute_route_progress(x_route)
            self._save_state()
        return {"success": True, **self.get_snapshot()}
