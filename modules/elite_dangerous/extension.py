"""
Bundled First-Party GameExtension for Elite Dangerous.
Houses all Elite-specific runtime subsystems (Spansh Plotter, EDDN Sync, System Intel,
Ambient Radio Chatter, and SQLite Journal Indexer) outside of `core/`.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from core.game_extensions import GameExtension
from core.logger import get_logger

from .ambient_radio import AmbientRadioEngine
from .eddn_sync import EddnUploaderWorker
from .journal_indexer import JournalIndexer
from .plotter import ElitePlotterManager, is_elite_dangerous_game

logger = get_logger("EliteDangerousExtension")


class EliteDangerousExtension(GameExtension):
    module_id = "elite_dangerous"
    version = "1.0.0"
    author = "Soleneth"
    description = (
        "Official Elite Dangerous extension: Spansh Plotter, EDDN Sync, "
        "System Intel, Ambient Radio Chatter, Carrier Crews, and Journal History Indexer."
    )

    def __init__(self) -> None:
        self.game_manager: Any = None
        self.engine: Any = None
        self.plotter: Optional[ElitePlotterManager] = None
        self.eddn_worker: Optional[EddnUploaderWorker] = None
        self.ambient_radio: Optional[AmbientRadioEngine] = None
        self.journal_indexer: Optional[JournalIndexer] = None

    def matches_game(self, game_id: str, profile: Optional[Dict[str, Any]] = None) -> bool:
        return bool(is_elite_dangerous_game(game_id, profile))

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

        if self.ambient_radio is None and game_manager is not None:
            tts_mgr = getattr(engine, "tts_manager", None) if engine is not None else None
            self.ambient_radio = AmbientRadioEngine(
                game_manager,
                engine=engine,
                tts_manager=tts_mgr,
            )
            game_manager.ambient_radio = self.ambient_radio

    def stop(self) -> None:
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
                            "system",
                            "station",
                            "npc",
                            "ship",
                            "top_systems",
                            "top_stations",
                            "top_npcs",
                            "exobiology",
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

        return ["query_commander_history"]

    def handle_bridge_action(
        self,
        action: str,
        payload: Dict[str, Any],
        game_manager: Any = None,
        engine: Any = None,
    ) -> Optional[Dict[str, Any]]:
        if action == "get_commander_history_stats":
            indexer = self.journal_indexer or getattr(
                game_manager or self.game_manager, "ed_journal_indexer", None
            )
            if indexer is None:
                return {"success": False, "error": "Commander history indexer is not initialized."}
            return indexer.get_stats()
        return None


def create_extension() -> EliteDangerousExtension:
    return EliteDangerousExtension()
