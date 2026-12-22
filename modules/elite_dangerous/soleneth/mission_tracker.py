"""
Elite Dangerous Persistent Active Mission Tracker.

Tracks all active in-game missions (combat, haulage, courier, passenger, Odyssey
on-foot, mining, salvage, exploration) in SQLite (`history.db`), reconciles
authoritatively on login `Missions` events, updates progress from `CargoDepot`,
`Bounty` (parallel faction attribution), and `MissionRedirected`, and prunes
completed/abandoned/failed contracts.
"""

from __future__ import annotations

from datetime import datetime, timezone
import glob
import json
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .journal_indexer import default_history_db_path
from .massacre_tracker import coerce_valid_db_path

MAX_MISSION_SLOTS = 20
EXPIRING_SOON_SEC = 3600

_MISSION_EVENTS = frozenset({
    "Missions",
    "MissionAccepted",
    "MissionRedirected",
    "CargoDepot",
    "Bounty",
    "MissionCompleted",
    "MissionAbandoned",
    "MissionFailed",
})

_ON_FOOT_TOKENS = (
    "onfoot",
    "heist",
    "restore",
    "sabotage",
    "scavenge",
    "shutdown",
    "reactivate",
    "digitalespionage",
    "covert",
    "protect",
    "collect_odyssey",
)

_COMBAT_TOKENS = (
    "massacre",
    "assassinate",
    "pirate",
    "specops",
    "skimmer",
    "bounty",
    "conflict",
)

_HAULAGE_TOKENS = (
    "delivery",
    "collect",
    "altruism",
    "smuggle",
)

_SALVAGE_TOKENS = (
    "salvage",
    "rescue",
    "blackbox",
)

_EXPLORATION_TOKENS = (
    "sightseeing",
    "scan",
    "planetary",
)


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_iso_ts(raw_val: Any) -> float:
    raw = str(raw_val or "").strip()
    if not raw:
        return 0.0
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _parse_event_ts(raw_ev: Dict[str, Any], clock: Callable[[], float]) -> float:
    ts = _parse_iso_ts(raw_ev.get("timestamp"))
    return ts if ts > 0 else float(clock())


def _humanize_mission_name(raw_name: str) -> str:
    s = str(raw_name or "").strip()
    if not s:
        return "Mission"
    if s.lower().startswith("mission_"):
        s = s[len("mission_"):]
    return s.replace("_", " ").strip() or "Mission"


def _classify_mission(raw_ev: Dict[str, Any]) -> str:
    name_low = (
        f"{raw_ev.get('Name') or ''} {raw_ev.get('LocalisedName') or ''}"
    ).strip().lower()
    if (
        "onfoot" in name_low
        or bool(str(raw_ev.get("DestinationSettlement") or "").strip())
        or any(tok in name_low for tok in _ON_FOOT_TOKENS)
    ):
        return "on_foot"
    if _safe_int(raw_ev.get("KillCount"), 0) > 0 or any(tok in name_low for tok in _COMBAT_TOKENS):
        return "combat"
    if "mining" in name_low:
        return "mining"
    if _safe_int(raw_ev.get("PassengerCount"), 0) > 0 or "passenger" in name_low:
        return "passenger"
    has_commodity = bool(
        str(raw_ev.get("Commodity_Localised") or raw_ev.get("Commodity") or "").strip()
    )
    if (_safe_int(raw_ev.get("Count"), 0) > 0 and has_commodity) or any(tok in name_low for tok in _HAULAGE_TOKENS):
        return "haulage"
    if "courier" in name_low or "data" in name_low:
        return "courier"
    if any(tok in name_low for tok in _SALVAGE_TOKENS):
        return "salvage"
    if any(tok in name_low for tok in _EXPLORATION_TOKENS):
        return "exploration"
    return "other"


