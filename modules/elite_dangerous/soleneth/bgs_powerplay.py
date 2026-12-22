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
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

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
FRONTIER_CG_API_URL = "https://api.orerve.net/2.0/website/initiatives/list?lang=en"
CG_REFRESH_TTL_SEC = 600.0


def _strip_html_text(raw: Any) -> str:
    txt = re.sub(r"<[^>]+>", " ", str(raw or ""))
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _parse_iso_utc(raw_ts: Any) -> Optional[datetime]:
    s = str(raw_ts or "").strip()
    if not s:
        return None
    norm = s.replace("Z", "+00:00").replace(" ", "T")
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except ValueError:
        return None


def compute_cg_time_remaining(
    expiry_iso: str,
    now_utc: Optional[datetime] = None,
) -> Tuple[Optional[int], str]:
    """Parses a CG expiry ISO timestamp and returns `(remaining_sec, human_label)`."""
    exp_dt = _parse_iso_utc(expiry_iso)
    if exp_dt is None:
        return None, ""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    rem_sec = int((exp_dt - now).total_seconds())
    if rem_sec <= 0:
        return 0, "Ended"
    days = rem_sec // 86400
    hrs = (rem_sec % 86400) // 3600
    mins = (rem_sec % 3600) // 60
    if days > 0:
        return rem_sec, f"{days}d {hrs}h"
    if hrs > 0:
        return rem_sec, f"{hrs}h {mins}m"
    return rem_sec, "<1m" if mins == 0 else f"{mins}m"


def _normalize_cg_lookup_key(title: Any, system: Any) -> str:
    t = re.sub(r"\s+", " ", str(title or "").strip().lower())
    s = re.sub(r"\s+", " ", str(system or "").strip().lower())
    return f"{t}||{s}" if (t or s) else ""


