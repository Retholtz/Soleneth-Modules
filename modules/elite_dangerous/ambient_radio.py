"""
Soleneth - Ambient Radio Chatter Engine (Elite Dangerous)
Provides:
- Rolling Local Traffic Buffer (TTL: 8 min, max 15 entries) populated from
  ShipTargetted/ShipTargeted and NPC ReceiveText (capturing sender metadata while
  ignoring rote message strings).
- Station & Settlement ambient radio comms when docked or within station/settlement proximity.
- Nearby NPC Traffic ambient radio comms when in normal space or supercruise.
- Owned Fleet Carrier & Squadron Carrier recognition (auto-learned from CarrierStats or
  user-configured) with dynamic AI-generated crew welcome storytelling.
"""

from __future__ import annotations

import collections
import random
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from .plotter import is_elite_dangerous_game
from core.logger import get_logger
from core.tts_manager import PRIORITY_AMBIENT, TTSManager

logger = get_logger("AmbientRadio")

FREQUENCY_INTERVALS_SEC: Dict[str, Optional[Tuple[float, float]]] = {
    "off": None,
    "rare": (240.0, 480.0),      # 4-8 min
    "moderate": (120.0, 300.0),  # 2-5 min
    "lively": (60.0, 180.0),     # 1-3 min
}

_LOCALIZED_TOKEN_RE = re.compile(r"^\$[A-Za-z0-9_:#=\-]+;$")


