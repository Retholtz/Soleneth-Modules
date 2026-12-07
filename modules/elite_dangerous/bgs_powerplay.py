"""
Elite Dangerous BGS & Powerplay 2.0 State Engine.

Tracks:
- Commander Powerplay 2.0 pledge (`Powerplay`, `PowerplayJoin`, `PowerplayLeave`, `PowerplayDefect`, `PowerplayMerits`)
- System Powerplay 2.0 control (`ControllingPower`, `Powers`, `PowerplayState`, `PowerplayStateControlProgress`,
  `PowerplayStateReinforcement`, `PowerplayStateUndermining`, Friendly/Neutral/Hostile stance)
- BGS Minor Factions (`Factions`: Influence %, Allegiance, Government, FactionState, Active/Pending/Recovering states,
  Happiness, MyReputation) sorted descending by Influence %
- System Conflicts (`Conflicts`: WarType, Status, Faction1 vs Faction2 stakes and won days)
- Daily BGS Tick UTC countdown (14:00 UTC)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import glob
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional

POWER_ALLEGIANCE_MAP: Dict[str, str] = {
    "aisling duval": "Empire",
    "arissa lavigny-duval": "Empire",
    "denton patreus": "Empire",
    "zemina torval": "Empire",
    "felicia winters": "Federation",
    "jerome archer": "Federation",
    "zachary hudson": "Federation",
    "edmund mahon": "Alliance",
    "nakato kaine": "Alliance",
    "archon delaine": "Independent",
    "li yong-rui": "Independent",
    "pranav antal": "Independent",
    "yuri grom": "Independent",
}

BGS_DAILY_TICK_HOUR_UTC = 14
BGS_DAILY_TICK_MINUTE_UTC = 0


def _clean_state_token(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.startswith("$") and ";" in s:
        s = s.split(";", 1)[-1].strip()
    return s


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _extract_state_list(raw_states: Any) -> List[str]:
    out: List[str] = []
    if not isinstance(raw_states, list):
        return out
    for item in raw_states:
        if isinstance(item, dict):
            val = _clean_state_token(item.get("State_Localised") or item.get("State"))
        else:
            val = _clean_state_token(item)
        if val and val.lower() != "none" and val not in out:
            out.append(val)
    return out


def compute_bgs_tick_countdown(now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Computes UTC timestamp and remaining time until the next daily BGS tick (14:00 UTC)."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    target = now.replace(
        hour=BGS_DAILY_TICK_HOUR_UTC,
        minute=BGS_DAILY_TICK_MINUTE_UTC,
        second=0,
        microsecond=0,
    )
    if now >= target:
        target = target + timedelta(days=1)

    rem_sec = max(0, int((target - now).total_seconds()))
    hrs = rem_sec // 3600
    mins = (rem_sec % 3600) // 60
    return {
        "next_tick_utc": target.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tick_countdown_sec": rem_sec,
        "tick_countdown_label": f"{hrs:02d}h {mins:02d}m",
    }


def compute_powerplay_stance(
    pledged_power: str,
    controlling_power: str,
    powers: Optional[List[str]] = None,
) -> str:
    """
    Returns 'Friendly', 'Hostile', or 'Neutral' for the current system relative
    to the Commander's pledged Power.
    """
    pledged = str(pledged_power or "").strip().lower()
    ctrl = str(controlling_power or "").strip().lower()
    if not pledged:
        return "Neutral"
    if ctrl:
        if ctrl == pledged:
            return "Friendly"
        return "Hostile"
    # Contested / multi-power system with no single controller
    low_powers = [str(p or "").strip().lower() for p in (powers or []) if str(p or "").strip()]
    if low_powers:
        if pledged in low_powers:
            return "Friendly" if len(low_powers) == 1 else "Contested"
        return "Hostile"
    return "Neutral"


class BgsPowerplayTracker:
    """Thread-safe tracker for Elite Dangerous BGS and Powerplay 2.0 telemetry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pledge: Dict[str, Any] = {
            "power": "",
            "allegiance": "",
            "rank": 0,
            "total_merits": 0,
            "session_merits": 0,
            "time_pledged_sec": 0,
            "last_gain_ts": "",
            "last_gain_amount": 0,
        }
        self._system_pp: Dict[str, Any] = {
            "star_system": "",
            "controlling_power": "",
            "powers": [],
            "powerplay_state": "",
            "control_progress": None,
            "reinforcement": None,
            "undermining": None,
            "stance": "Neutral",
        }
        self._bgs: Dict[str, Any] = {
            "star_system": "",
            "controlling_faction": "",
            "factions": [],
            "conflicts": [],
            "updated_at": "",
        }

    def get_pledged_power(self) -> str:
        with self._lock:
            return str(self._pledge.get("power") or "")

    def seed_from_journal_dir(self, journal_dir: Optional[str], tail_lines: int = 400) -> None:
        """Seeds initial Powerplay/BGS state from the trailing lines of the newest Journal.*.log."""
        if not journal_dir or not os.path.isdir(journal_dir):
            return
        files = sorted(glob.glob(os.path.join(journal_dir, "Journal.*.log")), key=lambda p: os.path.basename(p))
        if not files:
            return
        latest = files[-1]
        try:
            with open(latest, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-max(50, int(tail_lines)):]
            for ln in lines:
                s = ln.strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    continue
                if isinstance(ev, dict):
                    ev_name = str(ev.get("event") or "").strip()
                    if ev_name in ("Powerplay", "PowerplayJoin", "PowerplayLeave", "PowerplayDefect", "Location", "FSDJump", "CarrierJump"):
                        self.handle_journal_event(ev_name, ev, track_session_merits=False)
        except Exception:
            pass

    def handle_journal_event(
        self,
        event_type: str,
        raw_event: Optional[Dict[str, Any]],
        track_session_merits: bool = True,
    ) -> Dict[str, Any]:
        if not isinstance(raw_event, dict):
            return {}
        ev_name = str(event_type or raw_event.get("event") or "").strip()
        ev_low = ev_name.lower()

        with self._lock:
            if ev_low == "powerplay":
                power = str(raw_event.get("Power") or "").strip()
                self._pledge["power"] = power
                self._pledge["allegiance"] = POWER_ALLEGIANCE_MAP.get(power.lower(), "")
                self._pledge["rank"] = _safe_int(raw_event.get("Rank"), 0)
                self._pledge["total_merits"] = _safe_int(raw_event.get("Merits"), 0)
                self._pledge["time_pledged_sec"] = _safe_int(raw_event.get("TimePledged"), 0)
                self._recompute_stance()
                return {"updated": "powerplay"}

            if ev_low in ("powerplayjoin", "powerplaydefect"):
                power = str(raw_event.get("Power") or raw_event.get("ToPower") or "").strip()
                self._pledge["power"] = power
                self._pledge["allegiance"] = POWER_ALLEGIANCE_MAP.get(power.lower(), "")
                self._pledge["rank"] = 1
                self._pledge["total_merits"] = 0
                self._pledge["session_merits"] = 0
                self._recompute_stance()
                return {"updated": "powerplay_join"}

            if ev_low == "powerplayleave":
                self._pledge["power"] = ""
                self._pledge["allegiance"] = ""
                self._pledge["rank"] = 0
                self._pledge["total_merits"] = 0
                self._pledge["session_merits"] = 0
                self._recompute_stance()
                return {"updated": "powerplay_leave"}

            if ev_low == "powerplaymerits":
                power = str(raw_event.get("Power") or "").strip()
                if power and not self._pledge.get("power"):
                    self._pledge["power"] = power
                    self._pledge["allegiance"] = POWER_ALLEGIANCE_MAP.get(power.lower(), "")
                gained = max(0, _safe_int(raw_event.get("MeritsGained"), 0))
                if raw_event.get("TotalMerits") is not None:
                    self._pledge["total_merits"] = max(0, _safe_int(raw_event.get("TotalMerits"), 0))
                else:
                    self._pledge["total_merits"] = int(self._pledge.get("total_merits") or 0) + gained
                if track_session_merits and gained > 0:
                    self._pledge["session_merits"] = int(self._pledge.get("session_merits") or 0) + gained
                if gained > 0:
                    self._pledge["last_gain_amount"] = gained
                    self._pledge["last_gain_ts"] = str(raw_event.get("timestamp") or "")
                return {"updated": "powerplay_merits", "gained": gained}

            if ev_low in ("fsdjump", "location", "carrierjump"):
                sys_name = str(raw_event.get("StarSystem") or "").strip()
                if not sys_name:
                    return {}

                # Powerplay 2.0 system attributes
                ctrl_power = str(raw_event.get("ControllingPower") or "").strip()
                powers = [str(p).strip() for p in (raw_event.get("Powers") or []) if str(p or "").strip()]
                pp_state = _clean_state_token(raw_event.get("PowerplayState"))

                ctrl_prog = raw_event.get("PowerplayStateControlProgress")
                reinforce = raw_event.get("PowerplayStateReinforcement")
                undermine = raw_event.get("PowerplayStateUndermining")

                self._system_pp = {
                    "star_system": sys_name,
                    "controlling_power": ctrl_power,
                    "powers": powers,
                    "powerplay_state": pp_state,
                    "control_progress": round(float(ctrl_prog), 4) if ctrl_prog is not None else None,
                    "reinforcement": _safe_int(reinforce, 0) if reinforce is not None else None,
                    "undermining": _safe_int(undermine, 0) if undermine is not None else None,
                    "stance": compute_powerplay_stance(self._pledge.get("power", ""), ctrl_power, powers),
                }

                # BGS Minor Factions & Conflicts
                ctrl_faction_raw = raw_event.get("SystemFaction")
                if isinstance(ctrl_faction_raw, dict):
                    ctrl_faction = str(ctrl_faction_raw.get("Name") or "").strip()
                else:
                    ctrl_faction = str(ctrl_faction_raw or "").strip()

                factions_out: List[Dict[str, Any]] = []
                for fac in (raw_event.get("Factions") or []):
                    if not isinstance(fac, dict):
                        continue
                    fname = str(fac.get("Name") or "").strip()
                    if not fname:
                        continue
                    inf_raw = _safe_float(fac.get("Influence"), 0.0)
                    inf_pct = round(inf_raw * 100.0 if inf_raw <= 1.0 else inf_raw, 1)
                    f_state = _clean_state_token(fac.get("FactionState"))
                    active_st = _extract_state_list(fac.get("ActiveStates"))
                    pending_st = _extract_state_list(fac.get("PendingStates"))
                    recov_st = _extract_state_list(fac.get("RecoveringStates"))
                    if f_state and f_state.lower() != "none" and f_state not in active_st:
                        active_st.insert(0, f_state)

                    factions_out.append({
                        "name": fname,
                        "influence_pct": inf_pct,
                        "allegiance": str(fac.get("Allegiance") or "Independent").strip(),
                        "government": _clean_state_token(fac.get("Government_Localised") or fac.get("Government")),
                        "faction_state": f_state or "None",
                        "active_states": active_st,
                        "pending_states": pending_st,
                        "recovering_states": recov_st,
                        "happiness": _clean_state_token(fac.get("Happiness_Localised") or fac.get("Happiness")),
                        "my_reputation": round(_safe_float(fac.get("MyReputation"), 0.0), 1),
                        "is_controlling": bool(ctrl_faction and fname.lower() == ctrl_faction.lower()),
                    })

                factions_out.sort(key=lambda f: f["influence_pct"], reverse=True)

                conflicts_out: List[Dict[str, Any]] = []
                for conf in (raw_event.get("Conflicts") or []):
                    if not isinstance(conf, dict):
                        continue
                    f1 = conf.get("Faction1") if isinstance(conf.get("Faction1"), dict) else {}
                    f2 = conf.get("Faction2") if isinstance(conf.get("Faction2"), dict) else {}
                    conflicts_out.append({
                        "war_type": str(conf.get("WarType") or "war").strip(),
                        "status": str(conf.get("Status") or "").strip(),
                        "faction1": {
                            "name": str(f1.get("Name") or "").strip(),
                            "stake": str(f1.get("Stake") or "").strip(),
                            "won_days": _safe_int(f1.get("WonDays"), 0),
                        },
                        "faction2": {
                            "name": str(f2.get("Name") or "").strip(),
                            "stake": str(f2.get("Stake") or "").strip(),
                            "won_days": _safe_int(f2.get("WonDays"), 0),
                        },
                    })

                self._bgs = {
                    "star_system": sys_name,
                    "controlling_faction": ctrl_faction,
                    "factions": factions_out,
                    "conflicts": conflicts_out,
                    "updated_at": str(raw_event.get("timestamp") or ""),
                }
                return {"updated": "system_bgs_pp", "star_system": sys_name}

        return {}

    def _recompute_stance(self) -> None:
        self._system_pp["stance"] = compute_powerplay_stance(
            self._pledge.get("power", ""),
            self._system_pp.get("controlling_power", ""),
            self._system_pp.get("powers") or [],
        )

    def get_state_snapshot(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        with self._lock:
            tick = compute_bgs_tick_countdown(now_utc=now_utc)
            return {
                "pledge": dict(self._pledge),
                "system_powerplay": {
                    **self._system_pp,
                    "powers": list(self._system_pp.get("powers") or []),
                },
                "bgs": {
                    "star_system": self._bgs.get("star_system", ""),
                    "controlling_faction": self._bgs.get("controlling_faction", ""),
                    "factions": [dict(f) for f in (self._bgs.get("factions") or [])],
                    "conflicts": [dict(c) for c in (self._bgs.get("conflicts") or [])],
                    "updated_at": self._bgs.get("updated_at", ""),
                },
                "tick": tick,
            }
