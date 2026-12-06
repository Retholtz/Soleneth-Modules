"""
Bundled First-Party GameExtension for Elite Dangerous.
Houses all Elite-specific runtime subsystems (Spansh Plotter, EDDN Sync, System Intel,
Ambient Radio Chatter, and future Journal Indexer) outside of `core/`.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from core.game_extensions import GameExtension
from core.logger import get_logger

from .ambient_radio import AmbientRadioEngine
from .eddn_sync import EddnUploaderWorker
from .plotter import ElitePlotterManager, is_elite_dangerous_game

logger = get_logger("EliteDangerousExtension")


class EliteDangerousExtension(GameExtension):
    module_id = "elite_dangerous"
    version = "1.0.0"
    author = "Soleneth"
    description = (
        "Official Elite Dangerous extension: Spansh Plotter, EDDN Sync, "
        "System Intel, Ambient Radio Chatter, and Carrier Crews."
    )

    def __init__(self) -> None:
        self.game_manager: Any = None
        self.engine: Any = None
        self.plotter: Optional[ElitePlotterManager] = None
        self.eddn_worker: Optional[EddnUploaderWorker] = None
        self.ambient_radio: Optional[AmbientRadioEngine] = None

    def matches_game(self, game_id: str, profile: Optional[Dict[str, Any]] = None) -> bool:
        return bool(is_elite_dangerous_game(game_id, profile))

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
        else:
            self.plotter = self.plotter or ElitePlotterManager()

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


def create_extension() -> EliteDangerousExtension:
    return EliteDangerousExtension()