def _clean_ed_str(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or _LOCALIZED_TOKEN_RE.match(s):
        return ""
    if s.startswith("$") and ";" in s:
        # e.g. "$ShipName_Police_Federation;" -> strip prefix/suffix if no localised field was given
        s = s.split(";", 1)[-1].strip()
    return s


def _pick_field(ev: Dict[str, Any], *keys: str) -> str:
    for k in keys:
        val = _clean_ed_str(ev.get(k))
        if val:
            return val
    return ""


class LocalTrafficBuffer:
    """
    In-memory rolling buffer (TTL: 8 minutes, max 15 entries) of nearby NPC ships
    observed from ShipTargetted/ShipTargeted and NPC ReceiveText events.
    """

    def __init__(self, ttl_seconds: float = 480.0, max_entries: int = 15):
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = collections.deque()

    @staticmethod
    def _is_npc_channel(channel: str, sender: str) -> bool:
        ch = str(channel or "").strip().lower()
        snd = str(sender or "").strip().lower()
        if ch in ("player", "wing", "squadron", "friend", "voicechat", "squadleader"):
            return False
        if snd.startswith("cmdr "):
            return False
        if ch == "npc":
            return True
        # Blank or 'local' channel with a non-CMDR sender (e.g. Cruise Ship / System Authority)
        if ch in ("", "local", "starsystem"):
            return bool(snd)
        return False

    def prune(self, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else float(now)
        cutoff = ts - self.ttl_seconds
        with self._lock:
            kept = [e for e in self._entries if float(e.get("last_seen", 0.0)) >= cutoff]
            self._entries = collections.deque(kept[-self.max_entries:], maxlen=self.max_entries)

    def _upsert(self, entry: Dict[str, Any], now: float) -> Dict[str, Any]:
        self.prune(now=now)
        key = str(entry.get("key") or "").strip().lower()
        with self._lock:
            existing_idx = next(
                (i for i, e in enumerate(self._entries) if str(e.get("key") or "").lower() == key),
                None,
            )
            if existing_idx is not None:
                merged = dict(self._entries[existing_idx])
                for k, v in entry.items():
                    if v not in (None, "", 0):
                        merged[k] = v
                merged["last_seen"] = now
                del self._entries[existing_idx]
                self._entries.append(merged)
                return dict(merged)

            entry["last_seen"] = now
            entry.setdefault("last_spoken", 0.0)
            if len(self._entries) >= self.max_entries:
                self._entries.popleft()
            self._entries.append(entry)
            return dict(entry)

    def record_ship_targeted(self, raw_event: Dict[str, Any], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not isinstance(raw_event, dict):
            return None
        if raw_event.get("TargetLocked") is False:
            return None
        pilot = _pick_field(raw_event, "PilotName_Localised", "PilotName")
        ship = _pick_field(raw_event, "Ship_Localised", "Ship")
        if not pilot and not ship:
            return None
        if pilot.lower().startswith("cmdr "):
            return None

        faction = _pick_field(raw_event, "Faction")
        legal = _pick_field(raw_event, "LegalStatus")
        bounty = raw_event.get("Bounty") or 0
        key = (pilot or ship).lower()
        ts = time.time() if now is None else float(now)
        return self._upsert(
            {
                "key": key,
                "pilot_name": pilot or "Unknown Vessel",
                "ship_type": ship or "",
                "faction": faction,
                "legal_status": legal,
                "bounty": bounty,
                "source": "ShipTargetted",
            },
            now=ts,
        )

    def record_receive_text(self, raw_event: Dict[str, Any], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """
        Captures `From_Localised` / `From` from NPC channels as a confirmed nearby vessel.
        Deliberately ignores `Message_Localised` and `Message` so rote NPC lines are never read.
        """
        if not isinstance(raw_event, dict):
            return None
        sender = _pick_field(raw_event, "From_Localised", "From")
        channel = str(raw_event.get("Channel") or "").strip()
        if not sender or not self._is_npc_channel(channel, sender):
            return None

        ts = time.time() if now is None else float(now)
        return self._upsert(
            {
                "key": sender.lower(),
                "pilot_name": sender,
                "ship_type": "",
                "faction": "",
                "legal_status": "",
                "bounty": 0,
                "source": "ReceiveText",
            },
            now=ts,
        )

    def get_entries(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        self.prune(now=now)
        with self._lock:
            return [dict(e) for e in self._entries]

    def pick_vessel(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        self.prune(now=ts)
        with self._lock:
            if not self._entries:
                return None
            # Prefer vessels not recently spoken for, then most recently seen
            ordered = sorted(
                self._entries,
                key=lambda e: (float(e.get("last_spoken", 0.0)), -float(e.get("last_seen", 0.0))),
            )
            chosen = ordered[0]
            chosen["last_spoken"] = ts
            return dict(chosen)


class AmbientRadioEngine:
    """
    Background ambient radio chatter & Fleet/Squadron Carrier welcome engine
    strictly scoped to Elite Dangerous profiles.
    """

    def __init__(
        self,
        game_manager: Any,
        engine: Any = None,
        tts_manager: Optional[TTSManager] = None,
        llm_generator: Optional[Callable[[str, int], Optional[str]]] = None,
        tts_synthesizer: Optional[Callable[[str, str, str, str], Optional[bytes]]] = None,
        start_loop: bool = True,
    ):
        self.game_manager = game_manager
        self.engine = engine
        self.tts_manager = tts_manager or (getattr(engine, "tts_manager", None) if engine is not None else None) or TTSManager(engine=engine)
        self._llm_generator = llm_generator
        self._tts_synthesizer = tts_synthesizer

        self._lock = threading.RLock()
        self.traffic_buffer = LocalTrafficBuffer(ttl_seconds=480.0, max_entries=15)
        self._system_ctx: Dict[str, Dict[str, Any]] = {}
        self._next_timer_at: Dict[str, float] = {}
        self._last_carrier_welcome_ts: Dict[str, float] = {}
        self._last_carrier_speaker_id: Dict[str, str] = {}
        self._last_ambient_spoken_ts: float = 0.0
        self._carrier_welcome_cooldown_sec: float = 180.0
        self._running = True
        self._loop_thread: Optional[threading.Thread] = None

        if start_loop:
            self._loop_thread = threading.Thread(
                target=self._timer_loop,
                daemon=True,
                name="AmbientRadioLoop",
            )
            self._loop_thread.start()

    def stop(self) -> None:
        self._running = False
        t = self._loop_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _get_ctx(self, game_id: str) -> Dict[str, Any]:
        with self._lock:
            return self._system_ctx.setdefault(
                game_id,
                {
                    "star_system": "",
                    "allegiance": "",
                    "economy": "",
                    "security": "",
                    "station_name": "",
                    "station_type": "",
                    "market_id": None,
                    "docked": False,
                    "in_supercruise": False,
                    "at_station_instance": False,
                    "hull_health": None,
                    "cargo_count": None,
                    "last_carrier_visit_ts": {},
                },
            )

    def _roll_next_timer(self, game_id: str, frequency: str, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else float(now)
        bounds = FREQUENCY_INTERVALS_SEC.get(str(frequency or "off").strip().lower())
        with self._lock:
            if not bounds:
                self._next_timer_at.pop(game_id, None)
            else:
                self._next_timer_at[game_id] = ts + random.uniform(bounds[0], bounds[1])

    @staticmethod
    def _is_settlement_type(station_type: str, station_name: str = "") -> bool:
        st_type = str(station_type or "").strip().lower()
        if not st_type:
            return False
        return (
            "settlement" in st_type
            or st_type in ("onfootsettlement", "planetarysettlement", "crateroutpost")
        )

    @classmethod
    def format_speaker_label(cls, channel: str, sender: str, station_type: str = "") -> str:
        name = str(sender or "").strip() or "Radio"
        ch = str(channel or "").strip().lower()
        if ch == "fleet_carrier":
            return name if name.upper().startswith("FC - ") else f"FC - {name}"
        if ch == "squadron_carrier":
            return name if name.upper().startswith("SC - ") else f"SC - {name}"
        if ch == "settlement" or (ch == "station" and cls._is_settlement_type(station_type, name)):
            return name if name.lower().startswith("settlement - ") else f"Settlement - {name}"
        if ch == "station":
            return name if name.lower().startswith("station - ") else f"Station - {name}"
        return name

    @staticmethod
    def _is_settlement_or_station(station_type: str, station_name: str) -> bool:
        st_type = str(station_type or "").strip().lower()
        if st_type:
            return any(
                tok in st_type
                for tok in (
                    "coriolis", "orbis", "ocellus", "outpost", "asteroid", "megaship",
                    "settlement", "surface", "planetary", "crater", "bernal", "fleetcarrier", "station",
                )
            )
        return bool(str(station_name or "").strip())

    @staticmethod
    def match_owned_carrier(
        profile: Optional[Dict[str, Any]],
        station_name: str = "",
        market_id: Any = None,
        station_type: str = "",
    ) -> Optional[str]:
        """
        Matches a station arrival/docking event against the user's configured
        Fleet Carrier or Squadron Carrier identifier / MarketID.
        Returns `'fleet_carrier'`, `'squadron_carrier'`, or `None`.
        """
        if not isinstance(profile, dict):
            return None
        st_type = str(station_type or "").strip().lower()
        if st_type and "carrier" not in st_type and "fleetcarrier" not in st_type:
            return None

        st_name = str(station_name or "").strip().lower()

        for kind in ("fleet_carrier", "squadron_carrier"):
            cfg_mid = profile.get(f"{kind}_market_id")
            if market_id is not None and cfg_mid is not None and str(market_id) == str(cfg_mid):
                return kind

            ident = str(profile.get(f"{kind}_identifier") or "").strip().lower()
            if not ident or not st_name:
                continue
            # Match exact, substring, or callsign inside "Name (XXX-YYY)"
            if ident == st_name or st_name in ident or ident in st_name:
                return kind
            m_parens = re.findall(r"[A-Za-z0-9]{3}-[A-Za-z0-9]{3}", ident)
            if any(cs.lower() in st_name for cs in m_parens):
                return kind
        return None

    def _get_settings(self, game_id: str) -> Dict[str, Any]:
        if hasattr(self.game_manager, "get_ambient_radio_settings"):
            return self.game_manager.get_ambient_radio_settings(game_id)
        return {
            "frequency": "off",
            "station_enabled": True,
            "npc_enabled": True,
            "carrier_enabled": True,
            "bandpass_filter": True,
        }

    @staticmethod
    def _carrier_member_weight(member: Dict[str, Any], telemetry_ctx: Optional[Dict[str, Any]] = None) -> float:
        weight = 1.0
        if not isinstance(telemetry_ctx, dict):
            return weight
        role_blob = f"{member.get('position', '')} {member.get('name', '')} {member.get('misc', '')}".lower()
        hull = telemetry_ctx.get("hull_health")
        if hull is not None:
            try:
                hull_pct = float(hull) * 100.0 if float(hull) <= 1.0 else float(hull)
                if hull_pct < 90.0 and any(tok in role_blob for tok in ("engineer", "deck", "armory", "shipyard", "outfitting")):
                    weight *= 2.5
            except (TypeError, ValueError):
                pass
        cargo = telemetry_ctx.get("cargo_count")
        if cargo is not None:
            try:
                if int(cargo) > 0 and any(tok in role_blob for tok in ("commodit", "market", "quartermaster", "cargo")):
                    weight *= 2.0
            except (TypeError, ValueError):
                pass
        return weight

    def select_carrier_speaker(
        self,
        game_id: str,
        roster_kind: str,
        telemetry_ctx: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, str]:
        """
        Chooses a speaker from the configured Fleet/Squadron Carrier Roster using
        telemetry-aware weighted rotation, or falls back to random voice selection
        from the TTS pool when `random_voices` is True or the roster has no enabled members.
        """
        cfg = (
            self.game_manager.get_carrier_roster_config(game_id, roster_kind)
            if hasattr(self.game_manager, "get_carrier_roster_config")
            else {"enabled": False, "random_voices": True, "roster": []}
        )
        roster = [m for m in (cfg.get("roster") or []) if m.get("enabled", True)]
        random_voices = bool(cfg.get("random_voices", False))
        roster_enabled = bool(cfg.get("enabled", False))

        if roster_enabled and roster:
            last_key = f"{game_id}:{roster_kind}"
            with self._lock:
                prev_id = self._last_carrier_speaker_id.get(last_key, "")
            candidates = [m for m in roster if str(m.get("id") or "") != prev_id] if len(roster) > 1 else roster
            if not candidates:
                candidates = roster
            weights = [self._carrier_member_weight(m, telemetry_ctx) for m in candidates]
            member = random.choices(candidates, weights=weights, k=1)[0]
            with self._lock:
                self._last_carrier_speaker_id[last_key] = str(member.get("id") or "")

            voice = str(member.get("voice") or "").strip()
            accent = str(member.get("accent") or "default").strip() or "default"
            if random_voices and not voice:
                voice, accent = self.tts_manager.voice_selector.pick_random_voice()
            elif random_voices and random.random() < 0.35:
                voice, accent = self.tts_manager.voice_selector.pick_random_voice()
            return {
                "name": str(member.get("name") or "Flight Control"),
                "position": str(member.get("position") or "Carrier Crew"),
                "voice": voice or self.tts_manager.voice_selector.pick_random_voice()[0],
                "accent": accent,
                "voice_pace": str(member.get("voice_pace") or "natural"),
                "misc": str(member.get("misc") or ""),
            }

        # Fallback: Random Voices or empty/disabled roster
        v_name, v_acc = self.tts_manager.voice_selector.pick_random_voice()
        role_title = "Squadron Carrier Deck Control" if roster_kind == "squadron_carrier" else "Carrier Flight Control"
        return {
            "name": role_title,
            "position": "Deck Officer",
            "voice": v_name,
            "accent": v_acc,
            "voice_pace": "natural",
            "misc": "",
        }

    # --- Prompt Builders ---

    @staticmethod
    def synthesize_local_ship(system_ctx: Dict[str, Any]) -> Dict[str, Any]:
        economy = str(system_ctx.get("economy") or "").lower()
        security = str(system_ctx.get("security") or "").lower()
        allegiance = str(system_ctx.get("allegiance") or "Independent")

        if "extraction" in economy or "refinery" in economy:
            ships = [("Type-9 Heavy", "Mining Rig Hauler"), ("Asp Explorer", "Prospector"), ("Python", "Ore Hauler")]
        elif "high tech" in economy or "industrial" in economy:
            ships = [("Anaconda", "Corporate Courier"), ("Python", "Supply Runner"), ("Diamondback Explorer", "Surveyor")]
        elif "anarchy" in security or "low" in security:
            ships = [("Krait MkII", "Freebooter"), ("Cobra MkIII", "Smuggler"), ("Vulture", "Mercenary")]
        else:
            ships = [("Type-7 Transporter", "Freighter"), ("Viper MkIII", "System Security Patrol"), ("Dolphin", "Charter Craft")]

        ship_type, role = random.choice(ships)
        callsign = f"{random.choice(['ALP', 'VKT', 'KIL', 'NVX', 'SOL'])}-{random.randint(10, 99)}"
        return {
            "pilot_name": f"{role} {callsign}",
            "ship_type": ship_type,
            "faction": allegiance,
            "legal_status": "Wanted" if "anarchy" in security and random.random() < 0.35 else "Clean",
            "bounty": 0,
            "source": "synthesized",
        }

    @staticmethod
    def build_npc_chatter_prompt(vessel: Dict[str, Any], system_ctx: Dict[str, Any]) -> str:
        pilot = vessel.get("pilot_name") or "Unknown Pilot"
        ship = vessel.get("ship_type") or "vessel"
        faction = vessel.get("faction") or system_ctx.get("allegiance") or "Independent"
        legal = vessel.get("legal_status") or ""
        system_name = system_ctx.get("star_system") or "this system"
        economy = system_ctx.get("economy") or "mixed"
        security = system_ctx.get("security") or "medium"

        status_hint = f", legal={legal}" if legal else ""
        return (
            f"Write ONE realistic, original 1-2 sentence over-the-air ship-to-ship or traffic-control radio transmission "
            f"spoken by pilot '{pilot}' flying a {ship} ({faction}{status_hint}) in Elite Dangerous system {system_name} "
            f"(economy: {economy}, security: {security}). "
            f"Examples: traffic control check-in, mining rig status, security patrol sweep, or trader/pirate banter. "
            f"Do NOT quote canned Elite NPC lines. Output ONLY the spoken radio dialogue (no stage directions or quotes)."
        )

    @staticmethod
    def build_station_chatter_prompt(system_ctx: Dict[str, Any]) -> str:
        station = system_ctx.get("station_name") or "Local Port"
        st_type = system_ctx.get("station_type") or "Starport"
        allegiance = system_ctx.get("allegiance") or "Independent"
        system_name = system_ctx.get("star_system") or "local space"
        angle = random.choice([
            "docking bay clearance or approach vector callout",
            "landing pad maintenance or limpet refueling update",
            "cargo manifest or customs inspection check",
            "local security advisory or traffic departure notice",
        ])
        return (
            f"Write ONE crisp, immersive 1-2 sentence ambient station radio broadcast from {station} "
            f"({st_type}, {allegiance} allegiance in {system_name}) covering a {angle}. "
            f"Sound like authentic flight deck / ATC chatter. Output ONLY the spoken radio line."
        )

    @staticmethod
    def _pick_role_slice_topic(speaker_role: str) -> str:
        role = str(speaker_role or "").lower()
        if "engineer" in role or "tritium" in role:
            return random.choice([
                "drive diagnostics, tritium refinery pressure, or a minor maintenance crew working near the landing pad",
                "FSD spool checks, coolant valves, or warning the Commander to watch out for repair drones near the pad",
            ])
        if "nav" in role or "astrometric" in role:
            return random.choice([
                "navigational jump readiness, local traffic vectors, or welcoming the Commander back into the approach corridor",
                "plotting next expedition legs, star density, or recent hyperspace drift telemetry",
            ])
        if "bartender" in role or "lounge" in role:
            return random.choice([
                "bartender gossip from the concourse lounge and off-duty crew banter",
                "a tall tale from a visiting pilot at the bar or a fresh batch in the concourse",
            ])
        if "commodit" in role or "market" in role or "quartermaster" in role:
            return random.choice([
                "a visiting trader who overpaid at the carrier market or cargo bay inventory shifts",
                "shared supply stocks, tritium hauling rates, or market demand in nearby systems",
            ])
        if "shipyard" in role or "outfitting" in role:
            return random.choice([
                "hangar bay crane calibration, ship transfer arrivals, or fresh outfitting stock",
                "repair limpets patching a minor hull scuff on Pad 4 or tuning hardpoint mounts",
            ])
        if "vista" in role or "cartograph" in role or "science" in role:
            return random.choice([
                "a strange exobiology sample logged by a visitor or cartographic data verification",
                "surface scan anomalies nearby or fresh biological telemetry waiting for review",
            ])
        if "armory" in role or "redemption" in role or "security" in role:
            return random.choice([
                "bounty voucher tallies, deck security patrols, or rearm/restock munitions checks",
                "a rowdy visiting CMDR escorted off the concourse or turret readiness checks",
            ])
        return random.choice([
            "landing pad clearances, light-hearted deck crew banter on Pad 4, or flight-deck operations",
            "squadron check-ins, flight deck traffic, or carrier readiness updates",
        ])

    @staticmethod
    def build_carrier_storytelling_prompt(
        roster_kind: str,
        speaker: Dict[str, str],
        carrier_name: str,
        telemetry_ctx: Dict[str, Any],
        is_docked_chatter: bool = False,
    ) -> str:
        carrier_label = "Squadron Carrier" if roster_kind == "squadron_carrier" else "Fleet Carrier"
        speaker_name = speaker.get("name") or "Flight Control"
        speaker_role = speaker.get("position") or "Deck Crew"
        persona_note = f" Character notes: {speaker['misc']}." if speaker.get("misc") else ""

        detail_bits = []
        hull = telemetry_ctx.get("hull_health")
        if hull is not None:
            try:
                hull_pct = round(float(hull) * 100.0) if float(hull) <= 1.0 else round(float(hull))
                if hull_pct < 95:
                    detail_bits.append(f"Commander's ship hull is at {hull_pct}%")
            except (TypeError, ValueError):
                pass
        cargo = telemetry_ctx.get("cargo_count")
        if cargo is not None:
            try:
                if int(cargo) > 0:
                    detail_bits.append(f"Commander has {int(cargo)}t cargo onboard")
            except (TypeError, ValueError):
                pass
        away_sec = telemetry_ctx.get("time_away_sec")
        if away_sec and away_sec > 300:
            mins = max(1, int(away_sec // 60))
            detail_bits.append(f"Commander was away for ~{mins} minutes")

        telem_clause = f" Optional ship context: {'; '.join(detail_bits)}." if detail_bits else ""
        slice_topic = AmbientRadioEngine._pick_role_slice_topic(speaker_role)

        lead_action = (
            "Check in with the docked Commander over carrier comms in 2-3 natural spoken sentences"
            if is_docked_chatter
            else "Welcome the Commander home over ship comms in 2-3 natural spoken sentences"
        )
        return (
            f"You are {speaker_name} ({speaker_role}) aboard the Commander's own {carrier_label} '{carrier_name}'.{persona_note} "
            f"{lead_action}, inventing a light, varied slice-of-life carrier update fitting your role about {slice_topic}.{telem_clause} "
            f"Do NOT use canned boilerplate; sound warm and in-character. Output ONLY the spoken radio transmission."
        )

    # --- LLM + TTS Execution ---

    def _generate_radio_line(self, prompt: str, max_tokens: int = 85) -> Optional[str]:
        if callable(self._llm_generator):
            try:
                out = self._llm_generator(prompt, max_tokens)
                return str(out).strip() if out else None
            except Exception as e:
                logger.debug("[AMBIENT_RADIO] Custom llm_generator error: %s", e)
                return None

        cli = None
        if self.engine is not None:
            cli = getattr(self.engine, "client", None) or getattr(self.engine, "genai_client", None)
        if cli is None and self.game_manager is not None:
            cli = getattr(self.game_manager, "vision_client", None)
        if cli is None:
            return None

        model_name = "gemini-2.5-flash"
        try:
            if self.engine is not None and callable(getattr(self.engine, "config_getter", None)):
                cfg = self.engine.config_getter() or {}
                model_name = (cfg.get("api") or {}).get("fast_model") or model_name
        except Exception:
            pass

        try:
            from google.genai import types as genai_types
            from core.api_telemetry import api_feature_context

            cfg_kwargs: Dict[str, Any] = {
                "temperature": 0.85,
                "max_output_tokens": max_tokens,
            }
            if hasattr(genai_types, "ThinkingConfig"):
                try:
                    cfg_kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_budget=0)
                except Exception:
                    pass

            with api_feature_context("elite_ambient_radio", "radio_chatter"):
                resp = cli.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=genai_types.GenerateContentConfig(**cfg_kwargs),
                )
            text = (getattr(resp, "text", None) or "").strip()
            return text.strip("\"' \n") if text else None
        except Exception as e:
            logger.debug("[AMBIENT_RADIO] LLM generation error: %s", e)
            return None

    def _synthesize_pcm(self, text: str, voice_name: str, accent: str, pace: str = "natural") -> Optional[bytes]:
        if callable(self._tts_synthesizer):
            try:
                return self._tts_synthesizer(text, voice_name, accent, pace)
            except Exception as e:
                logger.debug("[AMBIENT_RADIO] Custom tts_synthesizer error: %s", e)
                return None

        eng = self.engine
        if eng is None or not hasattr(eng, "_synthesize_speech"):
            return None
        cli = getattr(eng, "client", None) or getattr(eng, "genai_client", None)
        if cli is None:
            return None

        import asyncio
        coro = eng._synthesize_speech(
            text=text,
            tts_engine="gemini_live",
            voice_name=voice_name,
            client=cli,
            voice_accent=accent,
            voice_pace=pace,
        )
        loop = getattr(eng, "_loop", None)
        try:
            if loop is not None and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                return fut.result(timeout=15.0)
            return asyncio.run(coro)
        except Exception as e:
            logger.debug("[AMBIENT_RADIO] TTS synthesis error: %s", e)
            return None

    def _speak_ambient(
        self,
        game_id: str,
        text: str,
        voice_name: str,
        accent: str,
        sender: str,
        channel: str,
        pace: str = "natural",
        speaker_label: str = "",
    ) -> bool:
        if not text:
            return False
        if self.tts_manager.is_higher_priority_active():
            return False
        settings = self._get_settings(game_id)
        bandpass = bool(settings.get("bandpass_filter", True))
        pcm = self._synthesize_pcm(text, voice_name, accent, pace)
        if not pcm:
            return False
        resolved_label = (speaker_label or self.format_speaker_label(channel, sender)).strip()

        def _emit_radio_chat_event() -> None:
            eng = self.engine
            if eng is not None and hasattr(eng, "notify"):
                eng.notify("chat_event", {
                    "type": "assistant",
                    "agent_name": resolved_label,
                    "speaker_name": resolved_label,
                    "speaker_label": resolved_label,
                    "channel": channel,
                    "ambient_radio": True,
                    "content": text,
                })

        return self.tts_manager.enqueue_ambient(
            pcm,
            apply_bandpass=bandpass,
            sender=sender,
            text=text,
            channel=channel,
            priority=PRIORITY_AMBIENT,
            on_play_start=_emit_radio_chat_event,
        )

    # --- Telemetry Ingestion & Carrier Recognition ---

    def handle_telemetry_event(
        self,
        game_id: str,
        event_type: str,
        raw_event: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]] = None,
        dispatch_async: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Processes Elite Dangerous journal/telemetry events to maintain the Local Traffic
        Buffer, system/station context, CarrierStats auto-learning, and owned carrier arrivals.
        """
        if not game_id or not isinstance(raw_event, dict):
            return None
        prof = self.game_manager.get_profile(game_id) if hasattr(self.game_manager, "get_profile") else None
        if not is_elite_dangerous_game(game_id, prof):
            return None

        ev_low = str(event_type or raw_event.get("event") or "").strip().lower()
        ctx = self._get_ctx(game_id)

        if isinstance(state_snapshot, dict):
            if state_snapshot.get("hull_health") is not None:
                ctx["hull_health"] = state_snapshot.get("hull_health")
            c_cnt = state_snapshot.get("cargo_count") if state_snapshot.get("cargo_count") is not None else state_snapshot.get("cargo_used")
            if c_cnt is not None:
                ctx["cargo_count"] = c_cnt

        if ev_low in ("shiptargeted", "shiptargetted", "target_scan"):
            entry = self.traffic_buffer.record_ship_targeted(raw_event)
            return {"action": "traffic_buffered", "entry": entry} if entry else None

        if ev_low == "receivetext":
            entry = self.traffic_buffer.record_receive_text(raw_event)
            return {"action": "traffic_buffered", "entry": entry} if entry else None

        if ev_low in ("location", "fsdjump", "carrierjump"):
            with self._lock:
                ctx["star_system"] = _pick_field(raw_event, "StarSystem") or ctx["star_system"]
                ctx["allegiance"] = _pick_field(raw_event, "SystemAllegiance") or ctx["allegiance"]
                ctx["economy"] = _pick_field(raw_event, "SystemEconomy_Localised", "SystemEconomy") or ctx["economy"]
                ctx["security"] = _pick_field(raw_event, "SystemSecurity_Localised", "SystemSecurity") or ctx["security"]
                if "Docked" in raw_event:
                    ctx["docked"] = bool(raw_event.get("Docked"))
                if ev_low == "fsdjump":
                    ctx["docked"] = False
                    ctx["in_supercruise"] = True
                    ctx["at_station_instance"] = False
                    ctx["station_name"] = ""
                    ctx["station_type"] = ""
                    ctx["market_id"] = None
                else:
                    st_name = _pick_field(raw_event, "StationName")
                    st_type = _pick_field(raw_event, "StationType")
                    if st_name:
                        ctx["station_name"] = st_name
                        ctx["station_type"] = st_type
                        ctx["market_id"] = raw_event.get("MarketID")
                        ctx["at_station_instance"] = True
                        ctx["in_supercruise"] = False
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "carrierstats":
            c_name = _pick_field(raw_event, "Name")
            c_callsign = _pick_field(raw_event, "Callsign")
            c_mid = raw_event.get("MarketID")
            learned = False
            if hasattr(self.game_manager, "auto_learn_fleet_carrier"):
                learned = self.game_manager.auto_learn_fleet_carrier(
                    game_id,
                    name=c_name,
                    callsign=c_callsign,
                    market_id=c_mid,
                )
            return {"action": "carrier_stats_learned", "learned": learned}

        if ev_low == "carrierlocation":
            c_mid = raw_event.get("CarrierID")
            ctype = str(raw_event.get("CarrierType") or "").strip().lower()
            learned = False
            if c_mid is not None and "squadron" not in ctype and hasattr(self.game_manager, "auto_learn_fleet_carrier"):
                learned = self.game_manager.auto_learn_fleet_carrier(game_id, market_id=c_mid)
            return {"action": "carrier_location_learned", "learned": learned}

        if ev_low == "supercruiseentry":
            with self._lock:
                ctx["docked"] = False
                ctx["in_supercruise"] = True
                ctx["at_station_instance"] = False
                ctx["station_name"] = ""
                ctx["station_type"] = ""
                ctx["market_id"] = None
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "undocked":
            with self._lock:
                ctx["docked"] = False
                ctx["in_supercruise"] = False
                ctx["at_station_instance"] = True
                st_name = _pick_field(raw_event, "StationName")
                if st_name:
                    last_map = ctx.setdefault("last_carrier_visit_ts", {})
                    last_map[st_name.lower()] = time.time()
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "approachsettlement":
            st_name = _pick_field(raw_event, "Name", "StationName")
            with self._lock:
                if st_name:
                    ctx["station_name"] = st_name
                ctx["station_type"] = "OnFootSettlement"
                if raw_event.get("MarketID") is not None:
                    ctx["market_id"] = raw_event.get("MarketID")
                ctx["at_station_instance"] = True
                ctx["in_supercruise"] = False
            return {"action": "context_updated", "event": ev_low}

        if ev_low in ("supercruiseexit", "dockinggranted", "docked"):
            st_name = _pick_field(raw_event, "StationName", "Body") or ctx.get("station_name", "")
            st_type = _pick_field(raw_event, "StationType", "BodyType") or ctx.get("station_type", "")
            mid = raw_event.get("MarketID") if raw_event.get("MarketID") is not None else ctx.get("market_id")
            with self._lock:
                ctx["in_supercruise"] = False
                if ev_low == "docked":
                    ctx["docked"] = True
                if st_name:
                    ctx["station_name"] = st_name
                if st_type:
                    ctx["station_type"] = st_type
                if mid is not None:
                    ctx["market_id"] = mid
                ctx["at_station_instance"] = self._is_settlement_or_station(st_type, st_name)

            carrier_kind = self.match_owned_carrier(prof, st_name, mid, st_type)
            if carrier_kind:
                settings = self._get_settings(game_id)
                if settings.get("carrier_enabled", True):
                    return self.trigger_carrier_welcome(
                        game_id=game_id,
                        roster_kind=carrier_kind,
                        carrier_name=st_name or prof.get(f"{carrier_kind}_identifier") or "Carrier",
                        dispatch_async=dispatch_async,
                    )
            return {"action": "context_updated", "event": ev_low}

        return None

    def trigger_carrier_welcome(
        self,
        game_id: str,
        roster_kind: str,
        carrier_name: str,
        dispatch_async: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Triggers dynamic AI-generated welcome storytelling for the user's owned
        Fleet Carrier or Squadron Carrier (respecting per-carrier cooldown).
        """
        now = time.time()
        cd_key = f"{game_id}:{roster_kind}:{carrier_name.lower()}"
        with self._lock:
            last_ts = self._last_carrier_welcome_ts.get(cd_key, 0.0)
            if (now - last_ts) < self._carrier_welcome_cooldown_sec:
                return None
            self._last_carrier_welcome_ts[cd_key] = now

            ctx = self._get_ctx(game_id)
            visit_map = ctx.setdefault("last_carrier_visit_ts", {})
            prev_visit = visit_map.get(carrier_name.lower())
            time_away_sec = (now - prev_visit) if prev_visit else None
            visit_map[carrier_name.lower()] = now
            telemetry_ctx = {
                "hull_health": ctx.get("hull_health"),
                "cargo_count": ctx.get("cargo_count"),
                "time_away_sec": time_away_sec,
            }

        speaker = self.select_carrier_speaker(game_id, roster_kind, telemetry_ctx=telemetry_ctx)
        speaker_label = self.format_speaker_label(roster_kind, speaker["name"])
        prompt = self.build_carrier_storytelling_prompt(roster_kind, speaker, carrier_name, telemetry_ctx)

        def _deliver() -> Dict[str, Any]:
            line = self._generate_radio_line(prompt, max_tokens=110)
            if not line:
                return {"action": "carrier_welcome_skipped", "reason": "no_line"}
            spoken = self._speak_ambient(
                game_id=game_id,
                text=line,
                voice_name=speaker["voice"],
                accent=speaker["accent"],
                sender=speaker["name"],
                channel=roster_kind,
                pace=speaker.get("voice_pace", "natural"),
                speaker_label=speaker_label,
            )
            return {
                "action": "carrier_welcome",
                "roster_kind": roster_kind,
                "carrier_name": carrier_name,
                "speaker": speaker,
                "speaker_label": speaker_label,
                "prompt": prompt,
                "line": line,
                "queued": spoken,
            }

        if dispatch_async:
            threading.Thread(target=_deliver, daemon=True, name="CarrierWelcomeWorker").start()
            return {
                "action": "carrier_welcome_scheduled",
                "roster_kind": roster_kind,
                "speaker": speaker,
                "speaker_label": speaker_label,
                "prompt": prompt,
            }
        return _deliver()

    def trigger_ambient_tick(self, game_id: str, dispatch_async: bool = False) -> Optional[Dict[str, Any]]:
        """
        Executes one ambient radio chatter turn for `game_id` based on current flight
        phase (Station/Settlement vs. Nearby NPC Traffic).
        """
        settings = self._get_settings(game_id)
        if settings.get("frequency", "off") == "off":
            return None
        if self.tts_manager.is_higher_priority_active() or self.tts_manager.is_ambient_playing():
            return None

        ctx = dict(self._get_ctx(game_id))
        docked_or_station = bool(ctx.get("docked") or ctx.get("at_station_instance"))
        allegiance = ctx.get("allegiance") or ""

        mode = None
        if docked_or_station and settings.get("station_enabled", True):
            mode = "station"
        elif not ctx.get("docked") and settings.get("npc_enabled", True):
            mode = "npc"
        else:
            return None

        if mode == "station":
            prof = self.game_manager.get_profile(game_id) if hasattr(self.game_manager, "get_profile") else None
            carrier_kind = self.match_owned_carrier(
                prof,
                station_name=ctx.get("station_name") or "",
                market_id=ctx.get("market_id"),
                station_type=ctx.get("station_type") or "",
            )
            if carrier_kind and settings.get("carrier_enabled", True):
                telem_ctx = {
                    "hull_health": ctx.get("hull_health"),
                    "cargo_count": ctx.get("cargo_count"),
                }
                speaker = self.select_carrier_speaker(game_id, carrier_kind, telemetry_ctx=telem_ctx)
                carrier_name = ctx.get("station_name") or (prof or {}).get(f"{carrier_kind}_identifier") or "Carrier"
                prompt = self.build_carrier_storytelling_prompt(
                    carrier_kind,
                    speaker,
                    carrier_name,
                    telem_ctx,
                    is_docked_chatter=True,
                )
                sender = speaker["name"]
                voice_name = speaker["voice"]
                accent = speaker["accent"]
                pace = speaker.get("voice_pace", "natural")
                emit_channel = carrier_kind
                station_type_hint = ""
            else:
                sender = ctx.get("station_name") or "Station Flight Control"
                prompt = self.build_station_chatter_prompt(ctx)
                voice_name, accent = self.tts_manager.voice_selector.select_voice(sender, allegiance=allegiance)
                pace = "natural"
                station_type_hint = ctx.get("station_type") or ""
                emit_channel = "settlement" if self._is_settlement_type(station_type_hint, sender) else "station"
        else:
            vessel = self.traffic_buffer.pick_vessel() or self.synthesize_local_ship(ctx)
            sender = vessel.get("pilot_name") or "Nearby Traffic"
            prompt = self.build_npc_chatter_prompt(vessel, ctx)
            voice_name, accent = self.tts_manager.voice_selector.select_voice(
                sender,
                allegiance=vessel.get("faction") or allegiance,
            )
            pace = "natural"
            emit_channel = "npc"
            station_type_hint = ""

        speaker_label = self.format_speaker_label(emit_channel, sender, station_type=station_type_hint)

        def _deliver() -> Dict[str, Any]:
            line = self._generate_radio_line(prompt, max_tokens=75)
            if not line:
                return {"action": f"{mode}_skipped", "reason": "no_line"}
            queued = self._speak_ambient(
                game_id=game_id,
                text=line,
                voice_name=voice_name,
                accent=accent,
                sender=sender,
                channel=emit_channel,
                pace=pace,
                speaker_label=speaker_label,
            )
            return {
                "action": f"{mode}_chatter",
                "sender": sender,
                "speaker_label": speaker_label,
                "channel": emit_channel,
                "voice": voice_name,
                "accent": accent,
                "prompt": prompt,
                "line": line,
                "queued": queued,
            }

        if dispatch_async:
            threading.Thread(target=_deliver, daemon=True, name="AmbientRadioTickWorker").start()
            return {
                "action": f"{mode}_scheduled",
                "sender": sender,
                "speaker_label": speaker_label,
                "channel": emit_channel,
                "voice": voice_name,
                "accent": accent,
            }
        return _deliver()

    def _timer_loop(self) -> None:
        while self._running:
            time.sleep(5.0)
            if not self._running or not self.game_manager:
                continue
            try:
                if not getattr(self.game_manager, "game_mode_enabled", False):
                    continue
                active_id = (self.game_manager.data or {}).get("active_profile", "")
                if not active_id:
                    continue
                prof = self.game_manager.get_profile(active_id)
                if not is_elite_dangerous_game(active_id, prof):
                    continue
                if hasattr(self.game_manager, "is_game_running") and not self.game_manager.is_game_running(active_id):
                    continue

                settings = self._get_settings(active_id)
                freq = str(settings.get("frequency") or "off").strip().lower()
                if freq == "off" or freq not in FREQUENCY_INTERVALS_SEC:
                    continue

                now = time.time()
                with self._lock:
                    target_ts = self._next_timer_at.get(active_id)
                if target_ts is None:
                    self._roll_next_timer(active_id, freq, now=now)
                    continue

                if now >= target_ts:
                    self._roll_next_timer(active_id, freq, now=now)
                    self.trigger_ambient_tick(active_id, dispatch_async=True)
            except Exception as e:
                logger.debug("[AMBIENT_RADIO] Timer loop error: %s", e)
