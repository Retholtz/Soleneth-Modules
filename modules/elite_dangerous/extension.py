"""
Bundled First-Party GameExtension for Elite Dangerous.
Houses all Elite-specific runtime subsystems (Spansh Plotter, EDDN Sync, System Intel,
Ambient Radio Chatter, and SQLite Journal Indexer) outside of `core/`.
"""

from __future__ import annotations

import math
import os
import time
from typing import Any, Dict, List, Optional

from core.game_extensions import GameExtension
from core.logger import get_logger

from .ambient_radio import AmbientRadioEngine
from .bgs_powerplay import BgsPowerplayTracker
from .callouts import CALLOUT_TOGGLES, EliteCalloutsEngine
from .eddn_sync import EddnUploaderWorker
from .engineering_shopping import EngineeringShoppingManager, normalize_shopping_item_input
from .journal_indexer import JournalIndexer
from .massacre_tracker import MassacreStackTracker
from .material_optimizer import (
    optimize_material_trades,
    parse_ship_build_json,
    resolve_horizons_material,
)
from .plotter import ElitePlotterManager, is_elite_dangerous_game
from .surface_nav import SurfaceNavManager

logger = get_logger("EliteDangerousExtension")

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
        self._profile_extras_cache: Dict[str, Any] = {}
        self._live_carrier_stats: Optional[Dict[str, Any]] = None
        self._live_carrier_system: str = ""
        self._live_reputation: Optional[Dict[str, float]] = None
        self._live_loadout_modules: List[Dict[str, Any]] = []
        self._auto_tab_seq: int = 0
        self._last_auto_tab_event: Optional[Dict[str, Any]] = None

    def matches_game(self, game_id: str, profile: Optional[Dict[str, Any]] = None) -> bool:
        return bool(is_elite_dangerous_game(game_id, profile))

    def get_callout_toggles(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in CALLOUT_TOGGLES]

    def on_callout_settings_changed(self, game_id: str, settings: Dict[str, bool]) -> None:
        if self.callouts is not None:
            self.callouts.on_callout_settings_changed(game_id, settings)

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

        if self.journal_indexer is not None:
            try:
                self.journal_indexer.start()
            except Exception as e:
                logger.debug("[ED_EXT] Error starting journal_indexer: %s", e)

        self._ensure_massacre_tracker(game_manager)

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
            )
            game_manager.ambient_radio = self.ambient_radio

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

    def _ensure_massacre_tracker(self, game_manager: Any = None) -> MassacreStackTracker:
        gm = game_manager or self.game_manager
        indexer = self.journal_indexer or (getattr(gm, "ed_journal_indexer", None) if gm is not None else None)
        target_db = getattr(indexer, "db_path", None) if indexer is not None else None
        if self.massacre_tracker is None:
            self.massacre_tracker = MassacreStackTracker(db_path=target_db)
        elif target_db and os.path.abspath(str(target_db)) != os.path.abspath(self.massacre_tracker.db_path):
            self.massacre_tracker.rebind_db(str(target_db))
        return self.massacre_tracker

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
        if self.ambient_radio is not None:
            try:
                self.ambient_radio.handle_telemetry_event(game_id, event_type, raw_event, state_snapshot)
            except Exception as e:
                logger.debug("[ED_EXT] ambient_radio.handle_telemetry_event error: %s", e)
        try:
            self.shopping_manager.update_from_journal_event(event_type, raw_event)
        except Exception as e:
            logger.debug("[ED_EXT] shopping_manager.update_from_journal_event error: %s", e)
        try:
            self.bgs_powerplay.handle_journal_event(event_type, raw_event)
        except Exception as e:
            logger.debug("[ED_EXT] bgs_powerplay.handle_journal_event error: %s", e)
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

        ev_name = str(event_type or (raw_event.get("event") if isinstance(raw_event, dict) else "") or "").strip()
        if isinstance(raw_event, dict):
            if ev_name == "Loadout" and isinstance(raw_event.get("Modules"), list):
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

        if ev_name in ("Docked", "FSDJump", "SupercruiseEntry", "UnderAttack", "Touchdown", "Disembark"):
            self._auto_tab_seq += 1
            self._last_auto_tab_event = {
                "seq": self._auto_tab_seq,
                "event": ev_name,
                "ts": time.time(),
            }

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
                            if isinstance(sm_ev, dict) and isinstance(sm_ev.get("Items"), list):
                                for it in sm_ev["Items"]:
                                    if not isinstance(it, dict):
                                        continue
                                    mod_name = str(it.get("Name_Localised") or it.get("Name") or "").strip()
                                    if not mod_name:
                                        continue
                                    stored_modules.append({
                                        "name": mod_name,
                                        "system": "In Transit" if it.get("InTransit") else str(it.get("StarSystem") or "").strip(),
                                        "station": str(it.get("StationName") or "").strip(),
                                        "engineering": str(it.get("EngineerModifications") or "").strip(),
                                        "level": it.get("Level"),
                                        "hot": bool(it.get("Hot")),
                                        "buy_price": it.get("BuyPrice"),
                                    })
            except Exception as e:
                logger.debug("[ED_EXT] _get_profile_extras error: %s", e)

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
        out: Dict[str, Any] = {
            "bgs_powerplay": self.bgs_powerplay.get_state_snapshot(),
            "shopping_list": shopping_payload,
            "ed_material_trades": ed_material_trades,
            "ed_massacre_stacks": ed_massacre_stacks,
            "unsold_data": unsold_data,
            "ed_surface_nav": ed_surface_nav,
            "auto_tab_event": dict(self._last_auto_tab_event) if self._last_auto_tab_event else None,
            "auto_tab_prefs": auto_tab_prefs,
            **extras,
        }
        if cargo_cap and (not isinstance(telemetry, dict) or not telemetry.get("cargo_capacity")):
            out["cargo_capacity"] = cargo_cap
        return out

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
            "   - For Fleet Carrier Tritium routing or Road to Riches exploration plotting, call `plot_carrier_route` or `plot_road_to_riches`.\n"
            "   - For active Massacre mission stack counts, lowest-faction Grab Next hints, or stack payout/Cr-per-hour, call `get_massacre_stack_status`.\n"
            "   - For Horizons Material Trader swaps/downgrades needed to cover Engineering Shopping List shortfalls, call `get_material_trader_plan`.\n"
            "   - For Frontier Codex lifetime totals, Pilot's Federation/Navy ranks, monthly session summaries, visited systems, docked stations, encountered/destroyed NPCs, ships, or exobiology scans, call "
            "`query_commander_history`."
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
                "Plots a high-value Road to Riches exploration route via Spansh (point-to-point or local loop) "
                "and copies the first system to the clipboard."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Optional starting star system (defaults to current system)."},
                    "destination": {"type": "string", "description": "Optional destination system (omit for loop mode)."},
                    "jump_range": {"type": "number", "description": "Ship jump range in LY (defaults to active ship)."},
                    "radius": {"type": "integer", "description": "Search radius in LY (default 25)."},
                    "max_results": {"type": "integer", "description": "Maximum systems to include (default 50)."},
                    "min_value": {"type": "integer", "description": "Minimum body scan/map value in Cr (default 500000)."},
                    "use_mapping_value": {"type": "boolean", "description": "Use DSS mapping values (default true)."},
                },
            },
        )
        def plot_road_to_riches(
            source: Optional[str] = None,
            destination: Optional[str] = None,
            jump_range: Optional[float] = None,
            radius: int = 25,
            max_results: int = 50,
            min_value: int = 500000,
            use_mapping_value: bool = True,
        ) -> Dict[str, Any]:
            return ext.handle_bridge_action(
                "plot_spansh_route",
                {
                    "route_type": "riches",
                    "source": source,
                    "destination": destination,
                    "jump_range": jump_range,
                    "radius": radius,
                    "max_results": max_results,
                    "min_value": min_value,
                    "use_mapping_value": use_mapping_value,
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
        ]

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

        if action == "plot_spansh_route":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                plotter = ElitePlotterManager()
                self.plotter = plotter
            rt = str(data.get("route_type") or "neutron").strip().lower()
            if rt == "neutron":
                res = plotter.plot_neutron_route(
                    destination=str(data.get("destination") or ""),
                    source=data.get("source"),
                    jump_range=data.get("jump_range"),
                    efficiency=int(data.get("efficiency") or 60),
                )
            elif rt == "cargo":
                res = plotter.plot_cargo_vector(
                    source_system=data.get("source") or data.get("source_system"),
                    source_station=data.get("source_station"),
                    max_hops=int(data.get("max_hops") or 5),
                    jump_range=data.get("jump_range"),
                    cargo_capacity=data.get("cargo_capacity"),
                    starting_capital=data.get("starting_capital"),
                    facility_filter=data.get("facility_filter"),
                    max_ls=int(data.get("max_ls") or 5000),
                    allow_loop=bool(data.get("allow_loop", True)),
                )
            elif rt == "xeno":
                res = plotter.plot_xeno_survey(
                    source=data.get("source"),
                    destination=data.get("destination"),
                    jump_range=data.get("jump_range"),
                    radius=int(data.get("radius") or 50),
                    max_systems=int(data.get("max_systems") or 30),
                    high_payout_only=bool(data.get("high_payout_only", True)),
                    min_payout_cr=data.get("min_payout_cr"),
                    max_ls=int(data.get("max_ls") or 5000),
                    allow_loop=bool(data.get("allow_loop", True)),
                )
            elif rt == "carrier":
                fc_extras = self._get_profile_extras("elite_dangerous", gm).get("ed_carrier") or {}
                default_fuel = int(fc_extras.get("fuel_level") or 1000)
                spc = fc_extras.get("space_usage") if isinstance(fc_extras.get("space_usage"), dict) else {}
                default_cap = int(spc.get("cargo") or 0) + int(spc.get("crew") or 0) + int(spc.get("ship_packs") or 0) + int(spc.get("module_packs") or 0)
                if default_cap <= 0:
                    default_cap = 1000
                res = plotter.plot_carrier_route(
                    destination=str(data.get("destination") or ""),
                    source=data.get("source"),
                    capacity_used=int(data.get("capacity_used") if data.get("capacity_used") not in (None, "") else default_cap),
                    calculate_starting_fuel=bool(data.get("calculate_starting_fuel", True)),
                    tritium_fuel=int(data.get("tritium_fuel") if data.get("tritium_fuel") not in (None, "") else default_fuel),
                )
            elif rt == "riches":
                res = plotter.plot_road_to_riches(
                    source=data.get("source"),
                    destination=data.get("destination"),
                    jump_range=data.get("jump_range"),
                    radius=int(data.get("radius") or 25),
                    max_results=int(data.get("max_results") or 50),
                    min_value=int(data.get("min_value") if data.get("min_value") not in (None, "") else 500_000),
                    use_mapping_value=bool(data.get("use_mapping_value", True)),
                    max_ls=int(data.get("max_ls") or 5000),
                )
            else:
                res = {"success": False, "error": f"Unsupported route_type '{rt}'."}
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot()}

        if action == "clear_active_route":
            plotter = self.plotter or (getattr(gm, "ed_plotter", None) if gm is not None else None)
            if plotter is None:
                return {"success": False, "ext_action": action, "error": "Plotter unavailable."}
            res = plotter.clear_route(data.get("route_type"))
            return {**res, "ext_action": action, "plotter": plotter.get_snapshot()}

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

        return None


def create_extension() -> EliteDangerousExtension:
    return EliteDangerousExtension()