class MissionTracker:
    """Thread-safe SQLite-backed Elite Dangerous active mission tracker."""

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
                CREATE TABLE IF NOT EXISTS active_missions (
                    mission_id INTEGER PRIMARY KEY,
                    name TEXT DEFAULT '',
                    localised_name TEXT DEFAULT '',
                    category TEXT DEFAULT 'other',
                    issuing_faction TEXT DEFAULT '',
                    target_faction TEXT DEFAULT '',
                    target_name TEXT DEFAULT '',
                    destination_system TEXT DEFAULT '',
                    destination_station TEXT DEFAULT '',
                    destination_settlement TEXT DEFAULT '',
                    commodity TEXT DEFAULT '',
                    commodity_count INTEGER DEFAULT 0,
                    delivered_count INTEGER DEFAULT 0,
                    kill_count INTEGER DEFAULT 0,
                    kills_done INTEGER DEFAULT 0,
                    passenger_count INTEGER DEFAULT 0,
                    reward_cr INTEGER DEFAULT 0,
                    influence TEXT DEFAULT '',
                    reputation TEXT DEFAULT '',
                    is_wing INTEGER DEFAULT 0,
                    is_redirected INTEGER DEFAULT 0,
                    is_complete_ready INTEGER DEFAULT 0,
                    is_failed INTEGER DEFAULT 0,
                    expiry_iso TEXT DEFAULT '',
                    expiry_ts REAL DEFAULT 0.0,
                    accepted_ts REAL DEFAULT 0.0,
                    updated_ts REAL DEFAULT 0.0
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

    def rebind_db(self, new_db_path: Union[str, os.PathLike]) -> None:
        valid = coerce_valid_db_path(new_db_path)
        if not valid:
            return
        with self._lock:
            if os.path.abspath(valid) == os.path.abspath(self.db_path):
                return
            self.db_path = valid
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._init_db()

    def close(self) -> None:
        # Connections are opened/closed per operation for thread safety.
        return None

    def handle_journal_event(
        self,
        event_type: str,
        raw_event: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        ev = raw_event if isinstance(raw_event, dict) else {}
        ev_name = str(event_type or ev.get("event") or "").strip()
        if ev_name not in _MISSION_EVENTS:
            return {"updated": False}

        ev_ts = _parse_event_ts(ev, self._clock)
        with self._lock:
            conn = self._open_conn()
            try:
                if ev_name == "Missions":
                    return self._handle_missions_reconcile(conn, ev, ev_ts)
                if ev_name == "MissionAccepted":
                    return self._handle_mission_accepted(conn, ev, ev_ts)
                if ev_name == "MissionRedirected":
                    return self._handle_mission_redirected(conn, ev, ev_ts)
                if ev_name == "CargoDepot":
                    return self._handle_cargo_depot(conn, ev, ev_ts)
                if ev_name == "Bounty":
                    return self._handle_bounty(conn, ev, ev_ts)
                if ev_name in ("MissionCompleted", "MissionAbandoned", "MissionFailed"):
                    return self._handle_mission_removed(conn, ev)
                return {"updated": False}
            finally:
                conn.close()

    def _handle_missions_reconcile(
        self,
        conn: sqlite3.Connection,
        ev: Dict[str, Any],
        ev_ts: float,
    ) -> Dict[str, Any]:
        active_list = [x for x in (ev.get("Active") or []) if isinstance(x, dict) and x.get("MissionID") is not None]
        complete_list = [x for x in (ev.get("Complete") or []) if isinstance(x, dict) and x.get("MissionID") is not None]
        failed_list = [x for x in (ev.get("Failed") or []) if isinstance(x, dict) and x.get("MissionID") is not None]

        keep_ids = {
            _safe_int(x.get("MissionID"))
            for x in (active_list + complete_list + failed_list)
            if _safe_int(x.get("MissionID")) > 0
        }

        if keep_ids:
            placeholders = ",".join("?" for _ in keep_ids)
            conn.execute(
                f"DELETE FROM active_missions WHERE mission_id NOT IN ({placeholders})",
                tuple(keep_ids),
            )
        else:
            conn.execute("DELETE FROM active_missions")

        existing_rows = {
            int(r["mission_id"]): dict(r)
            for r in conn.execute("SELECT mission_id, expiry_ts FROM active_missions").fetchall()
        }

        def _upsert_placeholder(item: Dict[str, Any], complete_flag: int, failed_flag: int) -> None:
            mid = _safe_int(item.get("MissionID"))
            if mid <= 0:
                return
            expires_sec = _safe_int(item.get("Expires"), 0)
            exp_ts = (ev_ts + expires_sec) if expires_sec > 0 else 0.0
            if mid in existing_rows:
                updates: List[str] = ["updated_ts = ?"]
                params: List[Any] = [ev_ts]
                if complete_flag:
                    updates.append("is_complete_ready = 1")
                if failed_flag:
                    updates.append("is_failed = 1")
                if float(existing_rows[mid].get("expiry_ts") or 0.0) <= 0.0 and exp_ts > 0.0:
                    updates.append("expiry_ts = ?")
                    params.append(exp_ts)
                params.append(mid)
                conn.execute(
                    f"UPDATE active_missions SET {', '.join(updates)} WHERE mission_id = ?",
                    tuple(params),
                )
            else:
                name = str(item.get("Name") or "").strip()
                loc_name = str(item.get("LocalisedName") or "").strip() or _humanize_mission_name(name)
                cat = _classify_mission(item)
                is_wing = 1 if bool(item.get("Wing")) else 0
                conn.execute(
                    """
                    INSERT INTO active_missions (
                        mission_id, name, localised_name, category, is_wing,
                        is_complete_ready, is_failed, expiry_ts, accepted_ts, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (mid, name, loc_name, cat, is_wing, complete_flag, failed_flag, exp_ts, ev_ts, ev_ts),
                )

        for item in active_list:
            _upsert_placeholder(item, 0, 0)
        for item in complete_list:
            _upsert_placeholder(item, 1, 0)
        for item in failed_list:
            _upsert_placeholder(item, 0, 1)

        conn.commit()
        return {"updated": True, "reconciled": len(keep_ids)}

    def _handle_mission_accepted(
        self,
        conn: sqlite3.Connection,
        ev: Dict[str, Any],
        ev_ts: float,
    ) -> Dict[str, Any]:
        mid = _safe_int(ev.get("MissionID"))
        if mid <= 0:
            return {"updated": False}
        name = str(ev.get("Name") or "").strip()
        loc_name = str(ev.get("LocalisedName") or "").strip() or _humanize_mission_name(name)
        cat = _classify_mission(ev)
        issuing = str(ev.get("Faction") or "").strip()
        target_faction = str(ev.get("TargetFaction") or "").strip()
        target_name = str(ev.get("Target_Localised") or ev.get("Target") or "").strip()
        dest_sys = str(ev.get("DestinationSystem") or "").strip()
        dest_stn = str(ev.get("DestinationStation") or "").strip()
        dest_settle = str(ev.get("DestinationSettlement") or "").strip()
        commodity = str(ev.get("Commodity_Localised") or ev.get("Commodity") or "").strip()
        commodity_count = max(0, _safe_int(ev.get("Count"), 0))
        kill_count = max(0, _safe_int(ev.get("KillCount"), 0))
        passenger_count = max(0, _safe_int(ev.get("PassengerCount"), 0))
        reward_cr = max(0, _safe_int(ev.get("Reward"), 0))
        influence = str(ev.get("Influence") or "").strip()
        reputation = str(ev.get("Reputation") or "").strip()
        is_wing = 1 if bool(ev.get("Wing")) else 0
        expiry_iso = str(ev.get("Expiry") or "").strip()
        expiry_ts = _parse_iso_ts(expiry_iso)

        conn.execute(
            """
            INSERT INTO active_missions (
                mission_id, name, localised_name, category, issuing_faction,
                target_faction, target_name, destination_system, destination_station,
                destination_settlement, commodity, commodity_count, delivered_count,
                kill_count, kills_done, passenger_count, reward_cr, influence,
                reputation, is_wing, is_redirected, is_complete_ready, is_failed,
                expiry_iso, expiry_ts, accepted_ts, updated_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, ?)
            ON CONFLICT(mission_id) DO UPDATE SET
                name = excluded.name,
                localised_name = excluded.localised_name,
                category = excluded.category,
                issuing_faction = excluded.issuing_faction,
                target_faction = excluded.target_faction,
                target_name = excluded.target_name,
                destination_system = excluded.destination_system,
                destination_station = excluded.destination_station,
                destination_settlement = excluded.destination_settlement,
                commodity = excluded.commodity,
                commodity_count = excluded.commodity_count,
                kill_count = excluded.kill_count,
                passenger_count = excluded.passenger_count,
                reward_cr = excluded.reward_cr,
                influence = excluded.influence,
                reputation = excluded.reputation,
                is_wing = excluded.is_wing,
                expiry_iso = excluded.expiry_iso,
                expiry_ts = CASE WHEN excluded.expiry_ts > 0 THEN excluded.expiry_ts ELSE active_missions.expiry_ts END,
                accepted_ts = excluded.accepted_ts,
                updated_ts = excluded.updated_ts
            """,
            (
                mid, name, loc_name, cat, issuing, target_faction, target_name,
                dest_sys, dest_stn, dest_settle, commodity, commodity_count,
                kill_count, passenger_count, reward_cr, influence, reputation,
                is_wing, expiry_iso, expiry_ts, ev_ts, ev_ts,
            ),
        )
        conn.commit()
        return {"updated": True, "mission_id": mid}

    def _handle_mission_redirected(
        self,
        conn: sqlite3.Connection,
        ev: Dict[str, Any],
        ev_ts: float,
    ) -> Dict[str, Any]:
        mid = _safe_int(ev.get("MissionID"))
        if mid <= 0:
            return {"updated": False}
        row = conn.execute(
            "SELECT destination_system, destination_station FROM active_missions WHERE mission_id = ?",
            (mid,),
        ).fetchone()
        if not row:
            return {"updated": False}
        new_sys = str(ev.get("NewDestinationSystem") or "").strip() or str(row["destination_system"] or "")
        new_stn = str(ev.get("NewDestinationStation") or "").strip() or str(row["destination_station"] or "")
        conn.execute(
            """
            UPDATE active_missions
            SET destination_system = ?, destination_station = ?, is_redirected = 1, updated_ts = ?
            WHERE mission_id = ?
            """,
            (new_sys, new_stn, ev_ts, mid),
        )
        conn.commit()
        return {"updated": True, "mission_id": mid}

    def _handle_cargo_depot(
        self,
        conn: sqlite3.Connection,
        ev: Dict[str, Any],
        ev_ts: float,
    ) -> Dict[str, Any]:
        mid = _safe_int(ev.get("MissionID"))
        if mid <= 0:
            return {"updated": False}
        row = conn.execute(
            "SELECT commodity_count, delivered_count, is_complete_ready FROM active_missions WHERE mission_id = ?",
            (mid,),
        ).fetchone()
        if not row:
            return {"updated": False}
        delivered = max(_safe_int(row["delivered_count"]), _safe_int(ev.get("ItemsDelivered")))
        total = max(_safe_int(row["commodity_count"]), _safe_int(ev.get("TotalItemsToDeliver")))
        ready = 1 if (total > 0 and delivered >= total) else _safe_int(row["is_complete_ready"])
        conn.execute(
            """
            UPDATE active_missions
            SET delivered_count = ?, commodity_count = ?, is_complete_ready = ?, updated_ts = ?
            WHERE mission_id = ?
            """,
            (delivered, total, ready, ev_ts, mid),
        )
        conn.commit()
        return {"updated": True, "mission_id": mid, "delivered": delivered, "total": total}

    def _handle_bounty(
        self,
        conn: sqlite3.Connection,
        ev: Dict[str, Any],
        ev_ts: float,
    ) -> Dict[str, Any]:
        victim = str(ev.get("VictimFaction") or "").strip()
        if not victim:
            return {"updated": False}
        rows = conn.execute(
            """
            SELECT mission_id, issuing_faction, target_faction, kill_count, kills_done
            FROM active_missions
            WHERE category = 'combat' AND kill_count > kills_done AND is_failed = 0
            ORDER BY accepted_ts ASC, mission_id ASC
            """
        ).fetchall()
        victim_low = victim.lower()
        credited_issuers: set = set()
        updated_ids: List[int] = []
        for row in rows:
            tf = str(row["target_faction"] or "").strip().lower()
            if not tf or tf != victim_low:
                continue
            issuer_key = str(row["issuing_faction"] or "").strip().lower() or f"_id_{row['mission_id']}"
            if issuer_key in credited_issuers:
                continue
            credited_issuers.add(issuer_key)
            new_done = _safe_int(row["kills_done"]) + 1
            kill_target = _safe_int(row["kill_count"])
            ready = 1 if (kill_target > 0 and new_done >= kill_target) else 0
            conn.execute(
                """
                UPDATE active_missions
                SET kills_done = ?, is_complete_ready = MAX(is_complete_ready, ?), updated_ts = ?
                WHERE mission_id = ?
                """,
                (new_done, ready, ev_ts, int(row["mission_id"])),
            )
            updated_ids.append(int(row["mission_id"]))
        if updated_ids:
            conn.commit()
            return {"updated": True, "mission_ids": updated_ids}
        return {"updated": False}

    def _handle_mission_removed(
        self,
        conn: sqlite3.Connection,
        ev: Dict[str, Any],
    ) -> Dict[str, Any]:
        mid = _safe_int(ev.get("MissionID"))
        if mid <= 0:
            return {"updated": False}
        cur = conn.execute("DELETE FROM active_missions WHERE mission_id = ?", (mid,))
        conn.commit()
        return {"updated": cur.rowcount > 0, "removed_id": mid}

    def rehydrate_from_journals(
        self,
        journal_dir: Optional[str],
        max_files: int = 8,
    ) -> int:
        """Replays recent journal files oldest-to-newest to restore active missions after restart."""
        if not journal_dir:
            return 0
        expanded = os.path.expandvars(str(journal_dir).strip())
        if not os.path.isdir(expanded):
            return 0
        files = sorted(glob.glob(os.path.join(expanded, "Journal.*.log")))
        if not files:
            return 0
        selected = files[-max(1, int(max_files)):]
        replayed = 0
        for fp in selected:
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line or '"event"' not in line:
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        ev_name = str(ev.get("event") or "").strip()
                        if ev_name in _MISSION_EVENTS:
                            self.handle_journal_event(ev_name, ev)
                            replayed += 1
            except Exception:
                continue
        return replayed

    def clear_missions(self, expired_only: bool = False) -> int:
        now = float(self._clock())
        with self._lock:
            conn = self._open_conn()
            try:
                if expired_only:
                    cur = conn.execute(
                        "DELETE FROM active_missions WHERE is_failed = 1 OR (expiry_ts > 0 AND expiry_ts <= ?)",
                        (now,),
                    )
                else:
                    cur = conn.execute("DELETE FROM active_missions")
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def build_snapshot(self) -> Dict[str, Any]:
        now = float(self._clock())
        with self._lock:
            conn = self._open_conn()
            try:
                rows = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM active_missions").fetchall()
                ]
            finally:
                conn.close()

        missions: List[Dict[str, Any]] = []
        ready_count = 0
        expiring_soon_count = 0
        expired_count = 0
        total_reward_cr = 0
        total_remaining_tons = 0
        by_category: Dict[str, int] = {}

        for r in rows:
            cat = str(r.get("category") or "other")
            expiry_ts = float(r.get("expiry_ts") or 0.0)
            is_failed = bool(r.get("is_failed"))
            is_complete_ready = bool(r.get("is_complete_ready"))
            is_redirected = bool(r.get("is_redirected"))
            ready = bool(is_complete_ready or is_redirected) and not is_failed

            remaining_sec: Optional[int] = None
            is_expired = False
            expiring_soon = False
            if expiry_ts > 0.0:
                diff = int(expiry_ts - now)
                remaining_sec = max(0, diff)
                is_expired = diff <= 0
                expiring_soon = (0 < diff <= EXPIRING_SOON_SEC) and not is_failed

            kill_count = max(0, _safe_int(r.get("kill_count")))
            kills_done = max(0, _safe_int(r.get("kills_done")))
            comm_count = max(0, _safe_int(r.get("commodity_count")))
            deliv_count = max(0, _safe_int(r.get("delivered_count")))
            reward_cr = max(0, _safe_int(r.get("reward_cr")))

            progress_pct: Optional[int] = None
            progress_label = ""
            if kill_count > 0:
                progress_pct = min(100, int(round((kills_done / kill_count) * 100)))
                progress_label = f"{kills_done} / {kill_count} kills"
            elif comm_count > 0:
                progress_pct = min(100, int(round((deliv_count / comm_count) * 100)))
                progress_label = f"{deliv_count} / {comm_count}t"
                if not is_failed and not is_expired and deliv_count < comm_count:
                    total_remaining_tons += (comm_count - deliv_count)
            elif ready:
                progress_pct = 100
                progress_label = "Ready / Redirected"

            if not is_failed:
                total_reward_cr += reward_cr
            if ready:
                ready_count += 1
            if expiring_soon:
                expiring_soon_count += 1
            if is_expired or is_failed:
                expired_count += 1
            by_category[cat] = by_category.get(cat, 0) + 1

            missions.append({
                "mission_id": int(r["mission_id"]),
                "name": str(r.get("name") or ""),
                "title": str(r.get("localised_name") or _humanize_mission_name(str(r.get("name") or ""))),
                "category": cat,
                "issuing_faction": str(r.get("issuing_faction") or ""),
                "target_faction": str(r.get("target_faction") or ""),
                "target_name": str(r.get("target_name") or ""),
                "destination_system": str(r.get("destination_system") or ""),
                "destination_station": str(r.get("destination_station") or ""),
                "destination_settlement": str(r.get("destination_settlement") or ""),
                "commodity": str(r.get("commodity") or ""),
                "commodity_count": comm_count,
                "delivered_count": deliv_count,
                "kill_count": kill_count,
                "kills_done": kills_done,
                "passenger_count": max(0, _safe_int(r.get("passenger_count"))),
                "reward_cr": reward_cr,
                "influence": str(r.get("influence") or ""),
                "reputation": str(r.get("reputation") or ""),
                "is_wing": bool(r.get("is_wing")),
                "is_redirected": is_redirected,
                "is_complete_ready": is_complete_ready,
                "is_failed": is_failed,
                "ready": ready,
                "expiry_iso": str(r.get("expiry_iso") or ""),
                "expiry_ts": expiry_ts,
                "remaining_sec": remaining_sec,
                "is_expired": is_expired,
                "expiring_soon": expiring_soon,
                "progress_pct": progress_pct,
                "progress_label": progress_label,
                "accepted_ts": float(r.get("accepted_ts") or 0.0),
                "updated_ts": float(r.get("updated_ts") or 0.0),
            })

        def _sort_key(m: Dict[str, Any]) -> Tuple[int, int, int, float, int]:
            return (
                1 if m["is_failed"] else 0,
                1 if m["is_expired"] else 0,
                0 if m["ready"] else 1,
                m["expiry_ts"] if m["expiry_ts"] > 0 else float("inf"),
                m["mission_id"],
            )

        missions.sort(key=_sort_key)

        return {
            "missions": missions,
            "summary": {
                "total_count": len(missions),
                "max_slots": MAX_MISSION_SLOTS,
                "ready_count": ready_count,
                "expiring_soon_count": expiring_soon_count,
                "expired_count": expired_count,
                "total_reward_cr": total_reward_cr,
                "total_remaining_tons": total_remaining_tons,
                "by_category": by_category,
            },
        }

    def format_active_missions_for_prompt(
        self,
        current_system: str = "",
        current_station: str = "",
        max_items: int = 4,
    ) -> str:
        """
        Builds a compact single-line summary of active (non-failed, non-expired) missions
        for PTT live telemetry and contextual crew chatter.
        """
        snap = self.build_snapshot()
        active = [
            m for m in (snap.get("missions") or [])
            if not m.get("is_failed") and not m.get("is_expired")
        ]
        if not active:
            return ""

        cur_sys_low = str(current_system or "").strip().lower()
        cur_stn_low = str(current_station or "").strip().lower()

        def _prio_key(m: Dict[str, Any]) -> Tuple[int, int, int, float]:
            d_sys = str(m.get("destination_system") or "").strip().lower()
            d_stn = str(m.get("destination_station") or "").strip().lower()
            d_set = str(m.get("destination_settlement") or "").strip().lower()
            stn_match = bool(cur_stn_low and cur_stn_low in (d_stn, d_set))
            sys_match = bool(cur_sys_low and d_sys == cur_sys_low)
            return (
                0 if stn_match else 1,
                0 if sys_match else 1,
                0 if m.get("ready") else 1,
                -float(m.get("updated_ts") or 0.0),
            )

        active.sort(key=_prio_key)
        limit = max(1, int(max_items or 4))
        formatted: List[str] = []
        for m in active[:limit]:
            title = str(m.get("title") or "Mission").strip()
            tags: List[str] = []
            if m.get("category") == "on_foot":
                tags.append("[on-foot]")
            if m.get("is_wing"):
                tags.append("[wing]")
            head = f"{title} {' '.join(tags)}".strip() if tags else title

            bits: List[str] = []
            target_name = str(m.get("target_name") or "").strip()
            target_fac = str(m.get("target_faction") or "").strip()
            if target_name and target_name.lower() not in title.lower():
                bits.append(f"target: {target_name}")
            elif target_fac and m.get("category") == "combat":
                bits.append(f"target faction: {target_fac}")

            d_sys = str(m.get("destination_system") or "").strip()
            d_stn = str(m.get("destination_station") or "").strip()
            d_set = str(m.get("destination_settlement") or "").strip()
            if m.get("ready"):
                site = d_stn or d_set
                if site and d_sys:
                    bits.append(f"READY FOR TURN-IN at {site} ({d_sys})")
                elif site:
                    bits.append(f"READY FOR TURN-IN at {site}")
                elif d_sys:
                    bits.append(f"READY FOR TURN-IN ({d_sys})")
                else:
                    bits.append("READY FOR TURN-IN")
            else:
                site = d_set or d_stn
                if site and d_sys:
                    bits.append(f"site: {site} in {d_sys}")
                elif d_sys:
                    bits.append(f"system: {d_sys}")
                elif site:
                    bits.append(f"site: {site}")

            issuing = str(m.get("issuing_faction") or "").strip()
            if issuing:
                bits.append(f"for {issuing}")

            prog = str(m.get("progress_label") or "").strip()
            if prog and prog != "Ready / Redirected":
                bits.append(f"progress: {prog}")

            reward_cr = int(m.get("reward_cr") or 0)
            if reward_cr > 0:
                bits.append(f"payout {reward_cr:,} Cr")

            formatted.append(f"{head} ({', '.join(bits)})" if bits else head)

        more = f" (+{len(active) - limit} more)" if len(active) > limit else ""
        return f"ACTIVE MISSIONS ({len(active)}): " + "; ".join(formatted) + more
