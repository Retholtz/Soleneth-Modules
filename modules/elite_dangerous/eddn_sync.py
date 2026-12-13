"""
core/eddn_sync.py - Deterministic Elite Dangerous Data Network (EDDN) Uploader & Conflict Guard.

Zero LLM tokens. Strictly scoped to Elite Dangerous live sessions.
Features:
- Known EDDN uploader process detection (EDMarketConnector.exe, EDDiscovery.exe, EDDI.exe, EDCoPilot.exe when configured)
- Automatic conflict suppression against companion_apps marked `syncs_eddn` or running EDDN processes
- Privacy sanitizer stripping Commander, FID, Credits, *_Localised, and personal ship/reputation fields
- Live-only client guard (ignores Beta/Legacy journal headers)
- Local queue for Scan / FSSBodySignals / ScanOrganic when "Delay Exobiology Sync Until Docked" is enabled
- Asynchronous background POST to https://eddn.edcd.io:4430/upload/
"""

import copy
import hashlib
import json
import os
import queue
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Set

from .plotter import is_elite_dangerous_game
from core.logger import get_logger
from core.paths import user_data_path
from core.version import APP_VERSION

logger = get_logger("EDDNSync")

EDDN_UPLOAD_URL = "https://eddn.edcd.io:4430/upload/"

KNOWN_EDDN_UPLOADER_PROCESSES: Dict[str, str] = {
    "edmarketconnector.exe": "EDMarketConnector (EDMC)",
    "eddiscovery.exe": "EDDiscovery",
    "eddi.exe": "EDDI",
}
EDCOPILOT_PROCESS = "edcopilot.exe"

DISALLOWED_EDDN_FIELDS: Set[str] = {
    "Commander",
    "FID",
    "Credits",
    "Loan",
    "ActiveFine",
    "CockpitBreach",
    "BoostUsed",
    "FuelLevel",
    "FuelUsed",
    "JumpDist",
    "Wanted",
    "MyReputation",
    "SquadronFaction",
    "HappiestSystem",
    "HomeSystem",
    "Passengers",
    "Taxi",
    "Multicrew",
    "Notoriety",
    "CriminalTier",
    "GlobalBounty",
    "GlobalFine",
    "LocalUnconfirmedFactionBounty",
    "LocalUnconfirmedFactionFine",
    "LocalUnconfirmedPowerBounty",
    "LocalUnconfirmedPowerFine",
}

DELAYED_EXOBIO_EVENTS: Set[str] = {"Scan", "FSSBodySignals", "ScanOrganic"}

SCHEMA_REFS: Dict[str, str] = {
    "journal": "https://eddn.edcd.io/schemas/journal/1",
    "fssbodysignals": "https://eddn.edcd.io/schemas/fssbodysignals/1",
    "scanorganic": "https://eddn.edcd.io/schemas/scanorganic/1",
    "codexentry": "https://eddn.edcd.io/schemas/codexentry/1",
}

SUPPORTED_JOURNAL_SCHEMA_EVENTS: Set[str] = {
    "Docked",
    "FSDJump",
    "Location",
    "Scan",
    "CarrierJump",
    "SAASignalsFound",
}


def _get_running_process_names_lower() -> Set[str]:
    try:
        import psutil
        return {
            (p.info.get("name") or "").strip().lower()
            for p in psutil.process_iter(["name"])
            if p.info.get("name")
        }
    except Exception:
        return set()


