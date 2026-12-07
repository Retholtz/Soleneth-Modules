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
import json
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
VALID_ROUTE_TYPES = ("neutron", "cargo", "xeno", "carrier", "riches")
VALID_CARGO_FILTERS = ("ports_only", "ports_and_settlements", "settlements_only")
ROUTE_LABELS = {
    "neutron": "Neutron Superhighway",
    "cargo": "Cargo Vector",
    "xeno": "Xeno-Survey",
    "carrier": "Fleet Carrier Router",
    "riches": "Road to Riches",
}

_ELITE_GAME_IDS = {"elite_dangerous", "elite_dangerous_64"}
_ELITE_EXECUTABLES = {"elitedangerous64.exe"}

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


class ElitePlotterManager:
    """Manages Elite Dangerous Spansh route plotting, clipboard queuing, and live journal progression."""

    def __init__(
        self,
        state_path: Optional[str] = None,
        clipboard_fn: Optional[Callable[[str], bool]] = None,
        http_fn: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None,
        poll_interval_sec: float = 1.0,
    ):
        self._lock = threading.RLock()
        self._using_default_state_path = not bool(state_path)
        self.state_path = state_path or user_data_path("data", "game_extensions", "elite_dangerous", "plotter_state.json")
        if self._using_default_state_path:
            self._migrate_legacy_state_file()
        self._clipboard_fn = clipboard_fn or _default_clipboard_set
        self._http_fn = http_fn or _default_spansh_http
        self._poll_interval_sec = max(0.01, float(poll_interval_sec))
        self.last_copied_hop: str = ""
        self._state: Dict[str, Any] = self._load_state()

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
                "collapsed": {"neutron": False, "cargo": False, "xeno": False, "carrier": False, "riches": False},
                "cargo_facility_filter": "ports_and_settlements",
                "xeno_high_payout_only": True,
                "xeno_min_payout_cr": DEFAULT_XENO_MIN_PAYOUT_CR,
            },
            "telemetry": {
                "star_system": None,
                "station": None,
                "body": None,
                "docked": False,
                "star_pos": None,
                "max_jump_range": 0.0,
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
            if tel_state.get("cargo_capacity") is not None:
                try:
                    cap = int(tel_state["cargo_capacity"])
                    if cap >= 0:
                        t["cargo_capacity"] = cap
                except (TypeError, ValueError):
                    pass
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

    def plot_neutron_route(
        self,
        destination: str,
        source: Optional[str] = None,
        jump_range: Optional[float] = None,
        efficiency: int = 60,
        set_active: bool = True,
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

        rng = float(jump_range or tel.get("max_jump_range") or 35.0)
        eff = max(1, min(100, int(efficiency or 60)))

        params = {
            "from": src_clean,
            "to": dest_clean,
            "range": round(rng, 2),
            "efficiency": eff,
            "supercharge_multiplier": 4,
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
        hops: List[Dict[str, Any]] = []
        total_jump_count = 0
        for idx, j in enumerate(raw_jumps):
            if not isinstance(j, dict):
                continue
            sys_name = str(j.get("system") or j.get("name") or "").strip()
            dist_ly = round(float(j.get("distance_jumped") or j.get("distance") or 0.0), 2)
            rem_ly = j.get("distance_left")
            if rem_ly is None:
                rem_ly = max(0.0, total_dist - sum(h["distance_ly"] for h in hops) - dist_ly)
            rem_ly = round(float(rem_ly), 2)
            is_neutron = bool(j.get("neutron_star") or j.get("is_neutron"))
            star_cls = str(j.get("star_class") or j.get("type") or "").strip()
            star_type = _extract_star_type(star_cls, is_neutron)
            jumps_step = int(j.get("jumps") or (0 if idx == 0 else 1))
            total_jump_count += jumps_step

            status = "pending"
            if idx == 0 and sys_name.lower() == cur_sys_low:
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
                "remaining_ly": rem_ly,
                "jumps_to_next": jumps_step,
            })

        route_obj = {
            "route_type": "neutron",
            "start_system": resolved_source or (hops[0]["system"] if hops else src_clean),
            "destination_system": dest_clean,
            "total_jumps": total_jump_count or max(0, len(hops) - 1),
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

        cur_hop = self._get_current_hop(route_obj)
        return {
            "success": True,
            "route_type": "neutron",
            "start_system": route_obj["start_system"],
            "destination_system": route_obj["destination_system"],
            "total_hops": len(hops),
            "total_jumps": route_obj["total_jumps"],
            "remaining_ly": route_obj["remaining_ly"],
            "next_hop": cur_hop["system"] if cur_hop else None,
            "clipboard_copied": bool(copied_sys),
            "route": route_obj,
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

    def plot_cargo_vector(
        self,
        source_system: Optional[str] = None,
        source_station: Optional[str] = None,
        max_hops: int = 5,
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

        chosen_filter = facility_filter if facility_filter in VALID_CARGO_FILTERS else pref_filter
        src_sys = str(source_system or tel.get("star_system") or "").strip()
        if not src_sys and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_sys = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_sys:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}

        src_stn = str(source_station or tel.get("station") or "").strip()
        rng = float(jump_range or tel.get("max_jump_range") or 30.0)
        cap = int(cargo_capacity if (cargo_capacity is not None and int(cargo_capacity) > 0) else (tel.get("cargo_capacity") or 100))
        cap = max(1, cap)
        capital = int(starting_capital if (starting_capital is not None and int(starting_capital) > 0) else (tel.get("credits") or 10_000_000))
        capital = max(10_000, capital)
        ship_pad = _normalize_pad_size(pad_size or tel.get("ship_pad_size") or "M")
        requires_large = 1 if ship_pad == "L" else 0
        allow_planetary = 0 if chosen_filter == "ports_only" else 1

        params: Dict[str, Any] = {
            "system": src_sys,
            "max_hops": max(1, min(20, int(max_hops or 5))),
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

        try:
            result, resolved_source = self._query_spansh_with_nearest_fallback("trade/route", params, source_param_key="system")
        except Exception as exc:
            return {"success": False, "error": f"Spansh Cargo Vector error: {exc}"}

        raw_legs = result.get("result") if isinstance(result.get("result"), list) else (result.get("route") or result.get("hops") or [])
        if not isinstance(raw_legs, list) or not raw_legs:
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

        hops = self._filter_cargo_hops(raw_hops, chosen_filter)
        # Compute remaining LY backwards
        running_rem = 0.0
        for h in reversed(hops):
            h["remaining_ly"] = round(running_rem, 2)
            running_rem += float(h.get("distance_ly") or 0.0)

        start_sys = hops[0]["system"] if hops else resolved_source
        start_stn = hops[0]["station"] if hops else src_stn
        dest_sys = hops[-1]["system"] if hops else ""
        dest_stn = hops[-1]["station"] if hops else ""

        route_obj = {
            "route_type": "cargo",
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

    # --- Plotter 3: Xeno-Survey (Exobiology Plotter) ---

    @staticmethod
    def _filter_xeno_hops(
        raw_hops: List[Dict[str, Any]],
        high_payout_only: bool,
        min_payout_cr: int = DEFAULT_XENO_MIN_PAYOUT_CR,
    ) -> Tuple[List[Dict[str, Any]], int]:
        filtered: List[Dict[str, Any]] = []
        total_val = 0
        for h in raw_hops:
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

        rng = float(jump_range or tel.get("max_jump_range") or 40.0)
        params: Dict[str, Any] = {
            "from": src_sys,
            "range": round(rng, 2),
            "radius": round(float(radius or 50.0), 1),
            "max_results": max(1, min(100, int(max_systems or 25))),
            "max_distance": max(100, int(max_ls or 5000)),
            "min_value": 1_000_000,  # Fetch broad set so toggling High Payout Only locally can show/hide low-tier bio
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

            for body_idx, b in enumerate(bodies):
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
                raw_hops.append({
                    "index": len(raw_hops) + 1,
                    "system": sys_name,
                    "body": body_short or body_full,
                    "body_full": body_full or f"{sys_name} {body_short}".strip(),
                    "first_footfall_bonus": first_ff,
                    "targets": targets,
                    "est_payout": est_payout,
                    "samples_done": 0,
                    "samples_required": 3,
                    "distance_ls": int(round(float(b.get("distance_to_arrival") or b.get("distance_ls") or 0))),
                    "distance_ly": round(sys_dist if body_idx == 0 else 0.0, 2),
                    "remaining_ly": 0.0,
                    "status": "pending",
                })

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
        src_clean = str(source or tel.get("star_system") or "").strip()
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
        max_results: int = 50,
        min_value: int = 500_000,
        use_mapping_value: bool = True,
        max_ls: int = 5000,
        set_active: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            tel = dict(self._state["telemetry"])
        src_clean = str(source or tel.get("star_system") or "").strip()
        if not src_clean and isinstance(tel.get("star_pos"), list) and len(tel["star_pos"]) == 3:
            src_clean = self.resolve_nearest_system(tel["star_pos"]) or ""
        if not src_clean:
            return {"success": False, "error": "Current star system is unknown; please provide a source system."}

        dest_clean = str(destination or "").strip()
        rng = float(jump_range or tel.get("max_jump_range") or 35.0)
        rad_ly = max(5, min(200, int(radius or 25)))
        max_res = max(1, min(200, int(max_results or 50)))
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

                # Advance Neutron Superhighway on matching StarSystem arrival
                n_route = self._state["routes"].get("neutron")
                if isinstance(n_route, dict) and n_route.get("hops") and ev_sys:
                    ev_sys_low = ev_sys.lower()
                    matched_idx = None
                    for idx, h in enumerate(n_route["hops"]):
                        if str(h.get("system") or "").strip().lower() == ev_sys_low and h.get("status") != "completed":
                            matched_idx = idx
                            break
                    if matched_idx is not None:
                        for i in range(matched_idx + 1):
                            n_route["hops"][i]["status"] = "completed"
                        self._recompute_route_progress(n_route)
                        changed = True
                        advanced_types.append("neutron")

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
                        for i in range(matched_idx + 1):
                            c_route["hops"][i]["status"] = "completed"
                        self._recompute_route_progress(c_route)
                        changed = True
                        advanced_types.append("cargo")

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

            elif ev_name == "Scan":
                if ev.get("WasFootfalled") is False:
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
            self._save_state()
        copied = self._push_hop_to_clipboard(rt)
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