def fetch_frontier_community_goals(timeout_sec: float = 8.0) -> List[Dict[str, Any]]:
    """
    Fetches active galaxy-wide Community Goals from Frontier's public initiatives endpoint.
    Returns normalized dicts; returns [] on any network/parse failure.
    """
    try:
        req = urllib.request.Request(
            FRONTIER_CG_API_URL,
            headers={
                "User-Agent": "Soleneth-EliteCompanion/1.0",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=float(timeout_sec)) as resp:
            raw_bytes = resp.read()
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return []

    if isinstance(payload, dict):
        items = payload.get("activeInitiatives")
        if not isinstance(items, list):
            items = payload.get("initiatives") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    out: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") if item.get("id") is not None else item.get("CGID")
        cgid = str(raw_id or "").strip()
        title = str(item.get("title") or item.get("Title") or "").strip()
        system = str(
            item.get("starsystem_name")
            or item.get("SystemName")
            or item.get("system")
            or ""
        ).strip()
        station = str(
            item.get("market_name")
            or item.get("MarketName")
            or item.get("station")
            or ""
        ).strip()
        if not title and not system:
            continue
        activity_type = str(item.get("activityType") or item.get("activity_type") or "").strip()
        objective = _strip_html_text(
            item.get("objective") or item.get("bulletin") or item.get("news") or ""
        )
        expiry = str(item.get("expiry") or item.get("Expiry") or "").strip()
        cur_total = item.get("qty") if item.get("qty") is not None else item.get("current_total")
        target_qty = item.get("target_qty") if item.get("target_qty") is not None else item.get("targetQty")
        contributors = item.get("contributors") if item.get("contributors") is not None else item.get("NumContributors")
        cur_tier = item.get("tier") if item.get("tier") is not None else item.get("current_tier")
        max_tier = item.get("max_tier") if item.get("max_tier") is not None else item.get("maxTier")

        out.append({
            "cgid": cgid,
            "title": title,
            "system": system,
            "station": station,
            "activity_type": activity_type,
            "objective": objective,
            "expiry": expiry,
            "current_total": _safe_int(cur_total, 0) if cur_total is not None else None,
            "target_qty": _safe_int(target_qty, 0) if target_qty is not None else None,
            "contributors": _safe_int(contributors, 0) if contributors is not None else None,
            "current_tier": str(cur_tier).strip() if cur_tier is not None else "",
            "max_tier": str(max_tier).strip() if max_tier is not None else "",
            "source": "frontier",
        })
    return out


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
        self._journal_cgs: Dict[str, Dict[str, Any]] = {}
        self._joined_cg_titles: Dict[str, Dict[str, Any]] = {}
        self._frontier_cgs: List[Dict[str, Any]] = []
        self._frontier_last_fetch_ts: float = 0.0
        self._frontier_fetching: bool = False
        self._frontier_fetch_error: str = ""

    def get_pledged_power(self) -> str:
        with self._lock:
            return str(self._pledge.get("power") or "")

    def seed_from_journal_dir(self, journal_dir: Optional[str], tail_lines: int = 400) -> None:
        """Seeds initial Powerplay/BGS and Community Goal state from recent Journal.*.log files."""
        if not journal_dir or not os.path.isdir(journal_dir):
            return
        files = sorted(glob.glob(os.path.join(journal_dir, "Journal.*.log")), key=lambda p: os.path.basename(p))
        if not files:
            return
        cg_events = ("CommunityGoal", "CommunityGoalJoin", "CommunityGoalDiscard", "CommunityGoalReward")
        # Scan up to the 3 newest journals chronologically for CG enrollment/contribution state
        for jf in files[-3:]:
            try:
                with open(jf, "r", encoding="utf-8", errors="replace") as fh:
                    for ln in fh:
                        s = ln.strip()
                        if not s or "CommunityGoal" not in s:
                            continue
                        try:
                            ev = json.loads(s)
                        except Exception:
                            continue
                        if isinstance(ev, dict):
                            ev_name = str(ev.get("event") or "").strip()
                            if ev_name in cg_events:
                                self.handle_journal_event(ev_name, ev, track_session_merits=False)
            except Exception:
                pass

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

            if ev_low == "communitygoal":
                ev_ts = str(raw_event.get("timestamp") or "").strip()
                updated_cgids: List[str] = []
                for cg in (raw_event.get("CurrentGoals") or []):
                    if not isinstance(cg, dict) or cg.get("CGID") is None:
                        continue
                    cgid = str(cg["CGID"]).strip()
                    title = str(cg.get("Title") or "").strip()
                    system = str(cg.get("SystemName") or "").strip()
                    top_tier = cg.get("TopTier") if isinstance(cg.get("TopTier"), dict) else {}
                    self._journal_cgs[cgid] = {
                        "cgid": cgid,
                        "title": title,
                        "system": system,
                        "station": str(cg.get("MarketName") or "").strip(),
                        "expiry": str(cg.get("Expiry") or "").strip(),
                        "is_complete": bool(cg.get("IsComplete")),
                        "current_total": _safe_int(cg.get("CurrentTotal"), 0) if cg.get("CurrentTotal") is not None else None,
                        "contributors": _safe_int(cg.get("NumContributors"), 0) if cg.get("NumContributors") is not None else None,
                        "player_contribution": _safe_int(cg.get("PlayerContribution"), 0) if cg.get("PlayerContribution") is not None else None,
                        "player_percentile_band": _safe_int(cg.get("PlayerPercentileBand"), 0) if cg.get("PlayerPercentileBand") is not None else None,
                        "tier_reached": str(cg.get("TierReached") or "").strip(),
                        "top_tier": str(top_tier.get("Name") or "").strip(),
                        "top_tier_bonus": str(top_tier.get("Bonus") or "").strip(),
                        "bonus": _safe_int(cg.get("Bonus"), 0) if cg.get("Bonus") is not None else None,
                        "enrolled": True,
                        "journal_updated_at": ev_ts,
                    }
                    updated_cgids.append(cgid)
                return {"updated": "community_goals", "cgids": updated_cgids}

            if ev_low == "communitygoaljoin":
                name = str(raw_event.get("Name") or "").strip()
                system = str(raw_event.get("System") or "").strip()
                lkey = _normalize_cg_lookup_key(name, system)
                if lkey:
                    self._joined_cg_titles[lkey] = {
                        "title": name,
                        "system": system,
                        "joined_at": str(raw_event.get("timestamp") or "").strip(),
                    }
                return {"updated": "community_goal_join", "title": name, "system": system}

            if ev_low in ("communitygoaldiscard", "communitygoalreward"):
                cgid = str(raw_event.get("CGID") or "").strip()
                if cgid:
                    self._journal_cgs.pop(cgid, None)
                name = str(raw_event.get("Name") or "").strip()
                system = str(raw_event.get("System") or "").strip()
                lkey = _normalize_cg_lookup_key(name, system)
                if lkey:
                    self._joined_cg_titles.pop(lkey, None)
                return {"updated": "community_goal_removed", "cgid": cgid}

        return {}

    def _recompute_stance(self) -> None:
        self._system_pp["stance"] = compute_powerplay_stance(
            self._pledge.get("power", ""),
            self._system_pp.get("controlling_power", ""),
            self._system_pp.get("powers") or [],
        )

    def refresh_community_goals(self, force: bool = False, async_fetch: bool = True) -> Dict[str, Any]:
        """Refreshes active galaxy-wide Community Goals from Frontier's public initiatives feed (TTL 10m)."""
        now_mono = time.monotonic()
        with self._lock:
            if not force and self._frontier_last_fetch_ts > 0 and (now_mono - self._frontier_last_fetch_ts) < CG_REFRESH_TTL_SEC:
                return {"refreshed": False, "cached": True, "count": len(self._frontier_cgs)}
            if async_fetch and self._frontier_fetching:
                return {"refreshed": False, "fetching": True, "count": len(self._frontier_cgs)}
            if async_fetch:
                self._frontier_fetching = True

        def _do_fetch() -> List[Dict[str, Any]]:
            try:
                rows = fetch_frontier_community_goals()
                with self._lock:
                    if rows or not self._frontier_cgs:
                        self._frontier_cgs = rows
                    self._frontier_last_fetch_ts = time.monotonic()
                    self._frontier_fetch_error = ""
                return rows
            except Exception as exc:
                with self._lock:
                    self._frontier_last_fetch_ts = time.monotonic()
                    self._frontier_fetch_error = str(exc)
                return []
            finally:
                with self._lock:
                    self._frontier_fetching = False

        if async_fetch:
            threading.Thread(target=_do_fetch, daemon=True, name="EDCommunityGoalsRefresh").start()
            return {"refreshed": False, "fetching": True, "count": len(self._frontier_cgs)}

        rows = _do_fetch()
        return {"refreshed": True, "count": len(rows)}

    def get_community_goals_snapshot(self, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """
        Merges Frontier's public active CG list with local Journal enrollment & contribution data.
        Enrolled CGs are sorted first, followed by soonest expiry.
        """
        with self._lock:
            frontier_list = [dict(c) for c in self._frontier_cgs]
            journal_by_id = {str(k): dict(v) for k, v in self._journal_cgs.items()}
            joined_by_key = {str(k): dict(v) for k, v in self._joined_cg_titles.items()}
            last_fetch_ts = self._frontier_last_fetch_ts

        journal_by_lookup: Dict[str, Dict[str, Any]] = {}
        for jcg in journal_by_id.values():
            lk = _normalize_cg_lookup_key(jcg.get("title"), jcg.get("system"))
            if lk:
                journal_by_lookup[lk] = jcg

        matched_journal_ids: set = set()
        merged: List[Dict[str, Any]] = []

        for fcg in frontier_list:
            cgid = str(fcg.get("cgid") or "").strip()
            lk = _normalize_cg_lookup_key(fcg.get("title"), fcg.get("system"))
            jcg = journal_by_id.get(cgid) if cgid else None
            if jcg is None and lk:
                jcg = journal_by_lookup.get(lk)
            if jcg is not None and jcg.get("cgid"):
                matched_journal_ids.add(str(jcg["cgid"]))

            joined_entry = joined_by_key.get(lk) if lk else None
            enrolled = bool(jcg is not None or joined_entry is not None)
            expiry = str((jcg or {}).get("expiry") or fcg.get("expiry") or "").strip()
            rem_sec, rem_label = compute_cg_time_remaining(expiry, now_utc=now_utc)
            if not enrolled and rem_sec is not None and rem_sec == 0:
                exp_dt = _parse_iso_utc(expiry)
                cur_now = now_utc or datetime.now(timezone.utc)
                if cur_now.tzinfo is None:
                    cur_now = cur_now.replace(tzinfo=timezone.utc)
                if exp_dt and (cur_now - exp_dt).total_seconds() > 3600:
                    continue

            cur_total = fcg.get("current_total")
            if cur_total is None and jcg is not None:
                cur_total = jcg.get("current_total")
            elif jcg is not None and jcg.get("current_total") is not None:
                cur_total = max(_safe_int(cur_total, 0), _safe_int(jcg.get("current_total"), 0))

            contributors = fcg.get("contributors")
            if contributors is None and jcg is not None:
                contributors = jcg.get("contributors")
            elif jcg is not None and jcg.get("contributors") is not None:
                contributors = max(_safe_int(contributors, 0), _safe_int(jcg.get("contributors"), 0))

            merged.append({
                "cgid": cgid or str((jcg or {}).get("cgid") or ""),
                "title": fcg.get("title") or (jcg or {}).get("title") or "",
                "system": fcg.get("system") or (jcg or {}).get("system") or "",
                "station": fcg.get("station") or (jcg or {}).get("station") or "",
                "activity_type": fcg.get("activity_type") or "",
                "objective": fcg.get("objective") or "",
                "expiry": expiry,
                "time_remaining_sec": rem_sec,
                "time_remaining_label": rem_label,
                "is_complete": bool((jcg or {}).get("is_complete")),
                "current_total": cur_total,
                "target_qty": fcg.get("target_qty"),
                "contributors": contributors,
                "current_tier": fcg.get("current_tier") or "",
                "max_tier": fcg.get("max_tier") or "",
                "tier_reached": (jcg or {}).get("tier_reached") or "",
                "top_tier": (jcg or {}).get("top_tier") or "",
                "top_tier_bonus": (jcg or {}).get("top_tier_bonus") or "",
                "bonus": (jcg or {}).get("bonus"),
                "enrolled": enrolled,
                "player_contribution": (jcg or {}).get("player_contribution"),
                "player_percentile_band": (jcg or {}).get("player_percentile_band"),
                "journal_updated_at": (jcg or {}).get("journal_updated_at") or ((joined_entry or {}).get("joined_at") or ""),
                "source": "frontier+journal" if jcg is not None else "frontier",
            })

        # Add any Journal CGs not present in the Frontier feed (e.g. offline fallback or just-completed)
        for jid, jcg in journal_by_id.items():
            if jid in matched_journal_ids:
                continue
            expiry = str(jcg.get("expiry") or "").strip()
            rem_sec, rem_label = compute_cg_time_remaining(expiry, now_utc=now_utc)
            merged.append({
                "cgid": jid,
                "title": jcg.get("title") or "",
                "system": jcg.get("system") or "",
                "station": jcg.get("station") or "",
                "activity_type": "",
                "objective": "",
                "expiry": expiry,
                "time_remaining_sec": rem_sec,
                "time_remaining_label": rem_label,
                "is_complete": bool(jcg.get("is_complete")),
                "current_total": jcg.get("current_total"),
                "target_qty": None,
                "contributors": jcg.get("contributors"),
                "current_tier": "",
                "max_tier": "",
                "tier_reached": jcg.get("tier_reached") or "",
                "top_tier": jcg.get("top_tier") or "",
                "top_tier_bonus": jcg.get("top_tier_bonus") or "",
                "bonus": jcg.get("bonus"),
                "enrolled": True,
                "player_contribution": jcg.get("player_contribution"),
                "player_percentile_band": jcg.get("player_percentile_band"),
                "journal_updated_at": jcg.get("journal_updated_at") or "",
                "source": "journal",
            })

        merged.sort(
            key=lambda g: (
                0 if g.get("enrolled") else 1,
                g.get("time_remaining_sec") if g.get("time_remaining_sec") is not None else 10**12,
                str(g.get("title") or "").lower(),
            )
        )
        has_frontier = bool(frontier_list)
        has_journal = bool(journal_by_id or joined_by_key)
        src = "frontier+journal" if (has_frontier and has_journal) else ("frontier" if has_frontier else ("journal" if has_journal else "none"))
        return {
            "goals": merged,
            "enrolled_count": sum(1 for g in merged if g.get("enrolled")),
            "active_count": len(merged),
            "last_fetch_ts": last_fetch_ts,
            "source": src,
        }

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
                "community_goals": self.get_community_goals_snapshot(now_utc=now_utc),
            }
