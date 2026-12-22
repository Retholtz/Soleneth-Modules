"""
Elite Dangerous Persistent Massacre Mission Stack Calculator.

Tracks active combat/pirate massacre missions in SQLite (`history.db`), enforces
Elite Dangerous's parallel-attribution rule (at most one oldest incomplete
mission incremented per distinct issuing minor faction per Bounty kill), computes
true minimum kills remaining, overlap multiplier, board-refresh "Grab Next"
recommendations, wing share totals, and rolling session credits/hour.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .journal_indexer import default_history_db_path

_SESSION_WINDOW_SEC = 4.0 * 3600.0
_EXCLUDED_TARGET_TOKENS = ("thargoid", "skimmer", "sentry")


def _parse_event_ts(raw_ev: Dict[str, Any], clock: Callable[[], float]) -> float:
    raw_ts = str(raw_ev.get("timestamp") or "").strip()
    if raw_ts:
        try:
            iso = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            pass
    return float(clock())


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _is_pirate_or_combat_massacre(raw_ev: Dict[str, Any]) -> bool:
    kill_count = _safe_int(raw_ev.get("KillCount"), 0)
    target_faction = str(raw_ev.get("TargetFaction") or "").strip()
    if kill_count <= 0 or not target_faction:
        return False

    blob = " ".join(
        str(raw_ev.get(k) or "").strip().lower()
        for k in ("Name", "LocalisedName", "TargetType", "TargetType_Localised", "TargetFaction")
    )
    if any(tok in blob for tok in _EXCLUDED_TARGET_TOKENS):
        return False

    name_low = str(raw_ev.get("Name") or "").strip().lower()
    if name_low and ("massacre" not in name_low and "pirate" not in name_low and "kill" not in name_low):
        # Some localized events still carry KillCount + TargetFaction; accept unless explicitly excluded above.
        return bool(target_faction)
    return True


def coerce_valid_db_path(raw_path: Any) -> Optional[str]:
    """Return a stripped filesystem path string for real str/PathLike inputs, else None."""
    if getattr(type(raw_path), "__module__", "").startswith("unittest.mock"):
        return None
    if not isinstance(raw_path, (str, os.PathLike)):
        return None
    try:
        fspath_val = os.fspath(raw_path)
    except Exception:
        return None
    if not isinstance(fspath_val, str):
        return None
    text = fspath_val.strip()
    return text or None


class MassacreStackTracker:
    """Thread-safe SQLite-backed Massacre Mission stack tracker and parallel overlap calculator."""

    def __init__(
        self,
        db_path: Optional[Union[str, os.PathLike]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.db_path = coerce_valid_db_path(db_path) or default_history_db_path()
        self._clock: Callable[[], float] = clock or time.time
        db_parent = os.path.dirname(os.path.abspath(self.db_path))
        if db_parent:
            os.makedirs(db_parent, exist_ok=True)
        self._lock = threading.RLock()
        self._initialized_paths: set = set()
        self._init_db()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        abs_p = os.path.abspath(self.db_path)
        if abs_p not in self._initialized_paths:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS active_massacre_missions (
                    mission_id INTEGER PRIMARY KEY,
                    name TEXT DEFAULT '',
                    issuing_faction TEXT NOT NULL,
                    target_faction TEXT NOT NULL,
                    destination_system TEXT DEFAULT '',
                    kill_count INTEGER NOT NULL,
                    kills_done INTEGER DEFAULT 0,
                    reward_cr INTEGER DEFAULT 0,
                    is_wing INTEGER DEFAULT 0,
                    accepted_ts REAL DEFAULT 0.0,
                    expiry TEXT DEFAULT '',
                    ready_to_turn_in INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS massacre_payout_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id INTEGER,
                    reward_cr INTEGER DEFAULT 0,
                    completed_ts REAL DEFAULT 0.0
                );
                """
            )
            conn.commit()
            self._initialized_paths.add(abs_p)
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._open_conn()
            conn.close()

    def rebind_db(self, db_path: Union[str, os.PathLike]) -> None:
        """Rebinds persistence to `db_path` without holding lingering SQLite handles."""
        clean_path = coerce_valid_db_path(db_path)
        if not clean_path:
            return
        with self._lock:
            if os.path.abspath(clean_path) == os.path.abspath(self.db_path):
                return
            self.db_path = clean_path
            db_parent = os.path.dirname(os.path.abspath(self.db_path))
            if db_parent:
                os.makedirs(db_parent, exist_ok=True)
            self._init_db()

    def close(self) -> None:
        """No-op cleanup helper (connections are short-lived and closed after each op)."""
        return None

    def _snapshot_ready_map(self) -> Dict[Tuple[str, str], bool]:
        snap = self.build_snapshot()
        return {
            (str(s["target_faction"]).lower(), str(s["destination_system"]).lower()): bool(s["all_ready"])
            for s in snap.get("stacks", [])
        }

    def _detect_newly_ready_stacks(self, prev_ready: Dict[Tuple[str, str], bool]) -> List[Dict[str, Any]]:
        snap = self.build_snapshot()
        newly_ready: List[Dict[str, Any]] = []
        for s in snap.get("stacks", []):
            key = (str(s["target_faction"]).lower(), str(s["destination_system"]).lower())
            if s.get("all_ready") and not prev_ready.get(key, False):
                newly_ready.append(s)
        return newly_ready

    def handle_journal_event(
        self,
        event_type: str,
        raw_event: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Processes Mission/Bounty journal events and returns newly completed stacks."""
        if not isinstance(raw_event, dict):
            return {"changed": False, "newly_ready_stacks": []}

        ev_name = str(event_type or raw_event.get("event") or "").strip()
        ev_low = ev_name.lower()

        with self._lock:
            conn = self._open_conn()
            try:
                if ev_low == "missionaccepted":
                    mission_id = _safe_int(raw_event.get("MissionID"), 0)
                    if mission_id <= 0 or not _is_pirate_or_combat_massacre(raw_event):
                        return {"changed": False, "newly_ready_stacks": []}
                    name_str = str(raw_event.get("LocalisedName") or raw_event.get("Name") or "").strip()
                    issuing_faction = str(raw_event.get("Faction") or "Unknown Faction").strip()
                    target_faction = str(raw_event.get("TargetFaction") or "").strip()
                    dest_sys = str(raw_event.get("DestinationSystem") or "").strip()
                    kill_count = max(1, _safe_int(raw_event.get("KillCount"), 1))
                    reward_cr = max(0, _safe_int(raw_event.get("Reward"), 0))
                    raw_name = str(raw_event.get("Name") or "")
                    is_wing = 1 if (bool(raw_event.get("Wing")) or "wing" in raw_name.lower()) else 0
                    accepted_ts = _parse_event_ts(raw_event, self._clock)
                    expiry = str(raw_event.get("Expiry") or "").strip()

                    conn.execute(
                        """
                        INSERT INTO active_massacre_missions (
                            mission_id, name, issuing_faction, target_faction, destination_system,
                            kill_count, kills_done, reward_cr, is_wing, accepted_ts, expiry, ready_to_turn_in
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 0)
                        ON CONFLICT(mission_id) DO UPDATE SET
                            name = excluded.name,
                            issuing_faction = excluded.issuing_faction,
                            target_faction = excluded.target_faction,
                            destination_system = excluded.destination_system,
                            kill_count = excluded.kill_count,
                            reward_cr = excluded.reward_cr,
                            is_wing = excluded.is_wing,
                            expiry = excluded.expiry
                        """,
                        (
                            mission_id,
                            name_str,
                            issuing_faction,
                            target_faction,
                            dest_sys,
                            kill_count,
                            reward_cr,
                            is_wing,
                            accepted_ts,
                            expiry,
                        ),
                    )
                    conn.commit()
                    return {"changed": True, "newly_ready_stacks": []}

                if ev_low == "bounty":
                    victim_faction = str(raw_event.get("VictimFaction") or "").strip()
                    if not victim_faction:
                        return {"changed": False, "newly_ready_stacks": []}
                    prev_ready = self._snapshot_ready_map()
                    rows = conn.execute(
                        """
                        SELECT mission_id, issuing_faction, kill_count, kills_done
                        FROM active_massacre_missions
                        WHERE LOWER(target_faction) = LOWER(?)
                          AND ready_to_turn_in = 0
                          AND kills_done < kill_count
                        ORDER BY accepted_ts ASC, mission_id ASC
                        """,
                        (victim_faction,),
                    ).fetchall()
                    if not rows:
                        return {"changed": False, "newly_ready_stacks": []}

                    seen_issuers: set = set()
                    updated_any = False
                    for r in rows:
                        issuer_key = str(r["issuing_faction"] or "").strip().lower()
                        if issuer_key in seen_issuers:
                            continue
                        seen_issuers.add(issuer_key)
                        new_done = min(int(r["kill_count"]), int(r["kills_done"]) + 1)
                        ready = 1 if new_done >= int(r["kill_count"]) else 0
                        conn.execute(
                            "UPDATE active_massacre_missions SET kills_done = ?, ready_to_turn_in = ? WHERE mission_id = ?",
                            (new_done, ready, int(r["mission_id"])),
                        )
                        updated_any = True

                    if not updated_any:
                        return {"changed": False, "newly_ready_stacks": []}
                    conn.commit()
                    return {
                        "changed": True,
                        "newly_ready_stacks": self._detect_newly_ready_stacks(prev_ready),
                    }

                if ev_low == "missionredirected":
                    mission_id = _safe_int(raw_event.get("MissionID"), 0)
                    if mission_id <= 0:
                        return {"changed": False, "newly_ready_stacks": []}
                    prev_ready = self._snapshot_ready_map()
                    cur = conn.execute(
                        """
                        UPDATE active_massacre_missions
                        SET kills_done = kill_count, ready_to_turn_in = 1
                        WHERE mission_id = ?
                        """,
                        (mission_id,),
                    )
                    conn.commit()
                    changed = cur.rowcount > 0
                    newly_ready = self._detect_newly_ready_stacks(prev_ready) if changed else []
                    return {"changed": changed, "newly_ready_stacks": newly_ready}

                if ev_low in ("missioncompleted", "missionabandoned", "missionfailed"):
                    mission_id = _safe_int(raw_event.get("MissionID"), 0)
                    if mission_id <= 0:
                        return {"changed": False, "newly_ready_stacks": []}
                    row = conn.execute(
                        "SELECT reward_cr FROM active_massacre_missions WHERE mission_id = ?",
                        (mission_id,),
                    ).fetchone()
                    if row is None:
                        return {"changed": False, "newly_ready_stacks": []}
                    if ev_low == "missioncompleted":
                        payout = max(0, _safe_int(raw_event.get("Reward"), _safe_int(row["reward_cr"], 0)))
                        completed_ts = _parse_event_ts(raw_event, self._clock)
                        conn.execute(
                            "INSERT INTO massacre_payout_log (mission_id, reward_cr, completed_ts) VALUES (?, ?, ?)",
                            (mission_id, payout, completed_ts),
                        )
                    conn.execute("DELETE FROM active_massacre_missions WHERE mission_id = ?", (mission_id,))
                    conn.commit()
                    return {"changed": True, "newly_ready_stacks": []}

                if ev_low == "missions":
                    active_ids = {
                        _safe_int(m.get("MissionID"), 0)
                        for m in (raw_event.get("Active") or [])
                        if isinstance(m, dict) and _safe_int(m.get("MissionID"), 0) > 0
                    }
                    complete_ids = {
                        _safe_int(m.get("MissionID"), 0)
                        for m in (raw_event.get("Complete") or [])
                        if isinstance(m, dict) and _safe_int(m.get("MissionID"), 0) > 0
                    }
                    live_ids = active_ids | complete_ids
                    prev_ready = self._snapshot_ready_map()
                    existing = conn.execute(
                        "SELECT mission_id, ready_to_turn_in FROM active_massacre_missions"
                    ).fetchall()
                    if not existing:
                        return {"changed": False, "newly_ready_stacks": []}

                    changed = False
                    for r in existing:
                        mid = int(r["mission_id"])
                        if mid not in live_ids:
                            conn.execute("DELETE FROM active_massacre_missions WHERE mission_id = ?", (mid,))
                            changed = True
                        elif mid in complete_ids and not int(r["ready_to_turn_in"] or 0):
                            conn.execute(
                                "UPDATE active_massacre_missions SET kills_done = kill_count, ready_to_turn_in = 1 WHERE mission_id = ?",
                                (mid,),
                            )
                            changed = True
                    if changed:
                        conn.commit()
                    newly_ready = self._detect_newly_ready_stacks(prev_ready) if changed else []
                    return {"changed": changed, "newly_ready_stacks": newly_ready}
            finally:
                conn.close()

        return {"changed": False, "newly_ready_stacks": []}

    def clear_stack(
        self,
        target_faction: Optional[str] = None,
        destination_system: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deletes active massacre missions matching optional faction/system, or all if omitted."""
        tf = str(target_faction or "").strip()
        ds = str(destination_system or "").strip()
        with self._lock:
            conn = self._open_conn()
            try:
                if tf and ds:
                    cur = conn.execute(
                        "DELETE FROM active_massacre_missions WHERE LOWER(target_faction) = LOWER(?) AND LOWER(destination_system) = LOWER(?)",
                        (tf, ds),
                    )
                elif tf:
                    cur = conn.execute(
                        "DELETE FROM active_massacre_missions WHERE LOWER(target_faction) = LOWER(?)",
                        (tf,),
                    )
                else:
                    cur = conn.execute("DELETE FROM active_massacre_missions")
                conn.commit()
                cleared = int(cur.rowcount or 0)
            finally:
                conn.close()
        return {
            "success": True,
            "cleared_count": cleared,
            "ed_massacre_stacks": self.build_snapshot(),
        }

    def build_snapshot(self) -> Dict[str, Any]:
        """Computes per-stack and overall parallel kill-overlap, payouts, and Grab Next hints."""
        now = float(self._clock())
        cutoff = now - _SESSION_WINDOW_SEC

        with self._lock:
            conn = self._open_conn()
            try:
                rows = conn.execute(
                    """
                    SELECT mission_id, name, issuing_faction, target_faction, destination_system,
                           kill_count, kills_done, reward_cr, is_wing, accepted_ts, expiry, ready_to_turn_in
                    FROM active_massacre_missions
                    ORDER BY accepted_ts ASC, mission_id ASC
                    """
                ).fetchall()

                payout_rows = conn.execute(
                    """
                    SELECT reward_cr, completed_ts
                    FROM massacre_payout_log
                    WHERE completed_ts >= ?
                    ORDER BY completed_ts ASC
                    """,
                    (cutoff,),
                ).fetchall()
            finally:
                conn.close()

        session_completed_cr = sum(int(r["reward_cr"] or 0) for r in payout_rows)
        credits_per_hour = 0
        if payout_rows and session_completed_cr > 0:
            earliest_ts = float(payout_rows[0]["completed_ts"] or now)
            for r in rows:
                ats = float(r["accepted_ts"] or 0.0)
                if ats >= cutoff and ats < earliest_ts:
                    earliest_ts = ats
            elapsed_hr = max(now - earliest_ts, 60.0) / 3600.0
            credits_per_hour = int(round(session_completed_cr / elapsed_hr))

        stack_buckets: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for r in rows:
            t_fac = str(r["target_faction"] or "").strip()
            d_sys = str(r["destination_system"] or "").strip()
            s_key = (t_fac.lower(), d_sys.lower())
            bucket = stack_buckets.get(s_key)
            if bucket is None:
                bucket = {
                    "target_faction": t_fac,
                    "destination_system": d_sys,
                    "factions": {},
                }
                stack_buckets[s_key] = bucket

            iss_fac = str(r["issuing_faction"] or "Unknown Faction").strip()
            f_key = iss_fac.lower()
            f_rec = bucket["factions"].get(f_key)
            if f_rec is None:
                f_rec = {
                    "issuing_faction": iss_fac,
                    "mission_count": 0,
                    "ready_count": 0,
                    "kills_total": 0,
                    "kills_done": 0,
                    "kills_remaining": 0,
                    "reward_cr": 0,
                    "wing_reward_cr": 0,
                    "is_grab_next": False,
                }
                bucket["factions"][f_key] = f_rec

            kc = max(0, int(r["kill_count"] or 0))
            kd = max(0, min(kc, int(r["kills_done"] or 0)))
            rem = max(0, kc - kd) if not int(r["ready_to_turn_in"] or 0) else 0
            rew = max(0, int(r["reward_cr"] or 0))
            is_w = bool(r["is_wing"])

            f_rec["mission_count"] += 1
            if int(r["ready_to_turn_in"] or 0) or rem == 0:
                f_rec["ready_count"] += 1
            f_rec["kills_total"] += kc
            f_rec["kills_done"] += kd
            f_rec["kills_remaining"] += rem
            f_rec["reward_cr"] += rew
            if is_w:
                f_rec["wing_reward_cr"] += rew

        stacks_out: List[Dict[str, Any]] = []
        total_missions = 0
        total_min_kills = 0
        grand_reward_cr = 0
        grand_wing_cr = 0

        for s_key, bucket in stack_buckets.items():
            factions_list = sorted(
                bucket["factions"].values(),
                key=lambda f: (-f["kills_remaining"], f["issuing_faction"].lower()),
            )
            missions_total = sum(f["mission_count"] for f in factions_list)
            missions_ready = sum(f["ready_count"] for f in factions_list)
            all_ready = missions_total > 0 and missions_ready >= missions_total
            true_min_rem = max((f["kills_remaining"] for f in factions_list), default=0)
            naive_rem = sum(f["kills_remaining"] for f in factions_list)

            total_k = sum(f["kills_total"] for f in factions_list)
            max_f_k = max((f["kills_total"] for f in factions_list), default=0)
            if true_min_rem > 0:
                overlap_mult = round(naive_rem / true_min_rem, 2)
            elif max_f_k > 0:
                overlap_mult = round(total_k / max_f_k, 2)
            else:
                overlap_mult = 1.0

            # Lowest kills remaining, tie-broken by lowest overall kill height
            best_score = min((f["kills_remaining"], f["kills_total"]) for f in factions_list)
            grab_next: List[str] = []
            for f in factions_list:
                if (f["kills_remaining"], f["kills_total"]) == best_score:
                    f["is_grab_next"] = True
                    grab_next.append(f["issuing_faction"])

            stack_rew = sum(f["reward_cr"] for f in factions_list)
            stack_wing = sum(f["wing_reward_cr"] for f in factions_list)

            total_missions += missions_total
            total_min_kills += true_min_rem
            grand_reward_cr += stack_rew
            grand_wing_cr += stack_wing

            stacks_out.append({
                "stack_key": f"{s_key[0]}::{s_key[1]}",
                "target_faction": bucket["target_faction"],
                "destination_system": bucket["destination_system"],
                "factions": factions_list,
                "missions_total": missions_total,
                "missions_ready_count": missions_ready,
                "all_ready": all_ready,
                "true_min_kills_remaining": true_min_rem,
                "total_naive_kills_remaining": naive_rem,
                "overlap_multiplier": overlap_mult,
                "grab_next_factions": grab_next,
                "grab_next_faction": ", ".join(grab_next),
                "total_reward_cr": stack_rew,
                "wing_reward_cr": stack_wing,
                "solo_reward_cr": stack_rew - stack_wing,
            })

        stacks_out.sort(key=lambda s: (-s["true_min_kills_remaining"], s["target_faction"].lower()))

        return {
            "active_stack_count": len(stacks_out),
            "total_missions": total_missions,
            "total_min_kills_remaining": total_min_kills,
            "total_reward_cr": grand_reward_cr,
            "wing_reward_cr": grand_wing_cr,
            "credits_per_hour": credits_per_hour,
            "session_completed_cr": session_completed_cr,
            "stacks": stacks_out,
        }