def _is_edcopilot_eddn_configured() -> bool:
    """Best-effort check for whether EDCoPilot has EDDN enabled in its local config."""
    candidates = [
        os.path.expandvars(r"%LOCALAPPDATA%\EDCoPilot\EDCoPilot.ini"),
        os.path.expandvars(r"%APPDATA%\EDCoPilot\EDCoPilot.ini"),
        r"C:\EDCoPilot\EDCoPilot.ini",
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read().lower()
            if "eddn" in text and any(tok in text for tok in ("eddn=1", "eddn=true", "eddn_enabled=1", "eddn_enabled=true", "upload_eddn=1")):
                return True
        except Exception:
            pass
    return False


def detect_eddn_conflict(
    profile: Optional[Dict[str, Any]],
    running_procs: Optional[Set[str]] = None,
    edcopilot_eddn_fn: Optional[Callable[[], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Detects whether a 3rd-party companion app is configured or running as an EDDN uploader.
    Returns None if clear, or a dict `{app_name, executable, reason, message}` when conflicted.
    """
    running = (
        {str(p).strip().lower() for p in running_procs if str(p).strip()}
        if running_procs is not None
        else _get_running_process_names_lower()
    )

    # 1. Check user-linked companion apps marked as EDDN uploaders
    apps = (profile.get("companion_apps") or []) if isinstance(profile, dict) else []
    if isinstance(apps, list):
        for app in apps:
            if not isinstance(app, dict):
                continue
            if not app.get("syncs_eddn"):
                continue
            app_name = str(app.get("name") or app.get("executable") or app.get("id") or "Companion App").strip()
            exe_low = os.path.basename(str(app.get("executable") or "")).strip().lower()
            exe_stem = os.path.splitext(exe_low)[0] if exe_low else ""
            is_running = bool(
                exe_low and (
                    exe_low in running
                    or f"{exe_low}.exe" in running
                    or (exe_stem and f"{exe_stem}.exe" in running)
                )
            )
            reason = "running" if is_running else "configured"
            return {
                "app_name": app_name,
                "executable": exe_low,
                "reason": reason,
                "message": f"Auto-disabled: {app_name} is {reason} as an EDDN uploader.",
            }

    # 2. Check built-in known EDDN uploader processes
    for proc_exe, display_name in KNOWN_EDDN_UPLOADER_PROCESSES.items():
        if proc_exe in running:
            return {
                "app_name": display_name,
                "executable": proc_exe,
                "reason": "running",
                "message": f"Auto-disabled: {display_name} is running as an EDDN uploader.",
            }

    # 3. Check EDCoPilot.exe if configured for EDDN
    if EDCOPILOT_PROCESS in running:
        chk_fn = edcopilot_eddn_fn or _is_edcopilot_eddn_configured
        try:
            if chk_fn():
                return {
                    "app_name": "EDCoPilot",
                    "executable": EDCOPILOT_PROCESS,
                    "reason": "running",
                    "message": "Auto-disabled: EDCoPilot is running as an EDDN uploader.",
                }
        except Exception:
            pass

    return None


def is_live_client_version(gameversion: Any) -> bool:
    """
    Returns True only for live Elite Dangerous 4.x+ clients.
    Rejects empty, Beta, Alpha, Legacy, Test, or 3.x (Legacy Horizons) headers.
    """
    gv = str(gameversion or "").strip()
    if not gv:
        return False
    low = gv.lower()
    if any(tok in low for tok in ("beta", "alpha", "legacy", "test", "ptu")):
        return False
    if low.startswith("3."):
        return False
    return True


def sanitize_eddn_dict(obj: Any, strip_lat_lon: bool = True) -> Any:
    """Recursively strips private Commander identifiers, localised strings, and disallowed EDDN fields."""
    if isinstance(obj, list):
        return [sanitize_eddn_dict(item, strip_lat_lon=strip_lat_lon) for item in obj]
    if not isinstance(obj, dict):
        return obj

    cleaned: Dict[str, Any] = {}
    for k, v in obj.items():
        ks = str(k)
        if ks in DISALLOWED_EDDN_FIELDS:
            continue
        if ks.endswith("_Localised"):
            continue
        if strip_lat_lon and ks in ("Latitude", "Longitude"):
            continue
        if ks == "Factions" and isinstance(v, list):
            cleaned_factions = []
            for fac in v:
                if isinstance(fac, dict):
                    cleaned_factions.append({
                        fk: fv for fk, fv in fac.items()
                        if fk not in ("MyReputation", "HappiestSystem", "HomeSystem", "SquadronFaction")
                        and not str(fk).endswith("_Localised")
                    })
            cleaned[ks] = cleaned_factions
        else:
            cleaned[ks] = sanitize_eddn_dict(v, strip_lat_lon=strip_lat_lon)
    return cleaned


def format_eddn_payload(
    event_type: str,
    raw_event: Dict[str, Any],
    header: Dict[str, Any],
    system_ctx: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Formats a raw Elite Dangerous journal event into an official EDCD EDDN envelope.
    Returns None for events that are not published to EDDN.
    """
    ev_name = str(event_type or raw_event.get("event") or "").strip()
    if not ev_name:
        return None
    ctx = system_ctx if isinstance(system_ctx, dict) else {}

    schema_ref: Optional[str] = None
    strip_lat_lon = True
    if ev_name in SUPPORTED_JOURNAL_SCHEMA_EVENTS:
        schema_ref = SCHEMA_REFS["journal"]
    elif ev_name == "FSSBodySignals":
        schema_ref = SCHEMA_REFS["fssbodysignals"]
    elif ev_name == "ScanOrganic":
        schema_ref = SCHEMA_REFS["scanorganic"]
        strip_lat_lon = False
    elif ev_name == "CodexEntry":
        schema_ref = SCHEMA_REFS["codexentry"]
    else:
        return None

    msg = sanitize_eddn_dict(copy.deepcopy(raw_event), strip_lat_lon=strip_lat_lon)
    if not isinstance(msg, dict):
        return None

    # Ensure required system context fields are present
    if not msg.get("StarSystem") and ctx.get("star_system"):
        msg["StarSystem"] = ctx["star_system"]
    if msg.get("SystemAddress") is None and ctx.get("system_address") is not None:
        msg["SystemAddress"] = ctx["system_address"]
    if not msg.get("StarPos") and isinstance(ctx.get("star_pos"), list) and len(ctx["star_pos"]) == 3:
        msg["StarPos"] = list(ctx["star_pos"])
    if "horizons" not in msg and ctx.get("horizons") is not None:
        msg["horizons"] = bool(ctx["horizons"])
    if "odyssey" not in msg and ctx.get("odyssey") is not None:
        msg["odyssey"] = bool(ctx["odyssey"])

    if ev_name == "FSSBodySignals":
        allowed_keys = {"timestamp", "event", "BodyName", "BodyID", "Signals", "StarSystem", "SystemAddress", "StarPos", "horizons", "odyssey"}
        msg = {k: v for k, v in msg.items() if k in allowed_keys}

    # EDDN requires StarSystem and StarPos on journal/fssbodysignals/scanorganic
    if not msg.get("StarSystem"):
        return None

    hdr = {
        "uploaderID": str(header.get("uploaderID") or ""),
        "softwareName": "Soleneth",
        "softwareVersion": str(APP_VERSION),
    }
    if header.get("gameversion"):
        hdr["gameversion"] = str(header["gameversion"])
    if header.get("gamebuild"):
        hdr["gamebuild"] = str(header["gamebuild"])

    return {
        "$schemaRef": schema_ref,
        "header": hdr,
        "message": msg,
    }


def _default_eddn_post(url: str, payload: Dict[str, Any], timeout_sec: float = 12.0) -> int:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "eddn.edcd.io":
        raise ValueError(f"Blocked non-EDDN URL: {url}")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": f"Soleneth/{APP_VERSION}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return int(getattr(resp, "status", 200))


class EddnUploaderWorker:
    """
    Deterministic, zero-LLM EDDN upload worker for Elite Dangerous.
    Handles conflict auto-suppression, Beta/Legacy filtering, delayed Exobiology queueing,
    and non-blocking asynchronous HTTP POST delivery.
    """

    def __init__(
        self,
        game_manager: Any,
        queue_path: Optional[str] = None,
        uploader_id_path: Optional[str] = None,
        post_fn: Optional[Callable[[str, Dict[str, Any]], int]] = None,
        running_procs_fn: Optional[Callable[[], Set[str]]] = None,
        start_worker: bool = True,
    ):
        self.game_manager = game_manager
        self._lock = threading.RLock()
        self._using_default_queue_path = not bool(queue_path)
        self.queue_path = queue_path or user_data_path("data", "game_extensions", "elite_dangerous", "eddn_exobio_queue.json")
        if self._using_default_queue_path:
            self._migrate_legacy_queue_file()
        self.uploader_id_path = uploader_id_path or user_data_path("data", "eddn_uploader_id.txt")
        self._post_fn = post_fn or _default_eddn_post
        self._running_procs_fn = running_procs_fn

        self._uploader_id: str = self._load_or_create_uploader_id()
        self._gameversion: str = ""
        self._gamebuild: str = ""
        self._odyssey: Optional[bool] = None
        self._horizons: Optional[bool] = None
        self._uploaded_count: int = 0
        self._last_error: str = ""

        self.exobio_queue: List[Dict[str, Any]] = self._load_exobio_queue()
        self._send_queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        if start_worker:
            self._worker_thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="EDDNUploaderWorker",
            )
            self._worker_thread.start()

    def _migrate_legacy_queue_file(self) -> None:
        """One-time move out of data/games/ so GameManager never loads queue JSON as a game profile."""
        legacy_path = user_data_path("data", "games", "eddn_exobio_queue.json")
        if not os.path.isfile(legacy_path):
            return
        try:
            if not os.path.isfile(self.queue_path):
                parent = os.path.dirname(self.queue_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                os.replace(legacy_path, self.queue_path)
            else:
                os.remove(legacy_path)
        except Exception:
            pass

    def _load_or_create_uploader_id(self) -> str:
        try:
            if os.path.isfile(self.uploader_id_path):
                with open(self.uploader_id_path, "r", encoding="utf-8") as f:
                    existing = f.read().strip()
                if existing:
                    return existing
        except Exception:
            pass
        anon_id = hashlib.sha256(uuid.uuid4().hex.encode("utf-8")).hexdigest()[:32]
        try:
            parent = os.path.dirname(self.uploader_id_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.uploader_id_path, "w", encoding="utf-8") as f:
                f.write(anon_id)
        except Exception:
            pass
        return anon_id

    def _load_exobio_queue(self) -> List[Dict[str, Any]]:
        if os.path.isfile(self.queue_path):
            try:
                with open(self.queue_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return [x for x in data if isinstance(x, dict)]
            except Exception:
                pass
        return []

    def _save_exobio_queue(self) -> None:
        with self._lock:
            parent = os.path.dirname(self.queue_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.queue_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.exobio_queue, f, indent=2)
            os.replace(tmp_path, self.queue_path)

    def _get_running_procs(self) -> Optional[Set[str]]:
        if callable(self._running_procs_fn):
            try:
                return self._running_procs_fn()
            except Exception:
                return None
        return None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                self._send_queue.task_done()
                break
            try:
                status_code = self._post_fn(EDDN_UPLOAD_URL, item)
                if 200 <= int(status_code) < 300:
                    with self._lock:
                        self._uploaded_count += 1
                        self._last_error = ""
                else:
                    with self._lock:
                        self._last_error = f"EDDN HTTP {status_code}"
                    logger.warning("EDDN upload returned HTTP %s", status_code)
            except urllib.error.HTTPError as http_err:
                body_snip = ""
                try:
                    raw_body = http_err.read()
                    if isinstance(raw_body, bytes):
                        body_snip = raw_body.decode("utf-8", errors="replace")
                    elif raw_body is not None:
                        body_snip = str(raw_body)
                    body_snip = " ".join(body_snip.split())[:300]
                except Exception:
                    body_snip = ""
                ev_label = (
                    ((item.get("message") or {}).get("event") if isinstance(item, dict) else None)
                    or (item.get("$schemaRef") if isinstance(item, dict) else None)
                    or "payload"
                )
                reason_txt = body_snip or str(getattr(http_err, "reason", "") or "").strip()
                err_summary = (
                    f"EDDN HTTP {http_err.code} ({ev_label}): {reason_txt}"
                    if reason_txt
                    else f"EDDN HTTP {http_err.code} ({ev_label})"
                )
                with self._lock:
                    self._last_error = err_summary
                logger.warning(
                    "[EDDN] HTTP %s rejection for %s: %s",
                    http_err.code,
                    ev_label,
                    reason_txt or "no details",
                )
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                logger.debug("EDDN upload skipped/failed: %s", exc)
            finally:
                self._send_queue.task_done()

    def flush_send_queue(self, timeout: float = 2.0) -> None:
        """Waits until queued outbound EDDN payloads finish sending (primarily for tests/shutdown)."""
        done_evt = threading.Event()

        def _waiter():
            self._send_queue.join()
            done_evt.set()

        t = threading.Thread(target=_waiter, daemon=True)
        t.start()
        done_evt.wait(timeout=timeout)

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._send_queue.put_nowait(None)
        except Exception:
            pass
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=1.5)

    def sync_client_header_from_state(self, state: Optional[Dict[str, Any]]) -> None:
        if not isinstance(state, dict):
            return
        with self._lock:
            if state.get("gameversion"):
                self._gameversion = str(state["gameversion"]).strip()
            if state.get("gamebuild"):
                self._gamebuild = str(state["gamebuild"]).strip()
            if state.get("odyssey") is not None:
                self._odyssey = bool(state["odyssey"])
            if state.get("horizons") is not None:
                self._horizons = bool(state["horizons"])

    def _check_and_suppress_conflict(self, game_id: str, profile: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(profile, dict):
            return None
        conflict = detect_eddn_conflict(profile, running_procs=self._get_running_procs())
        if conflict and profile.get("eddn_sync_enabled", False):
            profile["eddn_sync_enabled"] = False
            try:
                if hasattr(self.game_manager, "save_profile"):
                    self.game_manager.save_profile(game_id)
                elif hasattr(self.game_manager, "save_profiles"):
                    self.game_manager.save_profiles()
            except Exception:
                pass
            logger.info("EDDN Sync auto-disabled for '%s': %s", game_id, conflict["message"])
        return conflict

    def get_status(self, game_id: str) -> Dict[str, Any]:
        profile = self.game_manager.get_profile(game_id) if hasattr(self.game_manager, "get_profile") else None
        if not is_elite_dangerous_game(game_id, profile):
            return {"success": False, "supported": False, "error": "EDDN Sync is only supported for Elite Dangerous."}

        conflict = self._check_and_suppress_conflict(game_id, profile)
        enabled = bool(profile.get("eddn_sync_enabled", False)) if not conflict else False
        delay_exobio = bool(profile.get("eddn_delay_exobio_until_docked", True))
        with self._lock:
            return {
                "success": True,
                "supported": True,
                "game_id": game_id,
                "enabled": enabled,
                "delay_exobio_until_docked": delay_exobio,
                "conflict": conflict,
                "queued_exobio_count": len(self.exobio_queue),
                "uploaded_count": self._uploaded_count,
                "gameversion": self._gameversion,
                "is_live_client": is_live_client_version(self._gameversion) if self._gameversion else None,
                "last_error": self._last_error,
            }

    def handle_journal_event(
        self,
        game_id: str,
        event_type: str,
        raw_event: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        profile = self.game_manager.get_profile(game_id) if hasattr(self.game_manager, "get_profile") else None
        if not is_elite_dangerous_game(game_id, profile) or not isinstance(profile, dict):
            return {"action": "ignored_non_elite"}

        ev = raw_event if isinstance(raw_event, dict) else {}
        ev_name = str(event_type or ev.get("event") or "").strip()

        with self._lock:
            if state_snapshot:
                self.sync_client_header_from_state(state_snapshot)
            if ev_name in ("Fileheader", "LoadGame"):
                if ev.get("gameversion"):
                    self._gameversion = str(ev["gameversion"]).strip()
                if ev.get("build"):
                    self._gamebuild = str(ev["build"]).strip()
                if ev.get("Odyssey") is not None:
                    self._odyssey = bool(ev["Odyssey"])
                if ev.get("Horizons") is not None:
                    self._horizons = bool(ev["Horizons"])

        # Enforce conflict auto-disable rule on every event
        conflict = self._check_and_suppress_conflict(game_id, profile)
        if conflict:
            return {"action": "auto_disabled", "conflict": conflict}

        if not profile.get("eddn_sync_enabled", False):
            return {"action": "disabled"}

        with self._lock:
            gv = self._gameversion
            gb = self._gamebuild
            ody = self._odyssey
            hor = self._horizons
            uid = self._uploader_id

        if not is_live_client_version(gv):
            return {"action": "skipped_non_live", "gameversion": gv}

        sys_ctx = dict(state_snapshot or {})
        if ody is not None:
            sys_ctx.setdefault("odyssey", ody)
        if hor is not None:
            sys_ctx.setdefault("horizons", hor)

        payload = format_eddn_payload(
            ev_name,
            ev,
            header={
                "uploaderID": uid,
                "gameversion": gv,
                "gamebuild": gb,
            },
            system_ctx=sys_ctx,
        )

        delay_exobio = bool(profile.get("eddn_delay_exobio_until_docked", True))

        if ev_name == "Docked":
            flushed = 0
            if payload is not None:
                self._send_queue.put(payload)
            with self._lock:
                if self.exobio_queue:
                    for q_item in self.exobio_queue:
                        self._send_queue.put(q_item)
                        flushed += 1
                    self.exobio_queue = []
                    self._save_exobio_queue()
            return {"action": "enqueued_and_flushed", "flushed_count": flushed}

        if payload is None:
            return {"action": "ignored_event"}

        if ev_name in DELAYED_EXOBIO_EVENTS and delay_exobio:
            with self._lock:
                self.exobio_queue.append(payload)
                self._save_exobio_queue()
                qlen = len(self.exobio_queue)
            return {"action": "queued_until_docked", "queued_count": qlen}

        self._send_queue.put(payload)
        return {"action": "enqueued"}
