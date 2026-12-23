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
import contextlib
from datetime import datetime, timezone
import glob
import json
import os
import random
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from .cargo_classifier import analyze_cargo_manifest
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

POP_CULTURE_CAMEO_PROB: float = 0.14
POP_CULTURE_CAMEO_COOLDOWN_SEC: float = 720.0
_CAMEO_ALLOWED_ACCENTS = frozenset({
    "default", "american", "british", "scottish", "irish", "australian", "canadian", "french", "german", "nordic",
})

_LOCALIZED_TOKEN_RE = re.compile(r"^\$[A-Za-z0-9_:#=\-]+;$")
_CARRIER_CALLSIGN_ONLY_RE = re.compile(r"^[A-Za-z0-9]{3}-[A-Za-z0-9]{3}$")
_STATION_RECEIVE_TEXT_PREFIXES = ("$station_", "$dockingchatter_", "$docking_", "$comms_station")
_STATION_SIGNAL_TYPES = (
    "outpost",
    "coriolis",
    "orbis",
    "ocellus",
    "asteroidbase",
    "megaship",
    "fleetcarrier",
    "settlement",
    "station",
)

_FACILITY_SUFFIX_RE = re.compile(
    r"\b([A-Z][a-zA-Z0-9'-]+(?:\s+[A-Z0-9][a-zA-Z0-9'-]+){0,3}\s+"
    r"(?:Station|City|Orbital|Port|Dock|Hub|Outpost|Settlement|Terminal|Gateway|Base|Enterprise|Ring|Citadel|Keep|Beacon|Depot|Prospect|Landing|Survey|Plant|Refinery|Installation|Carrier|Vision|Point|Reach|Works|Hold|Colony|Exchange|Market|Anchorage|Memorial|Observatory|Sanctuary|Haven|Bastion|Spire|Vista|Harbou?r|Relay|Platform|Starport))\b"
)
_DOCKING_TARGET_RE = re.compile(
    r"\b(?:request(?:ing)?\s+docking\s+(?:at|to|with|for)|docking\s+(?:at|to|with|for)|inbound\s+(?:to|for)|approach(?:ing)?\s+(?:to\s+)?|cleared\s+(?:for|at)\s+(?:docking\s+at\s+)?)"
    r"([A-Z][a-zA-Z0-9'-]+(?:\s+[A-Z0-9][a-zA-Z0-9'-]+){0,3})"
)
_GENERIC_DOCKING_RE = re.compile(
    r"\b(?:request(?:ing)?\s+docking|docking\s+(?:clearance|permission|bay|pad)|landing\s+pad|starport|flight\s+control|traffic\s+control|docking\s+control|approach\s+control|orbital\s+station|space\s+station)\b",
    re.IGNORECASE,
)

_BIO_CLAIM_RE = re.compile(
    r"\b(?:biolog(?:ical|icals|ics)|bio[\s-]*signals?|biosignals?|exobiolog(?:y|ical)|xenobiolog(?:y|ical)|"
    r"stratum|bacterium|tussock|frutexa|fonticulua|clypeus|concha|recepta|aleoida|cactoida|osseus|tubus|"
    r"fumerola|electricae|fungoida|brain\s+trees?|bark\s+mounds?|crystalline\s+shards?|amphora\s+plants?)\b",
    re.IGNORECASE,
)
_BIO_GENUS_TOKENS: Tuple[str, ...] = (
    "stratum",
    "bacterium",
    "tussock",
    "frutexa",
    "fonticulua",
    "clypeus",
    "concha",
    "recepta",
    "aleoida",
    "cactoida",
    "osseus",
    "tubus",
    "fumerola",
    "electricae",
    "fungoida",
    "anemone",
)
_GEO_CLAIM_RE = re.compile(
    r"\b(?:geologic(?:al|icals|ics)|geo[\s-]*signals?|geosignals?|fumaroles?|geysers?|"
    r"lava\s+spouts?|silicate\s+vapou?rs?|magma\s+vents?|hydrothermal\s+vents?)\b",
    re.IGNORECASE,
)
_RING_CLAIM_RE = re.compile(
    r"\b(?:planetary\s+rings?|icy\s+rings?|metallic\s+rings?|metal[\s-]*rich\s+rings?|rocky\s+rings?|"
    r"ring\s+hotspots?|asteroid\s+rings?|mining\s+(?:in\s+)?the\s+rings?|in\s+the\s+rings?)\b",
    re.IGNORECASE,
)
_TERRAFORMABLE_CLAIM_RE = re.compile(r"\bterraformables?\b", re.IGNORECASE)
_PLANET_CLASS_CLAIM_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("water_world", re.compile(r"\bwater\s+worlds?\b", re.IGNORECASE)),
    ("earth_like", re.compile(r"\b(?:earth[\s-]*like(?:\s+worlds?)?|elws?)\b", re.IGNORECASE)),
    ("ammonia_world", re.compile(r"\bammonia\s+worlds?\b", re.IGNORECASE)),
    ("hmc", re.compile(r"\b(?:high[\s-]*metal[\s-]*content(?:\s+(?:worlds?|bod(?:y|ies)|planets?))?|hmcs?)\b", re.IGNORECASE)),
    ("metal_rich", re.compile(r"\bmetal[\s-]*rich(?:\s+(?:worlds?|bod(?:y|ies)|planets?))\b", re.IGNORECASE)),
    ("gas_giant", re.compile(r"\bgas\s+giants?\b", re.IGNORECASE)),
    ("icy", re.compile(r"\bicy\s+(?:worlds?|bod(?:y|ies)|planets?|moons?)\b", re.IGNORECASE)),
    ("rocky", re.compile(r"\brocky\s+(?:worlds?|bod(?:y|ies)|planets?|moons?)\b", re.IGNORECASE)),
)
_NEGATION_PREFIX_RE = re.compile(
    r"\b(?:no|zero|without|none|lack(?:ing)?|absent|no\s+confirmed|no\s+known)\s+$",
    re.IGNORECASE,
)
_COUNT_WORD_MAP: Dict[str, int] = {
    "two": 2,
    "couple": 2,
    "pair": 2,
    "both": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "dozen": 12,
    "several": 2,
    "multiple": 2,
    "few": 2,
    "handful": 3,
    "many": 3,
}
_PRECEDING_COUNT_RE = re.compile(
    r"(?:\b(\d{1,2})\b|\b(two|couple(?:\s+of)?|pair\s+of|both|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|dozen|several|multiple|few|handful\s+of|many)\b)\s+(?:[a-z-]+\s+){0,2}$",
    re.IGNORECASE,
)
_BODY_DESIGNATION_WORD_RE = re.compile(
    r"\b(?:planet|moon|body|world)\s+([A-H]\s+\d+(?:\s+[a-z])?|\d+(?:\s+[a-z])?)(?=\b|[\s,.;:!?])"
)
_BODY_DESIGNATION_ACTION_RE = re.compile(
    r"\b(?:orbiting|landing\s+on|scanning|mapping|surveying)\s+(?:the\s+)?([A-H]\s+\d+(?:\s+[a-z])?|\d+\s+[a-z])(?=\b|[\s,.;:!?])"
)
_ZERO_PLANET_CLAIM_RE = re.compile(
    r"\b(?:on|orbiting|approaching|scanning|mapping|landing\s+on)\s+(?:the\s+|this\s+|that\s+|a\s+)?(?:planet|moon|planetary\s+surface|world)\b",
    re.IGNORECASE,
)


def _classify_planet_category(subtype: str) -> str:
    s = str(subtype or "").strip().lower()
    if not s:
        return ""
    if "water world" in s:
        return "water_world"
    if "earth" in s and "like" in s:
        return "earth_like"
    if "ammonia world" in s:
        return "ammonia_world"
    if "high metal content" in s or s == "hmc":
        return "hmc"
    if "metal-rich" in s or "metal rich" in s:
        return "metal_rich"
    if "rocky ice" in s:
        return "rocky_ice"
    if "icy" in s:
        return "icy"
    if "rocky" in s:
        return "rocky"
    if "gas giant" in s or "sudarsky" in s or "helium" in s:
        return "gas_giant"
    return ""


def _short_body_designation(body_name: str, star_system: str) -> str:
    b = re.sub(r"\s+", " ", str(body_name or "").strip())
    sys_c = re.sub(r"\s+", " ", str(star_system or "").strip())
    if not b:
        return ""
    if sys_c and b.lower().startswith(sys_c.lower() + " "):
        trimmed = b[len(sys_c):].strip()
        if trimmed:
            return re.sub(r"\s+", " ", trimmed)
    return b


def _humanize_signal_genus(raw: Any) -> str:
    try:
        from .system_intel import _humanize_bio_name
        return _humanize_bio_name(raw)
    except Exception:
        s = str(raw or "").strip()
        if s.startswith("$") and s.endswith(";"):
            s = s[1:-1]
        return re.sub(r"[_\s]+", " ", s).strip()

_MAIL_SLOT_STATION_TOKENS: Tuple[str, ...] = (
    "coriolis",
    "orbis",
    "ocellus",
    "bernal",
    "dodecahedron",
    "asteroidbase",
    "asteroid base",
)
_OPEN_PAD_STATION_TOKENS: Tuple[str, ...] = (
    "onfootsettlement",
    "settlement",
    "crateroutpost",
    "craterport",
    "surfacestation",
    "planetaryport",
    "planetaryoutpost",
    "outpost",
    "fleetcarrier",
    "squadroncarrier",
    "carrier",
    "megaship",
    "installation",
    "colonisation",
    "construction",
)

_RE_MAIL_SLOT_PHRASE_THROUGH = re.compile(
    r"\b(?:through|into)\s+the\s+(?:mail[\s-]*slot|orbital\s+slot|docking\s+slot|station\s+slot|access\s+corridor|toast[\s-]*rack)\b",
    re.IGNORECASE,
)
_RE_MAIL_SLOT_NOUN = re.compile(
    r"\b(?:mail[\s-]*slot|orbital\s+slot|docking\s+slot|station\s+slot|toast[\s-]*rack)\b",
    re.IGNORECASE,
)
_RE_ACCESS_CORRIDOR = re.compile(r"\baccess\s+corridor\b", re.IGNORECASE)

_CRIMINAL_SEC_TOKENS: Tuple[str, ...] = ("criminal", "anarchy", "lawless")
_CRIMINAL_GOV_TOKENS: Tuple[str, ...] = ("anarchy", "criminal", "pirate", "syndicate")

_RE_DOCKED_PROCEED_PAD = re.compile(
    r"\b(?:please\s+)?(?:proceed|head|continue|make\s+your\s+way|vector|taxi)\s+(?:to|toward|for|onto)\s+"
    r"(?:your\s+)?(?:assigned\s+)?(?:landing\s+)?pad(?:\s+(?:number\s+)?\d+)?\b",
    re.IGNORECASE,
)
_RE_DOCKED_PROCEED_SLOT = re.compile(
    r"\b(?:please\s+)?(?:proceed|head|fly|enter|make\s+your\s+way)\s+(?:through|into|toward|to)\s+"
    r"(?:the\s+)?(?:mail[\s-]*slot|docking[\s-]*slot|orbital[\s-]*slot|station[\s-]*slot|access\s+corridor|toast[\s-]*rack)\b",
    re.IGNORECASE,
)
_RE_DOCKED_CLEARED_APPROACH = re.compile(
    r"\bcleared\s+(?:for|to)\s+(?:final\s+)?(?:land(?:ing)?|dock(?:ing)?|approach)\b",
    re.IGNORECASE,
)
_RE_DOCKED_FOLLOW_APPROACH = re.compile(
    r"\b(?:please\s+)?follow\s+(?:the\s+)?(?:approach|docking|landing)\s+(?:vector|corridor|lane|lights|markers)\b",
    re.IGNORECASE,
)
_RE_DOCKED_WATCH_SPEED = re.compile(
    r"\b(?:watch|check|reduce|maintain)\s+your\s+(?:approach\s+)?speed(?:\s+(?:on\s+)?(?:entry|approach|through\s+the\s+slot))?\b",
    re.IGNORECASE,
)


_CMDR_DECORATE_NAME_RE = re.compile(r"\$cmdr_decorate:#name=([^;]+);?", re.IGNORECASE)
_CMDR_PREFIX_OR_CREW_RE = re.compile(r"(?:^|\b)(?:crew\s+)?cmdr\.?\s+(.+)$", re.IGNORECASE)


def format_commander_name(raw_name: Any) -> str:
    """Normalizes an Elite Dangerous Commander name, stripping leading CMDR/Commander prefixes."""
    s = re.sub(r"\s+", " ", str(raw_name or "").strip())
    if not s:
        return ""
    s = re.sub(r"^(?:cmdr|commander)\.?\s+", "", s, flags=re.IGNORECASE).strip()
    if s.lower() in ("unknown", "none", "—", "-"):
        return ""
    return s


def extract_cmdr_name(pilot_loc: Any = "", pilot_raw: Any = "") -> str:
    """Extracts and normalizes a human CMDR name from '$cmdr_decorate:#name=...;' or '(Crew )?CMDR ...'."""
    raw_s = str(pilot_raw or "").strip()
    loc_s = str(pilot_loc or "").strip()
    for cand in (raw_s, loc_s):
        if not cand:
            continue
        m = _CMDR_DECORATE_NAME_RE.search(cand)
        if m:
            return format_commander_name(m.group(1))
    for cand in (loc_s, raw_s):
        if not cand:
            continue
        m = _CMDR_PREFIX_OR_CREW_RE.search(cand)
        if m:
            return format_commander_name(m.group(1))
    return ""


def contains_commander_name(text: Any, commander_name: Any) -> bool:
    """Returns True if `text` contains the player's Commander name (case-insensitive word match)."""
    clean_text = str(text or "").strip()
    cmdr = format_commander_name(commander_name)
    if not clean_text or not cmdr:
        return False
    pat = r"\s+".join(re.escape(part) for part in cmdr.split())
    if len(cmdr) <= 2:
        return bool(re.search(rf"\b(?:cmdr|commander)\.?\s+{pat}(?!\w)", clean_text, flags=re.IGNORECASE))
    return bool(re.search(rf"(?<!\w){pat}(?!\w)", clean_text, flags=re.IGNORECASE))


def is_cmdr_or_player_crew_pilot(
    pilot_loc: Any = "",
    pilot_raw: Any = "",
    commander_name: Any = "",
) -> bool:
    """Returns True for human CMDRs, 'Crew CMDR ...' motherships, or entries matching the player's name."""
    raw_s = str(pilot_raw or "").strip()
    loc_s = str(pilot_loc or "").strip()
    if "$cmdr_decorate" in raw_s.lower() or "$cmdr_decorate" in loc_s.lower():
        return True
    if extract_cmdr_name(loc_s, raw_s):
        return True
    cmdr = format_commander_name(commander_name)
    if cmdr:
        cmdr_low = cmdr.lower()
        for cand in (loc_s, raw_s):
            if not cand:
                continue
            stripped = re.sub(r"^(?:crew\s+)?(?:cmdr|commander)\.?\s+", "", cand, flags=re.IGNORECASE).strip()
            if stripped.lower() == cmdr_low or contains_commander_name(cand, cmdr):
                return True
    return False


def _parse_iso_timestamp_sec(raw_ts: Any) -> Optional[float]:
    """Parses an ED ISO-8601 UTC timestamp string to epoch seconds, or None if invalid."""
    s = str(raw_ts or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _compute_effective_notoriety(ctx: Dict[str, Any], now_ts: Optional[float] = None) -> int:
    """Returns effective Notoriety (0..10), decaying 1 point per 2 real hours (7200s)."""
    try:
        raw_n = max(0, min(10, int(ctx.get("notoriety") or 0)))
    except (TypeError, ValueError):
        return 0
    if raw_n <= 0:
        return 0
    try:
        updated_ts = float(ctx.get("notoriety_updated_ts") or 0.0)
    except (TypeError, ValueError):
        updated_ts = 0.0
    if updated_ts <= 0.0:
        return raw_n
    now_v = time.time() if now_ts is None else float(now_ts)
    elapsed = max(0.0, now_v - updated_ts)
    decayed = int(elapsed // 7200.0)
    return max(0, raw_n - decayed)


def classify_reputation_tier(rep_value: Optional[float]) -> str:
    """Maps Elite Dangerous faction/superpower reputation (-100..+100) to official standing tier."""
    if rep_value is None:
        return "Neutral"
    try:
        val = float(rep_value)
    except (TypeError, ValueError):
        return "Neutral"
    if val >= 90.0:
        return "Allied"
    if val >= 35.0:
        return "Friendly"
    if val >= 4.0:
        return "Cordial"
    if val <= -90.0:
        return "Hostile"
    if val <= -35.0:
        return "Unfriendly"
    return "Neutral"


def is_criminal_port(security: Any, government: Any = "", station_type: Any = "") -> bool:
    """Returns True when a non-owned port operates under Anarchy / Criminal / Pirate / Syndicate control."""
    st_low = str(station_type or "").strip().lower()
    if "carrier" in st_low and "owned" in st_low:
        return False
    sec_low = str(security or "").strip().lower()
    gov_low = str(government or "").strip().lower()
    if any(tok in sec_low for tok in _CRIMINAL_SEC_TOKENS):
        return True
    if any(tok in gov_low for tok in _CRIMINAL_GOV_TOKENS):
        return True
    return False


def _replace_preserving_sentence_case(pattern: re.Pattern, replacement: str, text: str) -> str:
    def _rep(m: re.Match) -> str:
        prefix = m.string[:m.start()].rstrip()
        is_start = (not prefix) or prefix.endswith((".", "!", "?", "\n", ":", "—"))
        return (replacement[0].upper() + replacement[1:]) if is_start else replacement
    return pattern.sub(_rep, text)


def sanitize_docked_callout(text: str) -> str:
    """
    Deterministic guard ensuring post-touchdown Docked callouts never instruct a landed
    Commander to proceed to a pad, enter the mail slot, or follow an approach vector.
    """
    raw = str(text or "")
    if not raw:
        return raw
    out = _replace_preserving_sentence_case(_RE_DOCKED_PROCEED_SLOT, "docking clamps are engaged", raw)
    out = _replace_preserving_sentence_case(_RE_DOCKED_PROCEED_PAD, "your ship is secured on the pad", out)
    out = _replace_preserving_sentence_case(_RE_DOCKED_CLEARED_APPROACH, "touchdown confirmed", out)
    out = _replace_preserving_sentence_case(_RE_DOCKED_FOLLOW_APPROACH, "welcome aboard", out)
    out = _replace_preserving_sentence_case(_RE_DOCKED_WATCH_SPEED, "engines are standing down on the pad", out)
    return re.sub(r" {2,}", " ", out)


_RE_AN_ANARCHY_SECTOR = re.compile(
    r"\b(an?)\s+anarchy\s+(systems?|sectors?|space|territory|zones?|regions?)\b",
    re.IGNORECASE,
)
_RE_ANARCHY_SECTOR = re.compile(
    r"\banarchy\s+(systems?|sectors?|space|territory|zones?|regions?)\b",
    re.IGNORECASE,
)
_RE_AN_ANARCHY_PORT = re.compile(
    r"\b(an?)\s+anarchy\s+(ports?|stations?|outposts?|settlements?|bases?|hubs?|facilit(?:y|ies))\b",
    re.IGNORECASE,
)
_RE_ANARCHY_PORT = re.compile(
    r"\banarchy\s+(ports?|stations?|outposts?|settlements?|bases?|hubs?|facilit(?:y|ies))\b",
    re.IGNORECASE,
)
_RE_ANARCHY_BARE = re.compile(r"\banarchy\b", re.IGNORECASE)


def format_spoken_security(security: Any) -> str:
    """Formats security level for spoken prompts, mapping legacy Anarchy/Lawless to Criminal Sector."""
    s = str(security or "").strip()
    if not s:
        return s
    low = s.lower()
    if "anarchy" in low or "lawless" in low:
        return "Criminal Sector"
    return s


def format_spoken_government(government: Any) -> str:
    """Formats government label for spoken prompts, mapping legacy Anarchy to Criminal."""
    s = str(government or "").strip()
    if not s:
        return s
    if "anarchy" in s.lower():
        return "Criminal"
    return s


def sanitize_anarchy_terms(text: str) -> str:
    """
    Rewrites legacy 'Anarchy' references in spoken callouts/radio lines to
    ED 4.5+ 'Criminal Sector' / 'Criminal <port>' phrasing, fixing 'an' -> 'a'.
    """
    raw = str(text or "")
    if not raw or "anarchy" not in raw.lower():
        return raw

    def _is_sentence_start(s: str, idx: int) -> bool:
        prefix = s[:idx].rstrip()
        return (not prefix) or prefix.endswith((".", "!", "?", ":", "\n", "\"", "'", "—"))

    def _rep_an_sector(m: re.Match) -> str:
        art = m.group(1)
        noun = m.group(2).lower()
        new_art = "A" if art[0].isupper() else "a"
        label = "Criminal Sectors" if noun.endswith("s") else "Criminal Sector"
        return f"{new_art} {label}"

    def _rep_sector(m: re.Match) -> str:
        noun = m.group(1).lower()
        return "Criminal Sectors" if noun.endswith("s") else "Criminal Sector"

    def _rep_an_port(m: re.Match) -> str:
        art, noun = m.group(1), m.group(2)
        new_art = "A" if art[0].isupper() else "a"
        return f"{new_art} Criminal {noun}"

    def _rep_port(m: re.Match) -> str:
        return f"Criminal {m.group(1)}"

    out = _RE_AN_ANARCHY_SECTOR.sub(_rep_an_sector, raw)
    out = _RE_ANARCHY_SECTOR.sub(_rep_sector, out)
    out = _RE_AN_ANARCHY_PORT.sub(_rep_an_port, out)
    out = _RE_ANARCHY_PORT.sub(_rep_port, out)
    out = _RE_ANARCHY_BARE.sub(
        lambda m: "Criminal Sector" if _is_sentence_start(m.string, m.start()) else "criminal sector",
        out,
    )
    return re.sub(r" {2,}", " ", out).strip()


def roll_dock_speaker(
    *,
    is_elevated: bool,
    station_available: bool,
    crew_available: bool,
    rng: Optional[Callable[[], float]] = None,
) -> str:
    """
    Rolls speaker ownership for Docked / Undocked transitions:
      - Normal (both available): 45% station, 45% crew, 10% quiet
      - Elevated (Allied/Hostile/Wanted/Notorious, both available): 75% station, 20% crew, 5% quiet
      - Station-only: 75% (elevated) or 45% (normal) station, else quiet
      - Station unavailable: "default" (yield to existing ChitChat gating)
    """
    if not station_available:
        return "default"
    r = float((rng or random.random)())
    station_p = 0.75 if is_elevated else 0.45
    if crew_available:
        crew_p = 0.20 if is_elevated else 0.45
        if r < station_p:
            return "station"
        if r < (station_p + crew_p):
            return "crew"
        return "quiet"
    return "station" if r < station_p else "quiet"


def _pick_carrier_address(
    commander_name: str = "",
    raw_callsign: str = "",
    rng: Optional[Callable[[], float]] = None,
) -> str:
    """Mixes official 'Commander <CMDR Name>' and configured Soleneth callsigns for owned carriers."""
    cmdr = format_commander_name(commander_name)
    callsigns = [c.strip() for c in str(raw_callsign or "").split(";") if c.strip()]
    rand_fn = rng or random.random
    if cmdr and callsigns:
        if rand_fn() < 0.5:
            return f"Commander {cmdr}"
        idx = min(len(callsigns) - 1, int(rand_fn() * len(callsigns)))
        return callsigns[idx]
    if cmdr:
        return f"Commander {cmdr}"
    if callsigns:
        idx = min(len(callsigns) - 1, int(rand_fn() * len(callsigns)))
        return callsigns[idx]
    return "Commander"


def _empty_settlement_raid(station_name: str = "") -> Dict[str, Any]:
    return {
        "station_name": str(station_name or "").strip(),
        "murders": 0,
        "violent_crimes": 0,
        "power_regulator_pulled": False,
        "victims": [],
    }


def is_settlement_compromised(raid: Optional[Dict[str, Any]]) -> bool:
    """Returns True when a settlement has had its Power Regulator pulled or lethal/heavy raid combat logged."""
    if not isinstance(raid, dict):
        return False
    if bool(raid.get("power_regulator_pulled")):
        return True
    try:
        if int(raid.get("murders") or 0) >= 1:
            return True
    except (TypeError, ValueError):
        pass
    try:
        if int(raid.get("violent_crimes") or 0) >= 3:
            return True
    except (TypeError, ValueError):
        pass
    return False


def format_settlement_raid_grounding(raid: Optional[Dict[str, Any]]) -> str:
    """Builds strict ground-truth departure context for Ship Crew after a settlement raid or power shutdown."""
    if not is_settlement_compromised(raid):
        return ""
    stn = str((raid or {}).get("station_name") or "the settlement").strip()
    try:
        murders = max(0, int((raid or {}).get("murders") or 0))
    except (TypeError, ValueError):
        murders = 0
    reg = bool((raid or {}).get("power_regulator_pulled"))
    if reg and murders > 0:
        kill_word = "kill" if murders == 1 else "kills"
        return (
            f" SETTLEMENT RAID / DARK SITE (ground truth for departure from {stn}): "
            f"Power Regulator was PULLED (reactor offline, settlement lights and comms are dead) "
            f"and {murders} on-foot {kill_word} were logged during the raid. "
            f"Settlement flight control is completely silent — NEVER pretend ATC responded or cleared departure. "
            f"Comment naturally in-character as the ship crew on dusting off from the dark site, "
            f"referencing the pulled Power Regulator and/or the {murders} {kill_word} (use ONLY this exact count)."
        )
    if reg:
        return (
            f" SETTLEMENT POWER SHUTDOWN (ground truth for departure from {stn}): "
            f"Power Regulator was PULLED (reactor offline, settlement comms are completely dead). "
            f"Settlement flight control is silent — NEVER pretend ATC responded or cleared departure. "
            f"Comment naturally in-character as the ship crew on pulling the Power Regulator and lifting off in the dark "
            f"(do NOT invent kill counts)."
        )
    if murders > 0:
        kill_word = "kill" if murders == 1 else "kills"
        return (
            f" SETTLEMENT RAID (ground truth for departure from {stn}): "
            f"{murders} on-foot {kill_word} were logged during the raid and settlement comms are silent. "
            f"NEVER pretend ATC responded or cleared departure. "
            f"Comment naturally in-character as the ship crew on dusting off after the firefight "
            f"(use ONLY the exact count of {murders} {kill_word})."
        )
    return (
        f" SETTLEMENT FIREFIGHT (ground truth for departure from {stn}): "
        f"Heavy on-foot raid combat occurred and settlement comms are silent. "
        f"NEVER pretend ATC responded or cleared departure. "
        f"Comment naturally in-character as the ship crew on lifting off after the assault (do NOT invent kill counts)."
    )


def station_has_mail_slot(station_type: Any, station_name: Any = "") -> bool:
    """Returns True ONLY for enclosed Large Starports (Coriolis/Orbis/Ocellus/Bernal/Dodecahedron) and Asteroid Bases."""
    st = str(station_type or "").strip().lower()
    if not st:
        return False
    if any(tok in st for tok in _OPEN_PAD_STATION_TOKENS):
        return False
    return any(tok in st for tok in _MAIL_SLOT_STATION_TOKENS)


def sanitize_mail_slot_references(
    text: str,
    station_type: Any = "",
    station_name: Any = "",
) -> str:
    """Rewrites mail-slot / docking-slot phrasing when not at a Large Starport or Asteroid Base."""
    raw = str(text or "")
    if not raw or station_has_mail_slot(station_type, station_name):
        return raw
    out = _RE_MAIL_SLOT_PHRASE_THROUGH.sub("onto the landing pad", raw)
    out = _RE_MAIL_SLOT_NOUN.sub("landing pad", out)
    out = _RE_ACCESS_CORRIDOR.sub("approach lane", out)
    return out


_RE_AN_NPC_ROLE = re.compile(r"\b(an?)\s+NPC[\s-]+([A-Za-z][A-Za-z'-]*)\b", re.IGNORECASE)
_RE_NPC_ROLE = re.compile(
    r"\bNPC[\s-]+(pirates?|raiders?|traders?|pilots?|ships?|vessels?|haulers?|miners?|bounty\s+hunters?|"
    r"security|authority|patrols?|crew|wingm[ae]n|fighters?|smugglers?|enforcers?|liners?|barges?|taxis?|"
    r"couriers?|locals?|traffic|commanders?)\b",
    re.IGNORECASE,
)
_RE_NPCS_PLURAL = re.compile(r"\bNPCs\b", re.IGNORECASE)
_RE_AN_NPC_BARE = re.compile(r"\b(an?)\s+NPC\b", re.IGNORECASE)
_RE_NPC_BARE = re.compile(r"\bNPC\b")


def sanitize_npc_meta_terms(text: str) -> str:
    """Strips out-of-universe 'NPC'/'NPCs' phrasing from in-character radio and crew dialogue."""
    raw = str(text or "")
    if not raw or "npc" not in raw.lower():
        return raw

    def _rep_an_role(m: re.Match) -> str:
        art, role = m.group(1), m.group(2)
        use_an = role[0].lower() in "aeiou"
        new_art = ("An" if use_an else "A") if art[0].isupper() else ("an" if use_an else "a")
        return f"{new_art} {role}"

    def _is_sentence_start(s: str, idx: int) -> bool:
        prefix = s[:idx].rstrip()
        return (not prefix) or prefix.endswith((".", "!", "?", ":", "\n", "\"", "'", "—"))

    def _rep_role(m: re.Match) -> str:
        role = m.group(1)
        if _is_sentence_start(m.string, m.start()):
            return role[0].upper() + role[1:]
        return role

    def _rep_an_bare(m: re.Match) -> str:
        art = m.group(1)
        return ("A local pilot" if art[0].isupper() else "a local pilot")

    out = _RE_AN_NPC_ROLE.sub(_rep_an_role, raw)
    out = _RE_NPC_ROLE.sub(_rep_role, out)
    out = _RE_NPCS_PLURAL.sub(
        lambda m: "Local pilots" if _is_sentence_start(m.string, m.start()) else "local pilots",
        out,
    )
    out = _RE_AN_NPC_BARE.sub(_rep_an_bare, out)
    out = _RE_NPC_BARE.sub(
        lambda m: "Local pilot" if _is_sentence_start(m.string, m.start()) else "local pilot",
        out,
    )
    return re.sub(r" {2,}", " ", out)


_RE_AN_ANARCHY_SECTOR = re.compile(
    r"\b(an?)\s+anarchy\s+(systems?|sectors?|space|territory|zones?|regions?)\b",
    re.IGNORECASE,
)
_RE_ANARCHY_SECTOR = re.compile(
    r"\banarchy\s+(systems?|sectors?|space|territory|zones?|regions?)\b",
    re.IGNORECASE,
)
_RE_AN_ANARCHY_PORT = re.compile(
    r"\b(an?)\s+anarchy\s+(ports?|stations?|outposts?|settlements?|bases?|hubs?|facilit(?:y|ies))\b",
    re.IGNORECASE,
)
_RE_ANARCHY_PORT = re.compile(
    r"\banarchy\s+(ports?|stations?|outposts?|settlements?|bases?|hubs?|facilit(?:y|ies))\b",
    re.IGNORECASE,
)
_RE_ANARCHY_BARE = re.compile(r"\banarchy\b", re.IGNORECASE)


def format_spoken_security(security: Any) -> str:
    """Formats security level for spoken prompts, mapping legacy Anarchy/Lawless to Criminal Sector."""
    s = str(security or "").strip()
    if not s:
        return s
    low = s.lower()
    if "anarchy" in low or "lawless" in low:
        return "Criminal Sector"
    return s


def format_spoken_government(government: Any) -> str:
    """Formats government label for spoken prompts, mapping legacy Anarchy to Criminal."""
    s = str(government or "").strip()
    if not s:
        return s
    if "anarchy" in s.lower():
        return "Criminal"
    return s


def sanitize_anarchy_terms(text: str) -> str:
    """
    Rewrites legacy 'Anarchy' references in spoken callouts/radio lines to
    ED 4.5+ 'Criminal Sector' / 'Criminal <port>' phrasing, fixing 'an' -> 'a'.
    """
    raw = str(text or "")
    if not raw or "anarchy" not in raw.lower():
        return raw

    def _is_sentence_start(s: str, idx: int) -> bool:
        prefix = s[:idx].rstrip()
        return (not prefix) or prefix.endswith((".", "!", "?", ":", "\n", "\"", "'", "—"))

    def _rep_an_sector(m: re.Match) -> str:
        art = m.group(1)
        noun = m.group(2).lower()
        new_art = "A" if art[0].isupper() else "a"
        label = "Criminal Sectors" if noun.endswith("s") else "Criminal Sector"
        return f"{new_art} {label}"

    def _rep_sector(m: re.Match) -> str:
        noun = m.group(1).lower()
        return "Criminal Sectors" if noun.endswith("s") else "Criminal Sector"

    def _rep_an_port(m: re.Match) -> str:
        art, noun = m.group(1), m.group(2)
        new_art = "A" if art[0].isupper() else "a"
        return f"{new_art} Criminal {noun}"

    def _rep_port(m: re.Match) -> str:
        return f"Criminal {m.group(1)}"

    out = _RE_AN_ANARCHY_SECTOR.sub(_rep_an_sector, raw)
    out = _RE_ANARCHY_SECTOR.sub(_rep_sector, out)
    out = _RE_AN_ANARCHY_PORT.sub(_rep_an_port, out)
    out = _RE_ANARCHY_PORT.sub(_rep_port, out)
    out = _RE_ANARCHY_BARE.sub(
        lambda m: "Criminal Sector" if _is_sentence_start(m.string, m.start()) else "criminal sector",
        out,
    )
    return re.sub(r" {2,}", " ", out)

_SYNTH_CALLSIGN_PREFIXES: Tuple[str, ...] = (
    "ALP", "VKT", "KIL", "NVX", "SOL", "LKN", "ZPG", "GTM",
    "FDL", "BRV", "CRV", "DLT", "ECH", "FLC", "GLD", "HZN",
    "ION", "JPR", "KST", "LNX", "MRK", "NBL", "ORN", "PNT",
)

_WANTED_ROLES = frozenset({
    "Pirate Raider",
    "Raider Scout",
    "Blockade Smuggler",
    "Syndicate Enforcer",
    "Freebooter",
    "Smuggler",
})

# Each entry: (ship_type, role_label, topic_hint)
_SYNTH_NPC_POOLS: Dict[str, List[Tuple[str, str, str]]] = {
    "extraction_refinery": [
        ("Panther Clipper", "Bulk Ore Super-Freighter", "heavy ore tonnage, thruster trim under max payload, or clearing the approach lane"),
        ("Type-11 Prospector", "Deep-Core Miner", "seismic charge placement, abrasion blasters, or cracking a motherlode core"),
        ("Type-9 Heavy", "Mining Rig Hauler", "collector limpet swarm status, refinery hopper capacity, or hauling refined metals"),
        ("Type-8 Transporter", "Medium-Pad Ore Runner", "outpost ore delivery run, cargo rack balance, or brisk supercruise transit"),
        ("Python", "Core Prospector", "sub-surface displacement mining or pulse wave analyzer returns in the ring"),
        ("Keelback", "Ring Escort Miner", "fighter bay cover against ring pirates while refining bromellite or platinum"),
        ("Asp Explorer", "Belt Surveyor", "prospector limpet assay results and metallic ring hotspot coordinates"),
    ],
    "high_tech_industrial": [
        ("Panther Clipper", "Mega-Freighter Logistics", "moving bulk machinery or heavy industrial freight on tight corporate schedules"),
        ("Lynx Highliner", "Executive Shuttle", "ferrying corporate directors, board couriers, or priority tech specialists"),
        ("Anaconda", "Corporate Courier", "priority prototype components, encrypted manifests, or high-mass shield draw"),
        ("Type-8 Transporter", "Industrial Supply Runner", "micro-weave cooling hoses, power generators, or outpost resupply run"),
        ("Corsair", "Corporate Security Escort", "convoy screening, interdiction deterrence, or perimeter sensor sweeps"),
        ("Python Mark II", "Tech Interceptor", "high-speed courier escort or thermal tuning checks on overcharged thrusters"),
        ("Diamondback Explorer", "Data Relay Surveyor", "telemetry packet handoffs, wake scans, or cold-running recon"),
    ],
    "tourism_service": [
        ("Lynx Highliner", "Luxury Passenger Liner", "cabin hospitality, smooth orbital approach for VIP guests, or scenic route timing"),
        ("Beluga Liner", "Luxury Cruise Liner", "sightseeing beacon itinerary, wide-beam mail-slot clearance, or passenger comfort"),
        ("Orca", "VIP Charter", "private luxury charter arrival, cabin champagne service, or tourist beacon photos"),
        ("Dolphin", "Sightseeing Charter", "cool-running tourist hop, planetary ring flyby, or guest excursion schedule"),
        ("Imperial Clipper", "Diplomatic Yacht", "high-profile envoy transit, imperial escort etiquette, or priority pad request"),
        ("Cobra Mark V", "Express Charter Courier", "fast courier charter, late-boarding VIP transfer, or smooth atmospheric entry"),
    ],
    "agriculture_colony": [
        ("Panther Clipper", "Colony Bulk Lifter", "hauling thousands of tons of colonisation steel, composites, or biowaste"),
        ("Type-9 Heavy", "Agri-Freighter", "grain/hydroponic bulk haul, agricultural equipment, or orbital depot drop-off"),
        ("Type-8 Transporter", "Settlement Supply Shuttle", "medium-pad supply run to surface farms and colonisation outposts"),
        ("Lynx Highliner", "Colonist Transport", "bringing fresh settlers, homestead engineers, and medical staff to the frontier"),
        ("Type-7 Transporter", "Terraforming Cargo Rig", "atmospheric processor parts, water purifiers, or orbital-to-surface shuttling"),
        ("Caspian Explorer", "Terraforming Surveyor", "biosphere monitoring, soil telemetry, or mapping frontier settlement sites"),
        ("Cobra Mark V", "Frontier Mail Runner", "light express mail, seed banks, or spare tractor parts for remote homesteads"),
    ],
    "military_high_sec": [
        ("Federal Corvette", "Naval Patrol Flagship", "capital-grade sector sweep, heavy hardpoint readiness, or naval picket rotation"),
        ("Python Mark II", "System Defense Interceptor", "high-speed pursuit intercept, wake tracking, or contraband interdiction"),
        ("Kestrel Mark II", "Light Strike Fighter", "agile wingman patrol, close-orbit escort, or combat air patrol check-in"),
        ("Corsair", "Tactical Gunship", "bounty sweep, armed patrol vector, or hardpoint power-distributor check"),
        ("Alliance Chieftain", "Defense Patrol Wing", "anti-piracy response wing, hull reinforcement check, or nav beacon patrol"),
        ("Vulture", "Heavy Patrol Fighter", "close-range dogfight readiness or system authority checkpoint sweep"),
        ("Type-10 Defender", "Armored Munitions Convoy", "turreted convoy defense, heavy armor plating, or military resupply run"),
    ],
    "anarchy_low_sec": [
        ("Corsair", "Pirate Raider", "scanning trader cargo holds for juicy haulage, hatch-breaker limpets, or ambush vectors"),
        ("Kestrel Mark II", "Raider Scout", "fast interdiction scouting, wake-sniping targets, or spotting unescorted freighters"),
        ("Krait MkII", "Freebooter", "salvage hunting, shady black-market fence runs, or dodging system bounties"),
        ("Cobra Mark V", "Blockade Smuggler", "running silent with heat sinks, cold-running past patrols, or hot cargo drop"),
        ("Copperhead", "Blockade Runner", "manifest scan neutraliser timing, running cold past station patrols, or slipping sensitive cargo through high-sec checkpoints"),
        ("Python Mark II", "Bounty Hunter", "hunting wanted targets, unconfirmed bounty scans, or plasma accelerator heat levels"),
        ("Mamba", "Syndicate Enforcer", "high-speed intercept pass, settling syndicate debts, or reckless boost runs"),
        ("Vulture", "Mercenary", "conflict zone contract work, rearming multicannons, or lone-wolf patrol"),
    ],
    "deep_space": [
        ("Caspian Explorer", "Deep-Space Cartographer", "mapping uncharted rings, exobiology surface sweeps, or neutron boost prep"),
        ("Mandalay", "Long-Range Scout", "SCO supercruise overdrive efficiency, planetary flybys, or first-footfall hunting"),
        ("Krait Phantom", "Expedition Surveyor", "deep-black FSS sweeps, AFMU field repairs, or high-value terraformables"),
        ("Diamondback Explorer", "Exobiology Field Runner", "scouting stratum/bacterium biosignals on icy or rocky moons"),
        ("Asp Explorer", "Fuel Rat Rescue Responder", "standing by on rescue frequencies, fuel transfer limpets, or scoop checks"),
        ("Cobra Mark V", "Deep-Range Recon", "nimble canyon reconnaissance, surface landing checks, or distant beacon scans"),
    ],
    "default": [
        ("Panther Clipper", "Heavy Trade Liner", "heavy freight scheduling, wide-hull approach trim, or bulk market run"),
        ("Lynx Highliner", "Regional Passenger Liner", "regional commuter hop, schedule check, or docking corridor traffic"),
        ("Type-8 Transporter", "Independent Freighter", "SCO-assisted haulage, outpost cargo manifest, or local trade margin"),
        ("Type-7 Transporter", "Freighter", "routine commodity transfer, thermal management, or pad clearance"),
        ("Viper Mark III", "System Security Patrol", "routine nav beacon scan, traffic compliance check, or patrol vector"),
        ("Kestrel Mark II", "Security Recon", "fast interceptor sweep, suspicious wake check, or local traffic watch"),
        ("Dolphin", "Charter Craft", "passenger transfer, local system tour, or thermal-cool flight check"),
        ("Mandalay", "Independent Courier", "SCO cruise leg, data courier delivery, or clean jump vector"),
        ("Cobra Mark V", "Freelance Runner", "multi-role mission run, courier packet delivery, or quick turnaround"),
        ("Copperhead", "Blockade Runner", "manifest scan neutraliser timing, running cold past station patrols, or slipping sensitive cargo through high-sec checkpoints"),
    ],
}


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
        if is_cmdr_or_player_crew_pilot(sender):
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

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def remove_matching(self, predicate: Callable[[Dict[str, Any]], bool]) -> int:
        with self._lock:
            before = len(self._entries)
            kept = [e for e in self._entries if not predicate(e)]
            self._entries = collections.deque(kept, maxlen=self.max_entries)
            return before - len(self._entries)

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

    def record_ship_targeted(
        self,
        raw_event: Dict[str, Any],
        now: Optional[float] = None,
        star_system: str = "",
        commander_name: str = "",
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(raw_event, dict):
            return None
        if raw_event.get("TargetLocked") is False:
            return None
        pilot = _pick_field(raw_event, "PilotName_Localised", "PilotName")
        ship = _pick_field(raw_event, "Ship_Localised", "Ship")
        if not pilot and not ship:
            return None
        if is_cmdr_or_player_crew_pilot(
            raw_event.get("PilotName_Localised"),
            raw_event.get("PilotName"),
            commander_name=commander_name,
        ):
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
                "star_system": str(star_system or "").strip(),
                "source": "ShipTargetted",
            },
            now=ts,
        )

    def record_receive_text(
        self,
        raw_event: Dict[str, Any],
        now: Optional[float] = None,
        star_system: str = "",
        is_non_ship_fn: Optional[Callable[[str], bool]] = None,
        commander_name: str = "",
    ) -> Optional[Dict[str, Any]]:
        """
        Captures `From_Localised` / `From` from NPC channels as a confirmed nearby vessel.
        Deliberately ignores `Message_Localised` and `Message` text (except checking the internal
        `$STATION_` / `$DockingChatter_` token prefix so stations are never logged as NPC ships).
        """
        if not isinstance(raw_event, dict):
            return None
        raw_msg = str(raw_event.get("Message") or "").strip().lower()
        if raw_msg.startswith(_STATION_RECEIVE_TEXT_PREFIXES):
            return None
        sender = _pick_field(raw_event, "From_Localised", "From")
        channel = str(raw_event.get("Channel") or "").strip()
        if not sender or not self._is_npc_channel(channel, sender):
            return None
        if is_cmdr_or_player_crew_pilot(
            raw_event.get("From_Localised"),
            raw_event.get("From"),
            commander_name=commander_name,
        ):
            return None
        if _CARRIER_CALLSIGN_ONLY_RE.match(sender):
            return None
        if callable(is_non_ship_fn) and is_non_ship_fn(sender):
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
                "star_system": str(star_system or "").strip(),
                "source": "ReceiveText",
            },
            now=ts,
        )

    def get_entries(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        self.prune(now=now)
        with self._lock:
            return [dict(e) for e in self._entries]

    def pick_vessel(
        self,
        now: Optional[float] = None,
        star_system: str = "",
        exclude_fn: Optional[Callable[[str], bool]] = None,
    ) -> Optional[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        self.prune(now=ts)
        sys_low = str(star_system or "").strip().lower()
        with self._lock:
            if not self._entries:
                return None
            candidates = list(self._entries)
            if sys_low:
                candidates = [
                    e for e in candidates
                    if not str(e.get("star_system") or "").strip()
                    or str(e.get("star_system") or "").strip().lower() == sys_low
                ]
            if callable(exclude_fn):
                candidates = [e for e in candidates if not exclude_fn(str(e.get("pilot_name") or ""))]
            if not candidates:
                return None
            # Prefer vessels not recently spoken for, then most recently seen
            ordered = sorted(
                candidates,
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
        journal_indexer: Any = None,
        bgs_tracker: Any = None,
    ):
        self.game_manager = game_manager
        self.engine = engine
        self.tts_manager = tts_manager or (getattr(engine, "tts_manager", None) if engine is not None else None) or TTSManager(engine=engine)
        self._llm_generator = llm_generator
        self._tts_synthesizer = tts_synthesizer
        self.journal_indexer = journal_indexer
        self.bgs_tracker = bgs_tracker

        self._lock = threading.RLock()
        self.traffic_buffer = LocalTrafficBuffer(ttl_seconds=480.0, max_entries=15)
        self._entity_registry: Dict[str, Dict[str, Any]] = {}
        self._system_ctx: Dict[str, Dict[str, Any]] = {}
        self._next_timer_at: Dict[str, float] = {}
        self._last_carrier_welcome_ts: Dict[str, float] = {}
        self._last_carrier_speaker_id: Dict[str, str] = {}
        self._event_chatter_routing: Dict[str, Tuple[str, str, float]] = {}
        self._last_station_transition_ts: Dict[str, float] = {}
        self._seeded_journal_dirs: Set[str] = set()
        self._recent_synth_roles: Deque[str] = collections.deque(maxlen=6)
        self._last_chatter_pad: Optional[int] = None
        self._last_ambient_spoken_ts: float = 0.0
        self._carrier_welcome_cooldown_sec: float = 180.0
        self._pop_culture_cameo_prob: float = POP_CULTURE_CAMEO_PROB
        self._pop_culture_cameo_cooldown_sec: float = POP_CULTURE_CAMEO_COOLDOWN_SEC
        self._last_pop_culture_cameo_ts: float = 0.0
        self._recent_pop_culture_cameos: Deque[str] = collections.deque(maxlen=15)
        self._running = True
        self._loop_thread: Optional[threading.Thread] = None

        if start_loop:
            self._loop_thread = threading.Thread(
                target=self._timer_loop,
                daemon=True,
                name="AmbientRadioLoop",
            )
            self._loop_thread.start()

    def _resolve_journal_indexer(self) -> Any:
        if self.journal_indexer is not None:
            return self.journal_indexer
        if self.game_manager is not None:
            return getattr(self.game_manager, "ed_journal_indexer", None)
        return None

    @staticmethod
    def _classify_structure_type(station_type: str = "", name: str = "", default: str = "station") -> str:
        st_low = str(station_type or "").strip().lower()
        nm = str(name or "").strip()
        if "carrier" in st_low or "fleetcarrier" in st_low:
            return "carrier"
        if nm and _CARRIER_CALLSIGN_ONLY_RE.match(nm):
            return "carrier"
        if "settlement" in st_low or st_low in ("onfootsettlement", "planetarysettlement", "crateroutpost"):
            return "settlement"
        return default

    def _register_entity(
        self,
        name: str,
        entity_type: str,
        *,
        star_system: str = "",
        station_type: str = "",
        market_id: Any = None,
        source_event: str = "",
        timestamp: str = "",
    ) -> None:
        clean_name = str(name or "").strip()
        if not clean_name:
            return
        etype = str(entity_type or "station").strip().lower()
        if etype not in ("ship", "station", "settlement", "carrier"):
            etype = "station"
        key = clean_name.lower()
        clean_sys = str(star_system or "").strip()
        idx = self._resolve_journal_indexer()
        db_rec: Optional[Dict[str, Any]] = None
        if not clean_sys and idx is not None and hasattr(idx, "lookup_entity"):
            try:
                rec = idx.lookup_entity(clean_name)
                if isinstance(rec, dict):
                    db_rec = rec
            except Exception:
                db_rec = None
        with self._lock:
            existing = self._entity_registry.get(key)
            if existing and existing.get("entity_type") in ("station", "settlement", "carrier") and etype == "ship":
                return
            resolved_sys = str(
                clean_sys
                or (existing or {}).get("star_system")
                or (db_rec or {}).get("star_system")
                or ""
            ).strip()
            self._entity_registry[key] = {
                "entity_name": clean_name,
                "entity_type": etype,
                "station_type": str(station_type or (existing or {}).get("station_type") or (db_rec or {}).get("station_type") or ""),
                "star_system": resolved_sys,
                "market_id": (
                    market_id
                    if market_id is not None
                    else (existing or {}).get("market_id", (db_rec or {}).get("market_id"))
                ),
            }
        if idx is not None and hasattr(idx, "register_entity"):
            try:
                idx.register_entity(
                    clean_name,
                    etype,
                    star_system=resolved_sys,
                    station_type=station_type,
                    market_id=market_id,
                    source_event=source_event,
                    timestamp=timestamp,
                )
            except Exception as e:
                logger.debug("[AMBIENT_RADIO] register_entity error: %s", e)

    def is_non_ship_entity(self, name: str) -> bool:
        """Returns True if `name` is known to be a Station, Settlement, or Fleet Carrier."""
        clean_name = str(name or "").strip()
        if not clean_name:
            return True
        if _CARRIER_CALLSIGN_ONLY_RE.match(clean_name):
            return True
        key = clean_name.lower()
        with self._lock:
            cached = self._entity_registry.get(key)
        if cached:
            return str(cached.get("entity_type") or "") in ("station", "settlement", "carrier")

        idx = self._resolve_journal_indexer()
        if idx is not None and hasattr(idx, "lookup_entity"):
            try:
                rec = idx.lookup_entity(clean_name)
                if isinstance(rec, dict) and rec.get("entity_type"):
                    with self._lock:
                        self._entity_registry[key] = dict(rec)
                    return str(rec["entity_type"]).lower() in ("station", "settlement", "carrier")
            except Exception:
                pass
        return False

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
                    "commander_name": "",
                    "allegiance": "",
                    "government": "",
                    "economy": "",
                    "security": "",
                    "controlling_faction": "",
                    "system_factions": [],
                    "superpower_reputation": {},
                    "station_name": "",
                    "station_type": "",
                    "station_faction": "",
                    "station_allegiance": "",
                    "station_government": "",
                    "station_wanted": False,
                    "station_active_fine": False,
                    "market_id": None,
                    "docked": False,
                    "in_supercruise": False,
                    "at_station_instance": False,
                    "legal_state": "Clean",
                    "notoriety": 0,
                    "notoriety_updated_ts": 0.0,
                    "last_statistics_ts": "",
                    "active_bounties_by_faction": {},
                    "active_fines_by_faction": {},
                    "last_docked_station": None,
                    "settlement_raid": _empty_settlement_raid(),
                    "last_departure_raid": None,
                    "hull_health": None,
                    "cargo_count": None,
                    "cargo_items": None,
                    "live_bodies": {},
                    "fss_body_count": None,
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
        if ch == "visiting_carrier":
            return name if name.lower().startswith("carrier - ") else f"Carrier - {name}"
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
        cargo_items = telemetry_ctx.get("cargo_items")
        if cargo is not None or cargo_items is not None:
            try:
                cargo_info = analyze_cargo_manifest(cargo_items, cargo_count=cargo)
                if (
                    cargo_info.get("total_tons", 0) > 0
                    and cargo_info.get("highest_tier") not in ("empty", "null_utility")
                    and any(tok in role_blob for tok in ("commodit", "market", "quartermaster", "cargo"))
                ):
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
    def synthesize_local_ship(
        system_ctx: Dict[str, Any],
        recent_roles: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        economy = str(system_ctx.get("economy") or "").lower()
        security = str(system_ctx.get("security") or "").lower()
        allegiance = str(system_ctx.get("allegiance") or "Independent")

        if "extraction" in economy or "refinery" in economy:
            bucket = "extraction_refinery"
        elif "high tech" in economy or "industrial" in economy:
            bucket = "high_tech_industrial"
        elif "tourism" in economy or "service" in economy:
            bucket = "tourism_service"
        elif "agri" in economy or "colony" in economy or "terraforming" in economy:
            bucket = "agriculture_colony"
        elif "criminal" in security or "unpoliced" in security:
            bucket = "anarchy_low_sec"
        elif "military" in economy or "high" in security:
            bucket = "military_high_sec"
        elif "anarchy" in security or "low" in security:
            bucket = "anarchy_low_sec"
        elif (
            "known_facilities" in system_ctx
            and not system_ctx.get("known_facilities")
            and (not economy or "none" in economy)
        ):
            bucket = "deep_space"
        else:
            bucket = "default"

        pool = list(_SYNTH_NPC_POOLS.get(bucket) or _SYNTH_NPC_POOLS["default"])
        if bucket not in ("deep_space", "default") and random.random() < 0.20:
            visitor_pool = _SYNTH_NPC_POOLS["default"] + _SYNTH_NPC_POOLS["deep_space"]
            pool = visitor_pool

        recent_set = {str(r).strip().lower() for r in (recent_roles or []) if str(r).strip()}
        fresh = [item for item in pool if item[1].lower() not in recent_set]
        candidates = fresh if fresh else pool

        ship_type, role, topic_hint = random.choice(candidates)
        sb = system_ctx.get("system_bodies")
        if isinstance(sb, dict):
            th_low = topic_hint.lower()
            bio_bodies = sb.get("bio_bodies") or []
            geo_bodies = sb.get("geo_bodies") or []
            ringed_bodies = sb.get("ringed_bodies") or []
            terraformables = sb.get("terraformable_bodies") or []
            planets = sb.get("planets") or []
            needs_bio = any(tok in th_low for tok in ("exobiolog", "biosignal", "stratum", "bacterium", "first-footfall")) and not bio_bodies
            needs_rings = any(tok in th_low for tok in ("ring", "hotspot", "belt")) and not ringed_bodies
            needs_tf = "terraformable" in th_low and not terraformables
            needs_planet = any(tok in th_low for tok in ("planet", "surface", "moon", "canyon")) and not planets
            if needs_bio or needs_rings or needs_tf or needs_planet:
                if bio_bodies:
                    b0 = bio_bodies[0]
                    topic_hint = f"checking confirmed biological signals on {b0.get('name') or b0.get('short_name') or 'local worlds'}"
                elif geo_bodies:
                    g0 = geo_bodies[0]
                    topic_hint = f"surveying confirmed geological signals on {g0.get('name') or g0.get('short_name') or 'local worlds'}"
                elif ringed_bodies:
                    topic_hint = f"scanning rings around {ringed_bodies[0]}"
                elif planets:
                    topic_hint = "deep-space FSS scan checks, planetary transit alignment, or fuel scoop thermal management"
                else:
                    topic_hint = "deep-space transit check, FSD thermal diagnostics, AFMU maintenance, fuel scoop efficiency, or long-range route plotting"
        callsign = f"{random.choice(_SYNTH_CALLSIGN_PREFIXES)}-{random.randint(10, 99)}"
        if role in _WANTED_ROLES:
            is_wanted = random.random() < 0.50
        elif "anarchy" in security or "criminal" in security or "unpoliced" in security:
            is_wanted = random.random() < 0.35
        else:
            is_wanted = False
        return {
            "pilot_name": f"{role} {callsign}",
            "ship_type": ship_type,
            "role": role,
            "topic_hint": topic_hint,
            "faction": allegiance,
            "legal_status": "Wanted" if is_wanted else "Clean",
            "bounty": 0,
            "source": "synthesized",
        }

    def _get_established_system_facilities(
        self,
        star_system: str,
        ctx: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Returns deduplicated established Stations, Settlements, and Fleet Carriers in `star_system`."""
        clean_sys = str(star_system or "").strip()
        seen: set = set()
        facilities: List[str] = []

        def _add(name: Any) -> None:
            s = str(name or "").strip()
            if not s:
                return
            low = s.lower()
            if low not in seen:
                seen.add(low)
                facilities.append(s)

        if clean_sys:
            try:
                from .system_intel import get_ed_system_intel_manager
                intel_mgr = get_ed_system_intel_manager()
                intel = intel_mgr.get_cached_system_intel(clean_sys)
                if isinstance(intel, dict):
                    for st in (intel.get("stations") or []):
                        if isinstance(st, dict):
                            _add(st.get("name"))
                else:
                    intel_mgr.precache_system(clean_sys)
            except Exception as exc:
                logger.debug("[AMBIENT_RADIO] system_intel lookup error for '%s': %s", clean_sys, exc)

            sys_low = clean_sys.lower()
            with self._lock:
                for rec in self._entity_registry.values():
                    if not isinstance(rec, dict):
                        continue
                    etype = str(rec.get("entity_type") or "").lower()
                    rsys = str(rec.get("star_system") or "").strip().lower()
                    if etype in ("station", "settlement", "carrier") and bool(rsys) and rsys == sys_low:
                        _add(rec.get("entity_name"))

        if clean_sys and isinstance(ctx, dict):
            ctx_sys = str(ctx.get("star_system") or "").strip().lower()
            ctx_station = str(ctx.get("station_name") or "").strip()
            if ctx_sys == clean_sys.lower() and ctx_station:
                with self._lock:
                    reg = self._entity_registry.get(ctx_station.lower())
                reg_sys = str((reg or {}).get("star_system") or "").strip().lower()
                if not reg_sys or reg_sys == ctx_sys:
                    _add(ctx_station)

        return facilities

    def _get_foreign_system_facilities(
        self,
        star_system: str,
        known_facilities: Optional[List[str]] = None,
    ) -> List[str]:
        """Returns known station/settlement/carrier names belonging to OTHER star systems (or unknown systems not in `known_facilities`)."""
        sys_low = str(star_system or "").strip().lower()
        known_lows = {str(f).strip().lower() for f in (known_facilities or []) if str(f).strip()}
        seen: set = set()
        foreign: List[str] = []
        with self._lock:
            records = list(self._entity_registry.values())
        for rec in records:
            if not isinstance(rec, dict):
                continue
            etype = str(rec.get("entity_type") or "").lower()
            if etype not in ("station", "settlement", "carrier"):
                continue
            ename = str(rec.get("entity_name") or "").strip()
            if not ename:
                continue
            el = ename.lower()
            if el in known_lows or el in seen:
                continue
            rsys = str(rec.get("star_system") or "").strip().lower()
            if (rsys and sys_low and rsys != sys_low) or (not rsys):
                seen.add(el)
                foreign.append(ename)
        return foreign

    @staticmethod
    def aggregate_system_bodies(
        star_system: str,
        intel_cached: Optional[Dict[str, Any]] = None,
        live_bodies: Optional[Dict[str, Any]] = None,
        fss_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Merges cached EDSM/Spansh bodies with live journal Scan/FSS body records into a ground-truth summary."""
        clean_sys = str(star_system or "").strip()
        merged: Dict[str, Dict[str, Any]] = {}

        def _upsert_body(raw_b: Dict[str, Any]) -> None:
            bname = str(raw_b.get("name") or "").strip()
            if not bname:
                return
            key = bname.lower()
            existing = merged.get(key) or {}
            species = list(existing.get("bio_species") or [])
            for sp in (raw_b.get("bio_species") or []):
                sp_clean = str(sp or "").strip()
                if sp_clean and sp_clean not in species:
                    species.append(sp_clean)
            rings_val = raw_b.get("rings")
            has_rings = bool(existing.get("has_rings") or raw_b.get("has_rings") or (isinstance(rings_val, list) and len(rings_val) > 0))
            tf_state = str(raw_b.get("terraform_state") or existing.get("terraform_state") or "").strip()
            subtype = str(raw_b.get("subtype") or existing.get("subtype") or "").strip()
            kind = str(raw_b.get("kind") or existing.get("kind") or "planet").strip().lower()
            cat = _classify_planet_category(subtype) if kind != "star" else ""
            tf_bool = bool(tf_state and "not terraformable" not in tf_state.lower() and tf_state.lower() != "none")
            merged[key] = {
                "name": bname,
                "short_name": _short_body_designation(bname, clean_sys),
                "kind": kind,
                "subtype": subtype,
                "category": cat,
                "terraform_state": tf_state,
                "terraformable": bool(existing.get("terraformable") or tf_bool),
                "landable": bool(existing.get("landable") or raw_b.get("landable")),
                "has_rings": has_rings,
                "bio_signals": max(int(existing.get("bio_signals") or 0), int(raw_b.get("bio_signals") or 0)),
                "geo_signals": max(int(existing.get("geo_signals") or 0), int(raw_b.get("geo_signals") or 0)),
                "bio_species": species,
            }

        if isinstance(intel_cached, dict):
            for rb in (intel_cached.get("bodies") or []):
                if isinstance(rb, dict):
                    _upsert_body(rb)

        for lb in (live_bodies or {}).values():
            if isinstance(lb, dict):
                _upsert_body(lb)

        bodies_list = list(merged.values())
        stars_list = [b for b in bodies_list if b["kind"] == "star"]
        planets_list = [b for b in bodies_list if b["kind"] != "star"]

        class_counts: Dict[str, int] = {}
        for p in planets_list:
            c = p.get("category") or ""
            if c:
                class_counts[c] = class_counts.get(c, 0) + 1

        desig_set: set = set()
        for b in bodies_list:
            fn = b["name"].lower()
            sn = b["short_name"].lower()
            desig_set.add(fn)
            if sn:
                desig_set.add(sn)
                if len(stars_list) <= 1 and sn.startswith("a ") and len(sn) > 2:
                    desig_set.add(sn[2:].strip())

        terraformable_bodies = [b["name"] for b in planets_list if b["terraformable"]]
        ringed_bodies = [b["name"] for b in bodies_list if b["has_rings"]]
        bio_bodies = [
            {
                "name": b["name"],
                "short_name": b["short_name"],
                "count": b["bio_signals"],
                "species": list(b["bio_species"]),
            }
            for b in planets_list
            if b["bio_signals"] > 0
        ]
        geo_bodies = [
            {
                "name": b["name"],
                "short_name": b["short_name"],
                "count": b["geo_signals"],
            }
            for b in planets_list
            if b["geo_signals"] > 0
        ]

        cached_bc = int((intel_cached or {}).get("body_count") or 0) if isinstance(intel_cached, dict) else 0
        body_count = max(int(fss_count or 0), cached_bc, len(bodies_list))

        return {
            "star_system": clean_sys,
            "has_intel": bool(intel_cached is not None or live_bodies or fss_count is not None),
            "body_count": body_count,
            "bodies": bodies_list,
            "stars": stars_list,
            "planets": planets_list,
            "planet_class_counts": class_counts,
            "known_designations": sorted(desig_set),
            "terraformable_bodies": terraformable_bodies,
            "ringed_bodies": ringed_bodies,
            "bio_bodies": bio_bodies,
            "geo_bodies": geo_bodies,
        }

    def _get_established_system_bodies(
        self,
        star_system: str,
        ctx: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Merges cached EDSM/Spansh system bodies with live journal Scan/FSS signals for `star_system`."""
        clean_sys = str(star_system or "").strip()
        intel_cached: Optional[Dict[str, Any]] = None
        if clean_sys:
            try:
                from .system_intel import get_ed_system_intel_manager
                intel_mgr = get_ed_system_intel_manager()
                intel_cached = intel_mgr.get_cached_system_intel(clean_sys)
                if not isinstance(intel_cached, dict):
                    intel_mgr.precache_system(clean_sys)
                    intel_cached = None
            except Exception as exc:
                logger.debug("[AMBIENT_RADIO] system_intel body lookup error for '%s': %s", clean_sys, exc)

        live_bodies_snap: Dict[str, Any] = {}
        fss_cnt: Optional[int] = None
        if isinstance(ctx, dict):
            with self._lock:
                raw_lb = ctx.get("live_bodies")
                if isinstance(raw_lb, dict):
                    live_bodies_snap = {k: dict(v) for k, v in raw_lb.items() if isinstance(v, dict)}
                fss_cnt = ctx.get("fss_body_count")
        return self.aggregate_system_bodies(
            clean_sys,
            intel_cached=intel_cached,
            live_bodies=live_bodies_snap,
            fss_count=fss_cnt,
        )

    @staticmethod
    def format_system_bodies_grounding(system_bodies: Optional[Dict[str, Any]]) -> str:
        """Formats confirmed planet, bio, geo, and ring ground truth into a strict prompt rule."""
        if not isinstance(system_bodies, dict):
            return ""
        bodies = system_bodies.get("bodies") or []
        if not bodies:
            return (
                "System body telemetry: No planets, moons, rings, biological signals, or geological signals are confirmed in this system. "
                "Do NOT mention or invent specific planet names, planet counts, Water Worlds, Earth-Like worlds, biologicals/exobiology, geological signals, or rings."
            )

        stars = system_bodies.get("stars") or []
        planets = system_bodies.get("planets") or []
        body_count = int(system_bodies.get("body_count") or len(bodies))

        subtype_counts: Dict[str, int] = {}
        for p in planets:
            lbl = str(p.get("subtype") or "Planet").strip()
            subtype_counts[lbl] = subtype_counts.get(lbl, 0) + 1
        if subtype_counts:
            p_summary = ", ".join(f"{cnt} {lbl}" for lbl, cnt in subtype_counts.items())
        else:
            p_summary = "0 planets/moons — star-only system"

        def _notable_rank(b: Dict[str, Any]) -> Tuple[int, int, int, int, str]:
            is_notable_world = 1 if b.get("category") in ("earth_like", "water_world", "ammonia_world") else 0
            return (
                -(1 if b.get("bio_signals", 0) > 0 else 0),
                -(1 if b.get("geo_signals", 0) > 0 else 0),
                -(is_notable_world + (1 if b.get("terraformable") else 0) + (1 if b.get("has_rings") else 0)),
                0 if b.get("kind") != "star" else 1,
                b.get("name", ""),
            )

        notable = sorted(bodies, key=_notable_rank)[:12]
        body_items: List[str] = []
        for b in notable:
            tags: List[str] = []
            if b.get("subtype"):
                tags.append(str(b["subtype"]))
            if b.get("terraformable"):
                tags.append("Terraformable")
            if b.get("has_rings"):
                tags.append("Ringed")
            if b.get("bio_signals", 0) > 0:
                sp_list = b.get("bio_species") or []
                sp_txt = f" ({', '.join(sp_list[:4])})" if sp_list else ""
                tags.append(f"Bio: {b['bio_signals']}{sp_txt}")
            if b.get("geo_signals", 0) > 0:
                tags.append(f"Geo: {b['geo_signals']}")
            lbl = b.get("name") or b.get("short_name")
            body_items.append(f"{lbl} [{'; '.join(tags)}]" if tags else lbl)

        bio_bodies = system_bodies.get("bio_bodies") or []
        if bio_bodies:
            bio_parts = []
            for bb in bio_bodies[:8]:
                sp = bb.get("species") or []
                sp_note = f" ({', '.join(sp)})" if sp else ""
                bio_parts.append(f"{bb['name']} ({bb['count']} signals{sp_note})")
            bio_line = f"Confirmed biological signals ONLY on: {'; '.join(bio_parts)}."
        else:
            bio_line = "Confirmed biological signals in this system: NONE — do NOT mention biologicals, exobiology, bio signals, or flora species."

        geo_bodies = system_bodies.get("geo_bodies") or []
        if geo_bodies:
            geo_parts = [f"{gb['name']} ({gb['count']} signals)" for gb in geo_bodies[:8]]
            geo_line = f"Confirmed geological signals ONLY on: {'; '.join(geo_parts)}."
        else:
            geo_line = "Confirmed geological signals in this system: NONE — do NOT mention geological signals, fumaroles, geysers, vents, or magma sites."

        ringed = system_bodies.get("ringed_bodies") or []
        if ringed:
            ring_line = f"Ringed bodies: {', '.join(ringed[:8])}."
        else:
            ring_line = "Planetary rings: NONE — do NOT mention planetary rings, ring hotspots, or ring mining."

        return (
            f"Confirmed system bodies ({body_count} total, {len(stars)} star(s), {len(planets)} planet/moon(s): {p_summary}): "
            f"{'; '.join(body_items)}. {bio_line} {geo_line} {ring_line} "
            f"STRICT SYSTEM DATA RULE: Only mention planets, moons, planet types, counts, rings, biologicals, or geologicals explicitly listed above. "
            f"NEVER invent planet names, designations, water worlds, counts, biosignals, or geosignals."
        )

    @staticmethod
    def _filter_hallucinated_facilities(
        line: str,
        known_facilities: List[str],
        star_system: str = "",
        foreign_facilities: Optional[List[str]] = None,
    ) -> Optional[str]:
        """
        Guards NPC radio lines against invented starport/settlement/carrier names.
        Replaces unknown or foreign facility names with an established local facility when available,
        or drops the line when the system has no established stations/carriers.
        """
        clean_line = str(line or "").strip()
        if not clean_line:
            return None

        known_clean = [str(f).strip() for f in (known_facilities or []) if str(f).strip()]
        known_lows = [f.lower() for f in known_clean]
        sys_low = str(star_system or "").strip().lower()
        safe_generic = {
            "flight control",
            "traffic control",
            "system authority",
            "system security",
            "fleet carrier",
            "squadron carrier",
            "starport",
            "orbital station",
            "local port",
            "commander",
            "cmdr",
        }

        def _is_allowed(cand: str) -> bool:
            cl = cand.strip().lower()
            if not cl or cl in safe_generic or cl.startswith(("pad ", "bay ", "slot ", "docking ")):
                return True
            if sys_low and (cl == sys_low or cl in sys_low or sys_low in cl):
                return True
            return any(cl == kf or cl in kf or kf in cl for kf in known_lows)

        raw_spans: List[Tuple[int, int, str]] = []
        for pattern in (_DOCKING_TARGET_RE, _FACILITY_SUFFIX_RE):
            for m in pattern.finditer(clean_line):
                cand = m.group(1)
                if not _is_allowed(cand):
                    raw_spans.append((m.start(1), m.end(1), cand))

        if foreign_facilities:
            for fname in foreign_facilities:
                f_clean = str(fname or "").strip()
                if len(f_clean) < 4:
                    continue
                fl = f_clean.lower()
                if fl in safe_generic or any(fl == kf or fl in kf or kf in fl for kf in known_lows):
                    continue
                if sys_low and (fl == sys_low or fl in sys_low or sys_low in fl):
                    continue
                f_pat = re.compile(rf"(?<!\w){re.escape(f_clean)}(?!\w)", re.IGNORECASE)
                for m in f_pat.finditer(clean_line):
                    raw_spans.append((m.start(), m.end(), m.group(0)))

        if raw_spans:
            if not known_clean:
                return None
            # Merge overlapping spans, preferring longer matches
            raw_spans.sort(key=lambda sp: (sp[0], -(sp[1] - sp[0])))
            merged: List[Tuple[int, int, str]] = []
            for sp in raw_spans:
                if merged and sp[0] < merged[-1][1]:
                    if (sp[1] - sp[0]) > (merged[-1][1] - merged[-1][0]):
                        merged[-1] = sp
                else:
                    merged.append(sp)
            out = clean_line
            for start, end, _ in sorted(merged, key=lambda sp: sp[0], reverse=True):
                replacement = random.choice(known_clean)
                out = out[:start] + replacement + out[end:]
            return out

        if not known_clean and _GENERIC_DOCKING_RE.search(clean_line):
            return None
        return clean_line

    @staticmethod
    def _filter_hallucinated_system_bodies(
        line: str,
        system_bodies: Optional[Dict[str, Any]],
        star_system: str = "",
    ) -> Optional[str]:
        """
        Drops NPC radio lines that invent non-existent planet designations, unconfirmed
        biological/geological/ring/terraformable features, or false planet class counts.
        """
        clean_line = str(line or "").strip()
        if not clean_line:
            return None
        if not isinstance(system_bodies, dict):
            return clean_line

        def _is_negated(pos: int) -> bool:
            prefix = clean_line[max(0, pos - 24):pos]
            return bool(_NEGATION_PREFIX_RE.search(prefix))

        known_desigs = {str(d).strip().lower() for d in (system_bodies.get("known_designations") or []) if str(d).strip()}

        # 1. Extract explicit body designations referenced in the line
        referenced_desigs: List[str] = []
        if star_system and star_system.strip():
            sys_body_re = re.compile(
                re.escape(star_system.strip()) + r"\s+([A-H](?:\s+\d+(?:\s+[a-z])?)?|\d+(?:\s+[a-z])?)(?=\b|[\s,.;:!?])"
            )
            for m in sys_body_re.finditer(clean_line):
                des = re.sub(r"\s+", " ", m.group(1).strip()).lower()
                if des:
                    referenced_desigs.append(des)
        for pat in (_BODY_DESIGNATION_WORD_RE, _BODY_DESIGNATION_ACTION_RE):
            for m in pat.finditer(clean_line):
                des = re.sub(r"\s+", " ", m.group(1).strip()).lower()
                if des:
                    referenced_desigs.append(des)

        for des in referenced_desigs:
            if des not in known_desigs:
                return None

        # 2. Biological claims guard
        bio_bodies = system_bodies.get("bio_bodies") or []
        bio_matches = [m for m in _BIO_CLAIM_RE.finditer(clean_line) if not _is_negated(m.start())]
        if bio_matches:
            if not bio_bodies:
                return None
            if referenced_desigs:
                bio_desigs: set = set()
                for bb in bio_bodies:
                    for key in ("name", "short_name"):
                        val = str(bb.get(key) or "").strip().lower()
                        if val:
                            bio_desigs.add(val)
                            if val.startswith("a ") and len(val) > 2:
                                bio_desigs.add(val[2:].strip())
                if not any(d in bio_desigs for d in referenced_desigs):
                    return None
            all_species_low = " ".join(
                str(sp).lower()
                for bb in bio_bodies
                for sp in (bb.get("species") or [])
                if str(sp or "").strip()
            )
            if all_species_low:
                low_line = clean_line.lower()
                for genus in _BIO_GENUS_TOKENS:
                    if re.search(rf"\b{re.escape(genus)}\b", low_line) and genus not in all_species_low:
                        return None

        # 3. Geological claims guard
        geo_bodies = system_bodies.get("geo_bodies") or []
        geo_matches = [m for m in _GEO_CLAIM_RE.finditer(clean_line) if not _is_negated(m.start())]
        if geo_matches:
            if not geo_bodies:
                return None
            if referenced_desigs:
                geo_desigs: set = set()
                for gb in geo_bodies:
                    for key in ("name", "short_name"):
                        val = str(gb.get(key) or "").strip().lower()
                        if val:
                            geo_desigs.add(val)
                            if val.startswith("a ") and len(val) > 2:
                                geo_desigs.add(val[2:].strip())
                if not any(d in geo_desigs for d in referenced_desigs):
                    return None

        # 4. Ring claims guard
        if any(not _is_negated(m.start()) for m in _RING_CLAIM_RE.finditer(clean_line)):
            if not (system_bodies.get("ringed_bodies") or []):
                return None

        # 5. Terraformable claims guard
        if any(not _is_negated(m.start()) for m in _TERRAFORMABLE_CLAIM_RE.finditer(clean_line)):
            if not (system_bodies.get("terraformable_bodies") or []):
                return None

        # 6. Planet class & count guard
        class_counts = system_bodies.get("planet_class_counts") or {}
        for cat_key, pattern in _PLANET_CLASS_CLAIM_PATTERNS:
            for m in pattern.finditer(clean_line):
                if _is_negated(m.start()):
                    continue
                actual_count = int(class_counts.get(cat_key, 0))
                if cat_key in ("rocky", "icy"):
                    actual_count += int(class_counts.get("rocky_ice", 0))
                if actual_count <= 0:
                    return None
                pre_window = clean_line[max(0, m.start() - 28):m.start()]
                m_cnt = _PRECEDING_COUNT_RE.search(pre_window)
                if m_cnt:
                    if m_cnt.group(1):
                        claimed_cnt = int(m_cnt.group(1))
                    else:
                        w_key = re.sub(r"\s+of$", "", str(m_cnt.group(2) or "").strip().lower())
                        claimed_cnt = int(_COUNT_WORD_MAP.get(w_key, 0))
                    if claimed_cnt > actual_count:
                        return None

        # 7. Zero-planet guard (confirmed star-only system)
        if system_bodies.get("has_intel") and not (system_bodies.get("planets") or []):
            if _ZERO_PLANET_CLAIM_RE.search(clean_line):
                return None

        return clean_line

    @staticmethod
    def build_npc_chatter_prompt(vessel: Dict[str, Any], system_ctx: Dict[str, Any]) -> str:
        pilot = vessel.get("pilot_name") or "Unknown Pilot"
        ship = vessel.get("ship_type") or "vessel"
        faction = vessel.get("faction") or system_ctx.get("allegiance") or "Independent"
        legal = vessel.get("legal_status") or ""
        system_name = system_ctx.get("star_system") or "this system"
        economy = system_ctx.get("economy") or "mixed"
        security = format_spoken_security(system_ctx.get("security") or "medium")
        known_facilities = [str(x).strip() for x in (system_ctx.get("known_facilities") or []) if str(x).strip()]

        if known_facilities:
            fac_list = ", ".join(known_facilities[:15])
            examples = "traffic control check-in, mining rig status, security patrol sweep, or trader/pirate banter"
            facility_rule = (
                f"Established stations, settlements, and fleet carriers in this system: {fac_list}. "
                f"If mentioning docking, approach, or flight control, you MUST ONLY reference names from this exact list — "
                f"NEVER invent or name any other station, city, settlement, or carrier."
            )
        else:
            examples = "deep-space transit check, fuel scooping status, exploration scan update, mining rig status, or security/pirate banter"
            facility_rule = (
                "This system has NO known stations, settlements, or fleet carriers. "
                "Do NOT mention docking requests, flight control, starports, cities, settlements, or stations."
            )

        body_rule = ""
        if isinstance(system_ctx.get("system_bodies"), dict):
            formatted_bodies = AmbientRadioEngine.format_system_bodies_grounding(system_ctx["system_bodies"])
            if formatted_bodies:
                body_rule = f"{formatted_bodies} "

        status_hint = f", legal={legal}" if legal else ""
        topic_hint = str(vessel.get("topic_hint") or "").strip()
        flavor_clause = f"Role flavor ideas: {topic_hint}. " if topic_hint else ""
        cmdr_name = format_commander_name(system_ctx.get("commander_name"))
        cmdr_rule = (
            f"NEVER use or impersonate the player's Commander name ('{cmdr_name}' or 'Commander {cmdr_name}') as a speaker, pilot, or callsign in this broadcast. "
            if cmdr_name
            else ""
        )
        return (
            f"Write ONE realistic, original 1-2 sentence over-the-air ship-to-ship or traffic-control radio transmission "
            f"spoken by pilot '{pilot}' flying a {ship} ({faction}{status_hint}) in Elite Dangerous system {system_name} "
            f"(economy: {economy}, security: {security}). "
            f"Examples: {examples}. "
            f"{flavor_clause}"
            f"{facility_rule} "
            f"{body_rule}"
            f"{cmdr_rule}"
            f"Do NOT quote canned game lines, and NEVER use the term 'NPC' or 'NPCs' — refer to everyone in-universe (pilots, pirates, traders, security, locals). "
            f"Output ONLY the spoken radio dialogue (no stage directions or quotes)."
        )

    def _is_pop_culture_enabled(self, game_id: str) -> bool:
        if self.game_manager is not None and hasattr(self.game_manager, "get_chitchat_settings"):
            try:
                cc = self.game_manager.get_chitchat_settings(game_id) or {}
                return bool(cc.get("topic_pop_culture", False))
            except Exception:
                pass
        return False

    @staticmethod
    def _build_grounding_clauses(system_ctx: Dict[str, Any]) -> Tuple[str, str]:
        known_facilities = [str(x).strip() for x in (system_ctx.get("known_facilities") or []) if str(x).strip()]
        if known_facilities:
            fac_list = ", ".join(known_facilities[:15])
            facility_rule = (
                f"Established stations, settlements, and fleet carriers in this system: {fac_list}. "
                f"If mentioning docking, approach, or flight control, you MUST ONLY reference names from this exact list — "
                f"NEVER invent or name any other station, city, settlement, or carrier."
            )
        else:
            facility_rule = (
                "This system has NO known stations, settlements, or fleet carriers. "
                "Do NOT mention docking requests, flight control, starports, cities, settlements, or stations."
            )
        body_rule = ""
        if isinstance(system_ctx.get("system_bodies"), dict):
            formatted_bodies = AmbientRadioEngine.format_system_bodies_grounding(system_ctx["system_bodies"])
            if formatted_bodies:
                body_rule = f"{formatted_bodies} "
        return facility_rule, body_rule

    @staticmethod
    def build_pop_culture_cameo_prompt(
        system_ctx: Dict[str, Any],
        recent_cameos: Optional[List[str]] = None,
    ) -> str:
        system_name = system_ctx.get("star_system") or "this system"
        allegiance = system_ctx.get("allegiance") or "Independent"
        economy = system_ctx.get("economy") or "mixed"
        security = format_spoken_security(system_ctx.get("security") or "medium")
        facility_rule, body_rule = AmbientRadioEngine._build_grounding_clauses(system_ctx)
        recent_list = [str(c).strip() for c in (recent_cameos or []) if str(c).strip()]
        avoid_clause = f" Avoid reusing these recent characters: {', '.join(recent_list)}." if recent_list else ""
        cmdr_name = format_commander_name(system_ctx.get("commander_name"))
        cmdr_rule = (
            f"NEVER use or impersonate the player's Commander name ('{cmdr_name}' or 'Commander {cmdr_name}') as a speaker, pilot, or callsign in this broadcast. "
            if cmdr_name
            else ""
        )
        return (
            f"Create ONE entertaining, sci-fi/space-opera POP CULTURE Easter-egg over-the-air radio transmission "
            f"occurring in Elite Dangerous system {system_name} "
            f"(allegiance: {allegiance}, economy: {economy}, security: {security}). "
            f"You have full creative freedom to choose ANY iconic sci-fi/space-opera character, commander, pilot, or AI "
            f"(either a direct cameo like Elite Dangerous's classic 4th-wall joke pilot callsigns or a playful winking homage — "
            f"never fantasy/medieval characters). Tie their remark naturally to flying/cruising in {system_name}. "
            f"NEVER use the term 'NPC' or 'NPCs'.{avoid_clause} "
            f"{facility_rule} "
            f"{body_rule}"
            f"{cmdr_rule}"
            f"Output ONLY valid JSON with these exact keys: "
            f'{{"speaker_name": "Character Name or Callsign", "gender": "male"|"female", '
            f'"accent": "default"|"american"|"british"|"scottish"|"irish"|"australian"|"canadian", '
            f'"line": "1-2 sentence spoken radio transmission (no quotes or stage directions)"}}. '
            f'CRITICAL GENDER RULE: "gender" MUST be strictly "male" or "female" matching the character\'s canonical voice '
            f'presentation (for both humans and droids/AIs/non-humans — e.g., Kirk, Spock, Han Solo, Obi-Wan, C-3PO, HAL 9000 -> "male"; '
            f'Princess Leia, Ellen Ripley, Uhura, GLaDOS, EDI -> "female").'
        )

    @staticmethod
    def parse_pop_culture_cameo_response(raw: str) -> Optional[Dict[str, str]]:
        txt = str(raw or "").strip()
        if not txt:
            return None
        if txt.startswith("```"):
            txt = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", txt, flags=re.DOTALL).strip()
        try:
            parsed = json.loads(txt)
        except Exception:
            m_obj = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if not m_obj:
                return None
            try:
                parsed = json.loads(m_obj.group(0))
            except Exception:
                return None
        if not isinstance(parsed, dict):
            return None
        speaker = str(parsed.get("speaker_name") or parsed.get("speaker") or "").strip()[:60]
        if not speaker:
            return None
        g_raw = str(parsed.get("gender") or "").strip().lower()
        if g_raw in ("male", "masculine", "man", "m"):
            gender = "male"
        elif g_raw in ("female", "feminine", "woman", "f"):
            gender = "female"
        else:
            return None
        acc_raw = str(parsed.get("accent") or "default").strip().lower()
        accent = acc_raw if acc_raw in _CAMEO_ALLOWED_ACCENTS else "default"
        line = AmbientRadioEngine._trim_to_complete_sentence(str(parsed.get("line") or ""))
        if not line:
            return None
        return {
            "speaker_name": speaker,
            "gender": gender,
            "accent": accent,
            "line": line,
        }

    @staticmethod
    def _resolve_station_pad_range(station_type: str = "", station_name: str = "") -> Tuple[int, int]:
        st = f"{station_type} {station_name}".strip().lower()
        if "outpost" in st:
            return (1, 4)
        if "settlement" in st or "onfoot" in st:
            return (1, 2)
        if "carrier" in st or "megaship" in st:
            return (1, 16)
        if "planetary" in st or "crater" in st or "surface" in st:
            return (1, 12)
        if any(k in st for k in ("orbis", "coriolis", "ocellus", "asteroid", "bernal", "starport")):
            return (1, 45)
        return (1, 12)

    @classmethod
    def _pick_valid_pad(
        cls,
        station_type: str = "",
        station_name: str = "",
        exclude_pad: Optional[int] = None,
    ) -> int:
        lo, hi = cls._resolve_station_pad_range(station_type, station_name)
        candidates = list(range(lo, hi + 1))
        if exclude_pad is not None and len(candidates) > 1 and exclude_pad in candidates:
            candidates = [p for p in candidates if p != exclude_pad]
        return random.choice(candidates)

    @staticmethod
    def build_station_chatter_prompt(system_ctx: Dict[str, Any]) -> str:
        station = system_ctx.get("station_name") or "Local Port"
        st_type = system_ctx.get("station_type") or "Starport"
        allegiance = system_ctx.get("allegiance") or "Independent"
        system_name = system_ctx.get("star_system") or "local space"
        lo, hi = AmbientRadioEngine._resolve_station_pad_range(st_type, station)
        pad_num = system_ctx.get("pad_num")
        if not isinstance(pad_num, int) or not (lo <= pad_num <= hi):
            pad_num = AmbientRadioEngine._pick_valid_pad(
                st_type,
                station,
                exclude_pad=system_ctx.get("last_chatter_pad"),
            )
        angle = random.choice([
            "docking bay clearance or approach vector callout",
            "landing pad maintenance or limpet refueling update",
            "cargo manifest or customs inspection check",
            "local security advisory or traffic departure notice",
        ])
        slot_rule = (
            ""
            if AmbientRadioEngine and station_has_mail_slot(st_type, station)
            else " This facility has exposed open exterior landing pads — NEVER mention a mail slot, mailslot, or enclosed docking corridor."
        )
        return (
            f"Write ONE crisp, immersive 1-2 sentence ambient station radio broadcast from {station} "
            f"({st_type}, {allegiance} allegiance in {system_name}) covering a {angle}. "
            f"Valid landing pads at this facility are Pads {lo}-{hi} "
            f"(if mentioning a pad, use Pad {pad_num} or another pad strictly within {lo}-{hi}; NEVER mention a pad outside {lo}-{hi}).{slot_rule} "
            f"NEVER refer to pilots, ships, or visitors as 'NPC' or 'NPCs'. "
            f"Sound like authentic flight deck / ATC chatter. Output ONLY the spoken radio line."
        )

    @staticmethod
    def _pick_role_slice_topic(speaker_role: str, pad_num: Optional[int] = None) -> str:
        p = int(pad_num) if isinstance(pad_num, int) and 1 <= pad_num <= 16 else random.randint(1, 16)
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
                f"repair limpets patching a minor hull scuff on Pad {p} or tuning hardpoint mounts",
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
            f"landing pad clearances, light-hearted deck crew banter on Pad {p}, or flight-deck operations",
            "squadron check-ins, flight deck traffic, or carrier readiness updates",
        ])

    @staticmethod
    def build_carrier_storytelling_prompt(
        roster_kind: str,
        speaker: Dict[str, str],
        carrier_name: str,
        telemetry_ctx: Dict[str, Any],
        is_docked_chatter: bool = False,
        commander_name: str = "",
        user_callsign: str = "",
        is_departure: bool = False,
        address_choice: Optional[str] = None,
    ) -> str:
        carrier_label = "Squadron Carrier" if roster_kind == "squadron_carrier" else "Fleet Carrier"
        speaker_name = speaker.get("name") or "Flight Control"
        speaker_role = speaker.get("position") or "Deck Crew"
        persona_note = f" Character notes: {speaker['misc']}." if speaker.get("misc") else ""
        addr = str(address_choice or "").strip() or _pick_carrier_address(commander_name, user_callsign)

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
        cargo_items = telemetry_ctx.get("cargo_items")
        if cargo is not None or cargo_items is not None:
            try:
                cargo_info = analyze_cargo_manifest(cargo_items, cargo_count=cargo)
                c_line = str(cargo_info.get("carrier_context_line") or "").strip()
                if c_line:
                    detail_bits.append(c_line)
            except (TypeError, ValueError):
                pass
        away_sec = telemetry_ctx.get("time_away_sec")
        if away_sec and away_sec > 300:
            mins = max(1, int(away_sec // 60))
            detail_bits.append(f"Commander was away for ~{mins} minutes")

        telem_clause = f" Optional ship context: {'; '.join(detail_bits)}." if detail_bits else ""
        pad_num = telemetry_ctx.get("pad_num")
        if not isinstance(pad_num, int) or not (1 <= pad_num <= 16):
            pad_num = AmbientRadioEngine._pick_valid_pad(
                "FleetCarrier",
                carrier_name,
                exclude_pad=telemetry_ctx.get("last_chatter_pad"),
            )
        slice_topic = AmbientRadioEngine._pick_role_slice_topic(speaker_role, pad_num=pad_num)

        if is_departure:
            return (
                f"You are {speaker_name} ({speaker_role}) aboard the Commander's own {carrier_label} '{carrier_name}'.{persona_note} "
                f"Give a crisp, warm 1-2 sentence flight-deck departure clearance and farewell as the ship just lifted off the pad. "
                f"Address the pilot as '{addr}'. "
                f"Do NOT welcome them aboard or confirm touchdown — they are departing now. "
                f"Carriers have exposed open flight-deck pads — NEVER mention a mail slot or enclosed docking corridor. "
                f"NEVER refer to pilots, visitors, or crew as 'NPC' or 'NPCs'. "
                f"Output ONLY the spoken radio transmission."
            )

        lead_action = (
            "Check in with the docked Commander over carrier comms in 2-3 natural spoken sentences"
            if is_docked_chatter
            else "Welcome the Commander home over ship comms in 2-3 natural spoken sentences"
        )
        return (
            f"You are {speaker_name} ({speaker_role}) aboard the Commander's own {carrier_label} '{carrier_name}'.{persona_note} "
            f"{lead_action}, inventing a light, varied slice-of-life carrier update fitting your role about {slice_topic}.{telem_clause} "
            f"Address the pilot as '{addr}'. "
            f"Carriers have exposed open flight-deck pads — NEVER mention a mail slot or enclosed docking corridor. "
            f"NEVER refer to pilots, visitors, or crew as 'NPC' or 'NPCs'. "
            f"Do NOT use canned boilerplate; sound warm and in-character. Output ONLY the spoken radio transmission."
        )

    @staticmethod
    def build_station_transition_prompt(phase: str, standing: Dict[str, Any]) -> str:
        """
        Builds an ATC arrival (`docked`) or departure (`undocked`) radio prompt tailored to
        Commander Name, Station Faction standing, local/external criminal record, Notoriety,
        BGS state, facility layout, and Criminal/Anarchy vs. Lawful tone.
        """
        phase_low = str(phase or "docked").strip().lower()
        is_depart = phase_low == "undocked"
        cmdr = format_commander_name(standing.get("commander_name"))
        addr = f"Commander {cmdr}" if cmdr else "Commander"
        station_name = str(standing.get("station_name") or "Flight Control").strip()
        station_type = str(standing.get("station_type") or "Station").strip()
        faction_name = str(standing.get("station_faction") or standing.get("controlling_faction") or "").strip()
        allegiance = str(standing.get("station_allegiance") or standing.get("allegiance") or "Independent").strip()
        government = format_spoken_government(standing.get("station_government") or standing.get("government") or "")
        rep_tier = str(standing.get("reputation_tier") or "Neutral").strip()
        bgs_state = str(standing.get("faction_state") or "").strip()
        facility_kind = str(standing.get("facility_kind") or "station").strip().lower()
        is_criminal = bool(standing.get("is_criminal"))
        local_wanted = bool(standing.get("local_wanted"))
        local_hostile = bool(standing.get("local_hostile"))
        local_fine = bool(standing.get("local_active_fine"))
        notoriety = int(standing.get("notoriety") or 0)
        ext_bounties = int(standing.get("external_bounties_total") or 0)
        ext_factions = [str(f).strip() for f in (standing.get("external_bounty_factions") or []) if str(f).strip()]
        has_ext_record = bool(standing.get("has_external_criminal_record") or notoriety >= 1 or ext_bounties > 0)

        fac_label = (
            "independent Fleet Carrier deck control"
            if facility_kind == "visiting_carrier"
            else ("surface settlement flight control" if facility_kind == "settlement" else f"{station_type} traffic control")
        )
        owner_clause = f" operated by {faction_name}" if faction_name else ""
        gov_clause = f", {government}" if government else ""

        # Tone & standing directive (Criminal Sector vs Lawful)
        if is_criminal:
            no_anarchy_note = " NEVER use the word 'Anarchy' — refer to outlaw space as a 'Criminal Sector' or 'Criminal port'."
            if local_wanted or has_ext_record:
                rec_bits = []
                if local_wanted:
                    rec_bits.append("flagged locally")
                if notoriety >= 1:
                    rec_bits.append(f"Notoriety {notoriety}")
                if ext_bounties > 0:
                    rec_bits.append(f"{ext_bounties:,} Cr in outside bounties")
                rec_desc = ", ".join(rec_bits) or "a nasty reputation"
                tone_directive = (
                    f"TONE (CRIMINAL SECTOR PORT — AMUSED & IMPRESSED): This is a criminal sector port ({gov_clause.lstrip(', ') or 'Criminal Sector'}). "
                    f"The pilot carries a notorious rap sheet ({rec_desc}). React with dry amusement, roguish respect, or sly appreciation "
                    f"for their criminal exploits (e.g., joking that lawful security must love chasing them, or telling them their credits are good here as long as they keep it off our deck)."
                    f"{no_anarchy_note}"
                )
            elif rep_tier in ("Allied", "Friendly"):
                tone_directive = (
                    f"TONE (CRIMINAL SECTOR PORT — FAVORED REGULAR): Treat {addr} as a trusted {rep_tier.lower()} friend of the house — "
                    f"casual, slyly welcoming, no bureaucratic stiffness."
                    f"{no_anarchy_note}"
                )
            else:
                tone_directive = (
                    "TONE (CRIMINAL SECTOR PORT): Sound relaxed, wry, and faintly sarcastic about lawful rules — keep it short and streetwise."
                    f"{no_anarchy_note}"
                )
        else:
            # Lawful port
            if local_wanted:
                tone_directive = (
                    f"TONE (LAWFUL PORT — FROSTY HOSTILITY / DISDAIN): {addr} is actively WANTED by local jurisdiction. "
                    f"Deliver a cold, disapproving, stern warning reflecting Anonymous Access / restricted services and disdain for outlaws — "
                    f"make clear security turrets and patrols are tracking every move."
                )
            elif local_hostile:
                tone_directive = (
                    f"TONE (LAWFUL PORT — HOSTILE): {addr} has Hostile standing with {faction_name or 'this station'}. "
                    f"Sound icy, terse, and openly hostile — remind them they are not welcome here."
                )
            elif rep_tier in ("Allied", "Friendly") and has_ext_record:
                ext_desc = f"Notoriety {notoriety}" if notoriety >= 1 else ""
                if ext_bounties > 0:
                    fac_hint = f" with {', '.join(ext_factions[:2])}" if ext_factions else " in neighboring systems"
                    b_str = f"{ext_bounties:,} Cr in active bounties{fac_hint}"
                    ext_desc = f"{ext_desc} and {b_str}" if ext_desc else b_str
                tone_directive = (
                    f"TONE (LAWFUL PORT — RESPECTFUL BUT WATCHFUL): {addr} is a valued {rep_tier} partner with {faction_name or 'this station'}, "
                    f"HOWEVER their transponder shows an outside criminal record ({ext_desc}). Acknowledge that they remain in our good graces here, "
                    f"keep the tone professional and measured while noting clearly that station security will be monitoring their stay closely. "
                    f"CRITICAL: NEVER insult or demean an {rep_tier} Commander (do NOT call them a 'stain', 'scum', 'vermin', or similar slurs)."
                )
            elif has_ext_record:
                ext_desc = f"Notoriety {notoriety}" if notoriety >= 1 else f"{ext_bounties:,} Cr in outside bounties"
                tone_directive = (
                    f"TONE (LAWFUL PORT — SUSPICIOUS DISDAIN): {addr} is clean locally right now, but their transponder flags an outside criminal record ({ext_desc}). "
                    f"Sound clipped, skeptical, and faintly disdainful — warn them they are under close security surveillance."
                )
            elif local_fine:
                tone_directive = (
                    f"TONE (LAWFUL PORT — BUREAUCRATIC DISAPPROVAL): {addr} has an unpaid fine on file here. "
                    f"Mention the active fine tersely and advise settling it with the Administrative Contact."
                )
            elif rep_tier == "Allied":
                fac_str = faction_name or allegiance
                tone_directive = (
                    f"TONE (LAWFUL PORT — HONORED ALLY): {addr} is ALLIED with {fac_str}. "
                    f"Give a crisp, genuinely respectful welcome or send-off highlighting their valued ally status "
                    f"(e.g., priority docking turnaround/services on arrival, or honored escort clearance on departure)."
                )
            elif rep_tier == "Friendly":
                tone_directive = (
                    f"TONE (LAWFUL PORT — FRIENDLY): {addr} has Friendly standing with {faction_name or 'this station'}. "
                    f"Sound warm, professional, and appreciative of their business."
                )
            elif rep_tier == "Unfriendly":
                tone_directive = (
                    f"TONE (LAWFUL PORT — UNFRIENDLY): {addr} has Unfriendly standing here. "
                    f"Sound cool, curt, and strictly by-the-book."
                )
            else:
                alleg_flavor = (
                    "formal Imperial courtesy" if "empire" in allegiance.lower()
                    else ("crisp Federal corporate efficiency" if "federation" in allegiance.lower()
                          else ("pragmatic Alliance professionalism" if "alliance" in allegiance.lower()
                                else "grounded independent flight-control professionalism"))
                )
                tone_directive = f"TONE (LAWFUL PORT — NEUTRAL): Sound authentic using {alleg_flavor}."

        bgs_clause = ""
        if bgs_state and bgs_state.lower() not in ("none", ""):
            if bgs_state.lower() in ("lockdown", "war", "civil war", "civil unrest", "outbreak"):
                bgs_clause = f" Optional subtle backdrop: controlling faction is currently in {bgs_state}."
            elif bgs_state.lower() in ("boom", "investment") and not is_criminal and not local_wanted:
                bgs_clause = f" Optional subtle backdrop: local economy is in {bgs_state}."

        slot_rule = (
            ""
            if (facility_kind != "visiting_carrier" and station_has_mail_slot(station_type, station_name))
            else " This facility has exposed open exterior landing pads — NEVER mention a mail slot, mailslot, or enclosed docking corridor."
        )

        if is_depart:
            phase_rule = (
                "SITUATION: The ship just released docking clamps and LIFTED OFF THE PAD for departure. "
                "Deliver ONE crisp, natural 1-2 sentence departure clearance / farewell radio call. "
                "NEVER welcome them aboard, NEVER confirm touchdown, and NEVER tell them to proceed to a pad."
            )
        else:
            phase_rule = (
                "SITUATION: The ship has ALREADY TOUCHED DOWN and is locked/secured on the landing pad. "
                "Deliver ONE crisp, natural 1-2 sentence post-touchdown arrival radio call. "
                "CRITICAL: NEVER tell the pilot to proceed to a pad, head to a landing pad, enter the mail slot, "
                "follow an approach vector, or that they are cleared to land/dock — they are ALREADY landed on the pad!"
            )

        return (
            f"You are {fac_label} at '{station_name}'{owner_clause} ({allegiance}{gov_clause}). "
            f"Address the pilot explicitly as '{addr}'. "
            f"{phase_rule} {tone_directive}{bgs_clause}{slot_rule} "
            f"NEVER refer to pilots, ships, or visitors as 'NPC' or 'NPCs'. "
            f"Output ONLY the spoken ATC radio line."
        )

    # --- LLM + TTS Execution ---

    @staticmethod
    def _trim_to_complete_sentence(text: str, was_truncated: bool = False) -> str:
        """
        Ensures ambient radio lines never end mid-sentence if generation hit a token ceiling.
        Trims back to the last complete terminal punctuation boundary when truncated.
        """
        cleaned = str(text or "").strip().strip("\"' \n")
        if not cleaned:
            return ""
        ends_cleanly = bool(re.search(r'[.!?…]["\']?$', cleaned))
        if ends_cleanly and not was_truncated:
            return cleaned
        matches = list(re.finditer(r'[.!?…]["\']?(?=\s|$)', cleaned))
        if matches and matches[-1].end() >= 12:
            return cleaned[:matches[-1].end()].strip()
        return cleaned

    def _call_flash_lite(
        self,
        prompt: str,
        *,
        max_tokens: int = 220,
        temperature: float = 0.85,
        json_mode: bool = False,
        sub_feature: str = "radio_chatter",
    ) -> Tuple[Optional[str], bool]:
        if callable(self._llm_generator):
            try:
                return self._llm_generator(prompt, max_tokens), False
            except Exception as e:
                logger.debug("[AMBIENT_RADIO] Custom llm_generator error: %s", e)
                return None, False

        cli = None
        if self.engine is not None:
            cli = getattr(self.engine, "client", None) or getattr(self.engine, "genai_client", None)
        if cli is None and self.game_manager is not None:
            cli = getattr(self.game_manager, "vision_client", None)
        if cli is None:
            return None, False

        model_name = "gemini-3.1-flash-lite"
        try:
            if self.engine is not None and callable(getattr(self.engine, "config_getter", None)):
                cfg = self.engine.config_getter() or {}
                cand = str((cfg.get("api") or {}).get("ambient_radio_model") or "").strip()
                if cand and "2.5-flash" not in cand.lower() and "live" not in cand.lower():
                    model_name = cand
        except Exception:
            pass

        try:
            from google.genai import types as genai_types
            from core.api_telemetry import api_feature_context

            cfg_kwargs: Dict[str, Any] = {
                "temperature": temperature,
                "max_output_tokens": max_tokens,
            }
            if json_mode:
                cfg_kwargs["response_mime_type"] = "application/json"
            if hasattr(genai_types, "ThinkingConfig"):
                try:
                    cfg_kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_budget=0)
                except Exception:
                    pass

            with api_feature_context("elite_ambient_radio", sub_feature):
                resp = cli.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=genai_types.GenerateContentConfig(**cfg_kwargs),
                )
            text = (getattr(resp, "text", None) or "").strip()
            if not text:
                return None, False
            hit_max = False
            try:
                cands = getattr(resp, "candidates", None) or []
                if cands:
                    fin = str(getattr(cands[0], "finish_reason", "") or "").lower()
                    hit_max = "max_tokens" in fin
            except Exception:
                hit_max = False
            return text, hit_max
        except Exception as e:
            logger.warning("[AMBIENT_RADIO] LLM generation error (model=%s): %s", model_name, e)
            return None, False

    def _generate_radio_line(self, prompt: str, max_tokens: int = 220) -> Optional[str]:
        text, hit_max = self._call_flash_lite(
            prompt,
            max_tokens=max_tokens,
            temperature=0.85,
            json_mode=False,
            sub_feature="radio_chatter",
        )
        if not text:
            return None
        return self._trim_to_complete_sentence(text, was_truncated=hit_max) or None

    def _generate_pop_culture_cameo(self, prompt: str, max_tokens: int = 260) -> Optional[Dict[str, str]]:
        raw, _ = self._call_flash_lite(
            prompt,
            max_tokens=max_tokens,
            temperature=0.9,
            json_mode=True,
            sub_feature="pop_culture_cameo",
        )
        if not raw:
            return None
        return self.parse_pop_culture_cameo_response(raw)

    def _synthesize_pcm(self, text: str, voice_name: str, accent: str, pace: str = "natural") -> Optional[bytes]:
        if callable(self._tts_synthesizer):
            try:
                return self._tts_synthesizer(text, voice_name, accent, pace)
            except Exception as e:
                logger.warning("[AMBIENT_RADIO] Custom tts_synthesizer error: %s", e)
                return None

        eng = self.engine
        if eng is None or not hasattr(eng, "_synthesize_speech"):
            return None
        cli = getattr(eng, "client", None) or getattr(eng, "genai_client", None)
        if cli is None:
            return None

        import asyncio
        import inspect
        from core.api_telemetry import api_feature_context

        eco_fn = getattr(eng, "is_game_economy_mode_active", None)
        use_economy = bool(eco_fn()) if callable(eco_fn) else True
        tts_engine = "gemini-3.8-flash-lite-tts" if use_economy else "gemini_live"

        synth_kwargs: Dict[str, Any] = {
            "text": text,
            "tts_engine": tts_engine,
            "voice_name": voice_name,
            "client": cli,
            "voice_accent": accent,
            "voice_pace": pace,
        }
        try:
            sig = inspect.signature(eng._synthesize_speech)
            if "feature_tag" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                synth_kwargs["feature_tag"] = "elite_ambient_radio"
        except Exception:
            pass

        loop = getattr(eng, "_loop", None)
        try:
            with api_feature_context("elite_ambient_radio", "radio_tts"):
                coro = eng._synthesize_speech(**synth_kwargs)
                if loop is not None and loop.is_running():
                    fut = asyncio.run_coroutine_threadsafe(coro, loop)
                    return fut.result(timeout=15.0)
                return asyncio.run(coro)
        except Exception as e:
            logger.warning("[AMBIENT_RADIO] TTS synthesis error: %s", e)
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
        if hasattr(self.tts_manager, "is_ptt_or_user_active") and self.tts_manager.is_ptt_or_user_active():
            return False
        settings = self._get_settings(game_id)
        bandpass = bool(settings.get("bandpass_filter", True))
        pcm = self._synthesize_pcm(text, voice_name, accent, pace)
        if not pcm:
            return False
        resolved_label = (speaker_label or self.format_speaker_label(channel, sender)).strip()
        cur_sys = str(self._get_ctx(game_id).get("star_system") or "").strip()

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
            allow_queue_when_busy=True,
            star_system=cur_sys,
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
        ev_ts = str(raw_event.get("timestamp") or "").strip()
        ctx = self._get_ctx(game_id)

        snap_sys = str(state_snapshot.get("star_system") or "").strip() if isinstance(state_snapshot, dict) else ""
        if snap_sys:
            with self._lock:
                cur_ctx_sys = str(ctx.get("star_system") or "").strip()
                if not cur_ctx_sys:
                    ctx["star_system"] = snap_sys
                elif cur_ctx_sys.lower() != snap_sys.lower() and ev_low not in ("location", "fsdjump", "carrierjump"):
                    # Sync missed system transition from live telemetry snapshot and clear stale port context
                    ctx["star_system"] = snap_sys
                    ctx["station_name"] = ""
                    ctx["station_type"] = ""
                    ctx["market_id"] = None
                    ctx["at_station_instance"] = False
                    ctx["docked"] = False
                    ctx["live_bodies"] = {}
                    ctx["fss_body_count"] = None

        if isinstance(state_snapshot, dict):
            if state_snapshot.get("hull_health") is not None:
                ctx["hull_health"] = state_snapshot.get("hull_health")
            c_cnt = state_snapshot.get("cargo_count") if state_snapshot.get("cargo_count") is not None else state_snapshot.get("cargo_used")
            if c_cnt is not None:
                ctx["cargo_count"] = c_cnt
            if state_snapshot.get("cargo_items") is not None or state_snapshot.get("cargo_manifest") is not None:
                ctx["cargo_items"] = state_snapshot.get("cargo_items") if state_snapshot.get("cargo_items") is not None else state_snapshot.get("cargo_manifest")
            snap_cmdr = format_commander_name(state_snapshot.get("commander_name"))
            if snap_cmdr:
                ctx["commander_name"] = snap_cmdr
                self.traffic_buffer.remove_matching(
                    lambda e, _c=snap_cmdr: is_cmdr_or_player_crew_pilot(e.get("pilot_name"), commander_name=_c)
                )
            snap_legal = _pick_field(state_snapshot, "legal_state", "legal_status")
            if snap_legal:
                ctx["legal_state"] = snap_legal
            if state_snapshot.get("notoriety") is not None:
                try:
                    snap_noto = max(0, min(10, int(state_snapshot.get("notoriety") or 0)))
                    if snap_noto > 0 or not ctx.get("notoriety"):
                        ctx["notoriety"] = snap_noto
                except (TypeError, ValueError):
                    pass

        if ev_low in ("backpackchange", "collectitems"):
            is_reg = False
            if ev_low == "backpackchange":
                added = raw_event.get("Added") if isinstance(raw_event.get("Added"), list) else []
                for it in added:
                    if isinstance(it, dict):
                        nm = f"{it.get('Name') or ''} {it.get('Name_Localised') or ''}"
                    else:
                        nm = str(it or "")
                    if "powerregulator" in re.sub(r"[\s_]+", "", nm.lower()):
                        is_reg = True
                        break
            else:
                nm = f"{raw_event.get('Name') or ''} {raw_event.get('Name_Localised') or ''}"
                if "powerregulator" in re.sub(r"[\s_]+", "", nm.lower()):
                    is_reg = True
            on_foot_flag = bool(isinstance(state_snapshot, dict) and state_snapshot.get("on_foot"))
            if is_reg and (self._is_at_settlement_ctx(ctx) or on_foot_flag):
                with self._lock:
                    raid = ctx.setdefault("settlement_raid", _empty_settlement_raid())
                    if not raid.get("station_name"):
                        prev_d = ctx.get("last_docked_station") if isinstance(ctx.get("last_docked_station"), dict) else {}
                        raid["station_name"] = str(ctx.get("station_name") or prev_d.get("station_name") or "").strip()
                    raid["power_regulator_pulled"] = True
                return {"action": "settlement_raid_updated", "event": ev_low, "power_regulator_pulled": True}
            return None

        if ev_low in ("loadgame", "commander", "statistics", "commitcrime", "paybounties", "payfines", "died", "resurrect", "reputation"):
            if ev_low == "commitcrime":
                on_foot_flag = bool(isinstance(state_snapshot, dict) and state_snapshot.get("on_foot"))
                ctype = str(raw_event.get("CrimeType") or "").strip().lower()
                if self._is_at_settlement_ctx(ctx) or on_foot_flag:
                    with self._lock:
                        raid = ctx.setdefault("settlement_raid", _empty_settlement_raid())
                        if not raid.get("station_name"):
                            prev_d = ctx.get("last_docked_station") if isinstance(ctx.get("last_docked_station"), dict) else {}
                            raid["station_name"] = str(ctx.get("station_name") or prev_d.get("station_name") or "").strip()
                        if "onfoot_murder" in ctype or ("murder" in ctype and on_foot_flag):
                            raid["murders"] = int(raid.get("murders") or 0) + 1
                            raid["violent_crimes"] = int(raid.get("violent_crimes") or 0) + 1
                            victim = _pick_field(raw_event, "Victim")
                            if victim:
                                victims = raid.setdefault("victims", [])
                                if victim not in victims and len(victims) < 10:
                                    victims.append(victim)
                        elif any(tok in ctype for tok in ("onfoot_assault", "onfoot_damagingdefences", "onfoot_sabotage")):
                            raid["violent_crimes"] = int(raid.get("violent_crimes") or 0) + 1
            self._ingest_commander_crime_event(ctx, ev_low, raw_event)
            return {"action": "context_updated", "event": ev_low}

        if ev_low in ("shiptargeted", "shiptargetted", "target_scan"):
            cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
            cmdr_name = self._resolve_commander_name(game_id, ctx)
            entry = self.traffic_buffer.record_ship_targeted(
                raw_event,
                star_system=cur_sys,
                commander_name=cmdr_name,
            )
            if entry and entry.get("pilot_name"):
                self._register_entity(
                    entry["pilot_name"],
                    "ship",
                    star_system=cur_sys,
                    station_type=entry.get("ship_type") or "",
                    source_event=ev_low,
                    timestamp=ev_ts,
                )
            return {"action": "traffic_buffered", "entry": entry} if entry else None

        if ev_low == "receivetext":
            cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
            raw_msg = str(raw_event.get("Message") or "").strip().lower()
            if raw_msg.startswith(_STATION_RECEIVE_TEXT_PREFIXES):
                sender = _pick_field(raw_event, "From_Localised", "From")
                if sender:
                    etype = self._classify_structure_type("", sender, default="station")
                    self._register_entity(
                        sender,
                        etype,
                        star_system=cur_sys,
                        source_event="ReceiveText",
                        timestamp=ev_ts,
                    )
                    return {"action": "entity_registered", "entity_type": etype, "name": sender}
                return None
            cmdr_name = self._resolve_commander_name(game_id, ctx)
            entry = self.traffic_buffer.record_receive_text(
                raw_event,
                star_system=cur_sys,
                is_non_ship_fn=self.is_non_ship_entity,
                commander_name=cmdr_name,
            )
            return {"action": "traffic_buffered", "entry": entry} if entry else None

        if ev_low in ("location", "fsdjump", "carrierjump"):
            prev_sys = str(ctx.get("star_system") or "").strip()
            new_sys = _pick_field(raw_event, "StarSystem") or prev_sys or snap_sys
            sys_changed = bool(new_sys and prev_sys and new_sys.lower() != prev_sys.lower())
            ev_allegiance = _pick_field(raw_event, "SystemAllegiance")
            ev_government = _pick_field(raw_event, "SystemGovernment_Localised", "SystemGovernment")
            ev_economy = _pick_field(raw_event, "SystemEconomy_Localised", "SystemEconomy")
            ev_security = _pick_field(raw_event, "SystemSecurity_Localised", "SystemSecurity")
            ev_ctrl_fac_raw = raw_event.get("SystemFaction")
            ev_ctrl_fac = (
                str(ev_ctrl_fac_raw.get("Name") or "").strip()
                if isinstance(ev_ctrl_fac_raw, dict)
                else str(ev_ctrl_fac_raw or "").strip()
            )
            parsed_factions: List[Dict[str, Any]] = []
            if isinstance(raw_event.get("Factions"), list):
                for fac in raw_event["Factions"]:
                    if not isinstance(fac, dict):
                        continue
                    fname = str(fac.get("Name") or "").strip()
                    if not fname:
                        continue
                    f_state_raw = _pick_field(fac, "FactionState")
                    try:
                        my_rep = round(float(fac.get("MyReputation") or 0.0), 1) if fac.get("MyReputation") is not None else None
                    except (TypeError, ValueError):
                        my_rep = None
                    parsed_factions.append({
                        "name": fname,
                        "allegiance": str(fac.get("Allegiance") or "").strip(),
                        "government": _pick_field(fac, "Government_Localised", "Government"),
                        "faction_state": f_state_raw,
                        "my_reputation": my_rep,
                        "is_controlling": bool(ev_ctrl_fac and fname.lower() == ev_ctrl_fac.lower()),
                    })
            reset_sys_meta = (ev_low in ("fsdjump", "carrierjump") or sys_changed)
            with self._lock:
                if reset_sys_meta:
                    ctx["live_bodies"] = {}
                    ctx["fss_body_count"] = None
                ctx["star_system"] = new_sys
                if reset_sys_meta or "SystemAllegiance" in raw_event:
                    ctx["allegiance"] = ev_allegiance
                elif ev_allegiance:
                    ctx["allegiance"] = ev_allegiance
                if reset_sys_meta or "SystemGovernment_Localised" in raw_event or "SystemGovernment" in raw_event:
                    ctx["government"] = ev_government
                elif ev_government:
                    ctx["government"] = ev_government
                if reset_sys_meta or "SystemEconomy_Localised" in raw_event or "SystemEconomy" in raw_event:
                    ctx["economy"] = ev_economy
                elif ev_economy:
                    ctx["economy"] = ev_economy
                if reset_sys_meta or "SystemSecurity_Localised" in raw_event or "SystemSecurity" in raw_event:
                    ctx["security"] = ev_security
                elif ev_security:
                    ctx["security"] = ev_security
                if reset_sys_meta or "SystemFaction" in raw_event:
                    ctx["controlling_faction"] = ev_ctrl_fac
                elif ev_ctrl_fac:
                    ctx["controlling_faction"] = ev_ctrl_fac
                if "Factions" in raw_event:
                    ctx["system_factions"] = parsed_factions
                elif reset_sys_meta:
                    ctx["system_factions"] = []
                if "Docked" in raw_event:
                    ctx["docked"] = bool(raw_event.get("Docked"))
                if ev_low == "fsdjump":
                    ctx["docked"] = False
                    ctx["in_supercruise"] = True
                    ctx["at_station_instance"] = False
                    ctx["station_name"] = ""
                    ctx["station_type"] = ""
                    ctx["market_id"] = None
                    ctx["settlement_raid"] = _empty_settlement_raid()
                else:
                    st_name = _pick_field(raw_event, "StationName")
                    st_type = _pick_field(raw_event, "StationType")
                    if st_name:
                        ctx["station_name"] = st_name
                        ctx["station_type"] = st_type
                        ctx["market_id"] = raw_event.get("MarketID")
                        ctx["at_station_instance"] = True
                        ctx["in_supercruise"] = False
                        self._register_entity(
                            st_name,
                            self._classify_structure_type(st_type, st_name, default="station"),
                            star_system=new_sys,
                            station_type=st_type,
                            market_id=raw_event.get("MarketID"),
                            source_event=ev_low,
                            timestamp=ev_ts,
                        )
                    else:
                        ctx["station_name"] = ""
                        ctx["station_type"] = ""
                        ctx["market_id"] = None
                        ctx["at_station_instance"] = False
                        if not raw_event.get("Docked"):
                            ctx["docked"] = False
            if ev_low in ("fsdjump", "carrierjump"):
                self.traffic_buffer.clear()
                if new_sys and hasattr(self.tts_manager, "clear_stale_system_items"):
                    self.tts_manager.clear_stale_system_items(new_sys)
                if ev_low == "fsdjump" and self.tts_manager.is_ambient_playing():
                    self.tts_manager.preempt_ambient("system_jump", clear_queue=False)
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "carrierstats":
            c_name = _pick_field(raw_event, "Name")
            c_callsign = _pick_field(raw_event, "Callsign")
            c_mid = raw_event.get("CarrierID") if raw_event.get("CarrierID") is not None else raw_event.get("MarketID")
            cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
            for ident in (c_name, c_callsign):
                if ident:
                    self._register_entity(
                        ident,
                        "carrier",
                        star_system=cur_sys,
                        station_type="FleetCarrier",
                        market_id=c_mid,
                        source_event="CarrierStats",
                        timestamp=ev_ts,
                    )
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
                ctx["settlement_raid"] = _empty_settlement_raid()
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "undocked":
            standing = self.build_station_standing_context(
                game_id,
                raw_event=raw_event,
                state_snapshot=state_snapshot,
                for_departure=True,
            )
            st_name_undock = _pick_field(raw_event, "StationName") or standing.get("station_name", "")
            st_type_undock = _pick_field(raw_event, "StationType") or standing.get("station_type", "")
            mid_undock = raw_event.get("MarketID") if raw_event.get("MarketID") is not None else standing.get("market_id")
            with self._lock:
                raw_raid = ctx.get("settlement_raid") if isinstance(ctx.get("settlement_raid"), dict) else {}
                raid_snap = {
                    **raw_raid,
                    "station_name": str(raw_raid.get("station_name") or st_name_undock or "").strip(),
                    "victims": list(raw_raid.get("victims") or []),
                }
                ctx["settlement_raid"] = _empty_settlement_raid()
                ctx["docked"] = False
                ctx["in_supercruise"] = False
                ctx["at_station_instance"] = True
                ctx["station_wanted"] = False
                ctx["station_active_fine"] = False
                if st_name_undock:
                    last_map = ctx.setdefault("last_carrier_visit_ts", {})
                    last_map[st_name_undock.lower()] = time.time()

            carrier_kind = self.match_owned_carrier(prof, st_name_undock, mid_undock, st_type_undock)
            in_menu = bool(isinstance(state_snapshot, dict) and state_snapshot.get("in_menu_or_loading"))
            if (not carrier_kind) and is_settlement_compromised(raid_snap):
                with self._lock:
                    ctx["last_departure_raid"] = (time.monotonic(), raid_snap)
                crew_avail = self._is_chitchat_crew_available(game_id)
                if crew_avail and not in_menu:
                    if random.random() < 0.75:
                        self._record_event_chatter_routing(game_id, "undocked", "force_crew")
                        return {
                            "action": "undock_raided_settlement_routed_to_crew",
                            "phase": "undocked",
                            "settlement_compromised": True,
                            "raid": raid_snap,
                        }
                    self._record_event_chatter_routing(game_id, "undocked", "suppress")
                    return {
                        "action": "undock_raided_settlement_quiet",
                        "phase": "undocked",
                        "settlement_compromised": True,
                    }
                self._record_event_chatter_routing(game_id, "undocked", "suppress")
                return {
                    "action": "undock_raided_settlement_silent",
                    "phase": "undocked",
                    "settlement_compromised": True,
                }

            settings = self._get_settings(game_id)
            if settings.get("frequency", "off") != "off" and not in_menu:
                crew_avail = self._is_chitchat_crew_available(game_id)
                if carrier_kind:
                    if settings.get("carrier_enabled", True):
                        winner = roll_dock_speaker(
                            is_elevated=bool(standing.get("is_elevated_atc")),
                            station_available=True,
                            crew_available=crew_avail,
                        )
                        if winner == "station":
                            self._record_event_chatter_routing(game_id, "undocked", "suppress")
                            return self.trigger_carrier_departure(
                                game_id=game_id,
                                roster_kind=carrier_kind,
                                carrier_name=st_name_undock or (prof or {}).get(f"{carrier_kind}_identifier") or "Carrier",
                                dispatch_async=dispatch_async,
                            )
                        if winner == "crew":
                            self._record_event_chatter_routing(game_id, "undocked", "force_crew")
                            return {"action": "undock_routed_to_crew", "phase": "undocked", "elevated": bool(standing.get("is_elevated_atc"))}
                        if winner == "quiet":
                            self._record_event_chatter_routing(game_id, "undocked", "suppress")
                            return {"action": "undock_routed_quiet", "phase": "undocked", "elevated": bool(standing.get("is_elevated_atc"))}
                elif settings.get("station_enabled", True):
                    winner = roll_dock_speaker(
                        is_elevated=bool(standing.get("is_elevated_atc")),
                        station_available=True,
                        crew_available=crew_avail,
                    )
                    if winner == "station":
                        self._record_event_chatter_routing(game_id, "undocked", "suppress")
                        return self.trigger_station_transition_callout(
                            game_id=game_id,
                            phase="undocked",
                            standing=standing,
                            dispatch_async=dispatch_async,
                        )
                    if winner == "crew":
                        self._record_event_chatter_routing(game_id, "undocked", "force_crew")
                        return {"action": "undock_routed_to_crew", "phase": "undocked", "elevated": bool(standing.get("is_elevated_atc"))}
                    if winner == "quiet":
                        self._record_event_chatter_routing(game_id, "undocked", "suppress")
                        return {"action": "undock_routed_quiet", "phase": "undocked", "elevated": bool(standing.get("is_elevated_atc"))}
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "approachsettlement":
            st_name = _pick_field(raw_event, "Name", "StationName")
            cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
            with self._lock:
                cur_raid_name = str((ctx.get("settlement_raid") or {}).get("station_name") or "").strip().lower()
                if st_name and cur_raid_name != st_name.lower():
                    ctx["settlement_raid"] = _empty_settlement_raid(st_name)
                if st_name:
                    ctx["station_name"] = st_name
                ctx["station_type"] = "OnFootSettlement"
                if raw_event.get("MarketID") is not None:
                    ctx["market_id"] = raw_event.get("MarketID")
                ctx["at_station_instance"] = True
                ctx["in_supercruise"] = False
            if st_name:
                self._register_entity(
                    st_name,
                    "settlement",
                    star_system=cur_sys,
                    station_type="OnFootSettlement",
                    market_id=raw_event.get("MarketID"),
                    source_event="ApproachSettlement",
                    timestamp=ev_ts,
                )
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "fsssignaldiscovered":
            sig_name = _pick_field(raw_event, "SignalName_Localised", "SignalName")
            sig_type = _pick_field(raw_event, "SignalType")
            is_station = bool(raw_event.get("IsStation"))
            if sig_name and (is_station or any(tok in sig_type.lower() for tok in _STATION_SIGNAL_TYPES)):
                etype = self._classify_structure_type(sig_type, sig_name, default="station")
                cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
                self._register_entity(
                    sig_name,
                    etype,
                    star_system=cur_sys,
                    station_type=sig_type,
                    source_event="FSSSignalDiscovered",
                    timestamp=ev_ts,
                )
                return {"action": "entity_registered", "entity_type": etype, "name": sig_name}
            return None

        if ev_low == "dockingrequested":
            st_name = _pick_field(raw_event, "StationName")
            st_type = _pick_field(raw_event, "StationType")
            if st_name:
                etype = self._classify_structure_type(st_type, st_name, default="station")
                cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
                self._register_entity(
                    st_name,
                    etype,
                    star_system=cur_sys,
                    station_type=st_type,
                    market_id=raw_event.get("MarketID"),
                    source_event="DockingRequested",
                    timestamp=ev_ts,
                )
                return {"action": "entity_registered", "entity_type": etype, "name": st_name}
            return None

        if ev_low in ("supercruiseexit", "dockinggranted", "docked"):
            body_type = _pick_field(raw_event, "BodyType")
            raw_station_name = _pick_field(raw_event, "StationName") or (_pick_field(raw_event, "Body") if body_type.lower() == "station" else "")
            st_name = raw_station_name or _pick_field(raw_event, "Body") or ctx.get("station_name", "")
            st_type = _pick_field(raw_event, "StationType", "BodyType") or ctx.get("station_type", "")
            mid = raw_event.get("MarketID") if raw_event.get("MarketID") is not None else ctx.get("market_id")
            cur_sys = _pick_field(raw_event, "StarSystem") or str(ctx.get("star_system") or "").strip() or snap_sys
            ev_st_fac_raw = raw_event.get("StationFaction")
            ev_st_fac = (
                str(ev_st_fac_raw.get("Name") or "").strip()
                if isinstance(ev_st_fac_raw, dict)
                else str(ev_st_fac_raw or "").strip()
            )
            ev_st_alleg = _pick_field(raw_event, "StationAllegiance")
            ev_st_gov = _pick_field(raw_event, "StationGovernment_Localised", "StationGovernment")
            with self._lock:
                ctx["in_supercruise"] = False
                if ev_low == "docked":
                    ctx["docked"] = True
                    ctx["settlement_raid"] = _empty_settlement_raid(st_name)
                    ctx["station_faction"] = ev_st_fac
                    ctx["station_allegiance"] = ev_st_alleg
                    ctx["station_government"] = ev_st_gov
                    ctx["station_wanted"] = bool(raw_event.get("Wanted", False))
                    ctx["station_active_fine"] = bool(raw_event.get("ActiveFine", False))
                if st_name:
                    ctx["station_name"] = st_name
                if st_type:
                    ctx["station_type"] = st_type
                if mid is not None:
                    ctx["market_id"] = mid
                ctx["at_station_instance"] = self._is_settlement_or_station(st_type, st_name)
                if ev_low == "docked":
                    ctx["last_docked_station"] = {
                        "station_name": st_name,
                        "station_type": st_type,
                        "market_id": mid,
                        "star_system": cur_sys,
                        "station_faction": ev_st_fac,
                        "station_allegiance": ev_st_alleg,
                        "station_government": ev_st_gov,
                        "station_wanted": bool(raw_event.get("Wanted", False)),
                        "station_active_fine": bool(raw_event.get("ActiveFine", False)),
                        "security": ctx.get("security") or "",
                        "government": ctx.get("government") or "",
                        "allegiance": ctx.get("allegiance") or "",
                        "controlling_faction": ctx.get("controlling_faction") or "",
                    }

            if raw_station_name or (st_name and self._is_settlement_or_station(st_type, st_name)):
                self._register_entity(
                    raw_station_name or st_name,
                    self._classify_structure_type(st_type, raw_station_name or st_name, default="station"),
                    star_system=cur_sys,
                    station_type=st_type,
                    market_id=mid,
                    source_event=ev_low,
                    timestamp=ev_ts,
                )

            carrier_kind = self.match_owned_carrier(prof, st_name, mid, st_type)
            if carrier_kind:
                settings = self._get_settings(game_id)
                if settings.get("carrier_enabled", True):
                    res = self.trigger_carrier_welcome(
                        game_id=game_id,
                        roster_kind=carrier_kind,
                        carrier_name=st_name or prof.get(f"{carrier_kind}_identifier") or "Carrier",
                        dispatch_async=dispatch_async,
                    )
                    if ev_low == "docked":
                        self._record_event_chatter_routing(game_id, "docked", "suppress")
                    return res
            elif ev_low == "docked":
                settings = self._get_settings(game_id)
                in_menu = bool(isinstance(state_snapshot, dict) and state_snapshot.get("in_menu_or_loading"))
                if self._is_active_trade_route_dock_stop(raw_event, state_snapshot):
                    return {"action": "context_updated", "event": ev_low, "trade_route_yield": True}
                if settings.get("frequency", "off") != "off" and settings.get("station_enabled", True) and not in_menu:
                    standing = self.build_station_standing_context(
                        game_id,
                        raw_event=raw_event,
                        state_snapshot=state_snapshot,
                        for_departure=False,
                    )
                    crew_avail = self._is_chitchat_crew_available(game_id)
                    winner = roll_dock_speaker(
                        is_elevated=bool(standing.get("is_elevated_atc")),
                        station_available=True,
                        crew_available=crew_avail,
                    )
                    if winner == "station":
                        self._record_event_chatter_routing(game_id, "docked", "suppress")
                        return self.trigger_station_transition_callout(
                            game_id=game_id,
                            phase="docked",
                            standing=standing,
                            dispatch_async=dispatch_async,
                        )
                    if winner == "crew":
                        self._record_event_chatter_routing(game_id, "docked", "force_crew")
                        return {"action": "dock_routed_to_crew", "phase": "docked", "elevated": bool(standing.get("is_elevated_atc"))}
                    if winner == "quiet":
                        self._record_event_chatter_routing(game_id, "docked", "suppress")
                        return {"action": "dock_routed_quiet", "phase": "docked", "elevated": bool(standing.get("is_elevated_atc"))}
            return {"action": "context_updated", "event": ev_low}

        if ev_low == "fssdiscoveryscan":
            bc = raw_event.get("BodyCount")
            if isinstance(bc, int) and bc >= 0:
                with self._lock:
                    ctx["fss_body_count"] = bc
            return {"action": "body_intel_updated", "event": ev_low}

        if ev_low == "scan":
            bname = str(raw_event.get("BodyName") or "").strip()
            if not bname or "belt cluster" in bname.lower():
                return None
            ev_sys = str(raw_event.get("StarSystem") or "").strip()
            cur_sys = str(ctx.get("star_system") or "").strip()
            if ev_sys and cur_sys and ev_sys.lower() != cur_sys.lower():
                return None
            parents = raw_event.get("Parents")
            is_moon = (
                isinstance(parents, list)
                and bool(parents)
                and isinstance(parents[0], dict)
                and next(iter(parents[0].keys()), "").lower() == "planet"
            )
            kind = "star" if raw_event.get("StarType") else ("moon" if is_moon else "planet")
            subtype = str(raw_event.get("StarType") or raw_event.get("PlanetClass") or "").strip()
            tf_state = str(raw_event.get("TerraformState") or "").strip()
            has_rings = bool(raw_event.get("Rings"))
            landable = bool(raw_event.get("Landable", False))
            body_id = raw_event.get("BodyID")
            with self._lock:
                lb = ctx.setdefault("live_bodies", {})
                key = bname.lower()
                cur = dict(lb.get(key) or {})
                lb[key] = {
                    "name": bname,
                    "kind": kind,
                    "subtype": subtype or cur.get("subtype") or "",
                    "terraform_state": tf_state or cur.get("terraform_state") or "",
                    "landable": bool(cur.get("landable") or landable),
                    "has_rings": bool(cur.get("has_rings") or has_rings),
                    "body_id": body_id if body_id is not None else cur.get("body_id"),
                    "bio_signals": int(cur.get("bio_signals") or 0),
                    "geo_signals": int(cur.get("geo_signals") or 0),
                    "bio_species": list(cur.get("bio_species") or []),
                }
            return {"action": "body_intel_updated", "event": ev_low, "body": bname}

        if ev_low in ("fssbodysignals", "saasignalsfound"):
            bname = str(raw_event.get("BodyName") or "").strip()
            if not bname:
                return None
            bio_cnt = 0
            geo_cnt = 0
            for sig in (raw_event.get("Signals") or []):
                if not isinstance(sig, dict):
                    continue
                t = str(sig.get("Type") or "").lower()
                try:
                    cnt = int(sig.get("Count") or 0)
                except (TypeError, ValueError):
                    cnt = 0
                if "biological" in t:
                    bio_cnt = max(bio_cnt, cnt)
                elif "geological" in t:
                    geo_cnt = max(geo_cnt, cnt)
            genuses: List[str] = []
            for gen in (raw_event.get("Genuses") or []):
                raw_g = (gen.get("Name_Localised") or gen.get("Name")) if isinstance(gen, dict) else gen
                g_lbl = _humanize_signal_genus(raw_g)
                if g_lbl and g_lbl not in genuses:
                    genuses.append(g_lbl)
            with self._lock:
                lb = ctx.setdefault("live_bodies", {})
                key = bname.lower()
                cur = dict(lb.get(key) or {})
                merged_sp = list(cur.get("bio_species") or [])
                for g_lbl in genuses:
                    if g_lbl not in merged_sp:
                        merged_sp.append(g_lbl)
                lb[key] = {
                    "name": cur.get("name") or bname,
                    "kind": cur.get("kind") or "planet",
                    "subtype": cur.get("subtype") or "",
                    "terraform_state": cur.get("terraform_state") or "",
                    "landable": bool(cur.get("landable")),
                    "has_rings": bool(cur.get("has_rings")),
                    "body_id": cur.get("body_id") if cur.get("body_id") is not None else raw_event.get("BodyID"),
                    "bio_signals": max(int(cur.get("bio_signals") or 0), bio_cnt),
                    "geo_signals": max(int(cur.get("geo_signals") or 0), geo_cnt),
                    "bio_species": merged_sp,
                }
            return {"action": "body_intel_updated", "event": ev_low, "body": bname}

        if ev_low == "scanorganic":
            sp_lbl = _humanize_signal_genus(
                raw_event.get("Species_Localised") or raw_event.get("Genus_Localised") or raw_event.get("Genus")
            )
            bname = str(raw_event.get("BodyName") or "").strip()
            body_ref = raw_event.get("Body")
            with self._lock:
                lb = ctx.setdefault("live_bodies", {})
                key = bname.lower() if bname else ""
                if not key and body_ref is not None:
                    for k, rec in lb.items():
                        if isinstance(rec, dict) and rec.get("body_id") == body_ref:
                            key = k
                            bname = str(rec.get("name") or "")
                            break
                if key:
                    cur = dict(lb.get(key) or {})
                    merged_sp = list(cur.get("bio_species") or [])
                    if sp_lbl and sp_lbl not in merged_sp:
                        merged_sp.append(sp_lbl)
                    cur["name"] = cur.get("name") or bname
                    cur.setdefault("kind", "planet")
                    cur["bio_species"] = merged_sp
                    cur["bio_signals"] = max(int(cur.get("bio_signals") or 0), len(merged_sp), 1)
                    lb[key] = cur
            return {"action": "body_intel_updated", "event": ev_low}

        return None

    def _is_at_settlement_ctx(self, ctx: Dict[str, Any]) -> bool:
        if self._is_settlement_type(str(ctx.get("station_type") or ""), str(ctx.get("station_name") or "")):
            return True
        prev_d = ctx.get("last_docked_station")
        if isinstance(prev_d, dict) and ctx.get("at_station_instance"):
            return self._is_settlement_type(str(prev_d.get("station_type") or ""), str(prev_d.get("station_name") or ""))
        return False

    def get_departure_raid_grounding(
        self,
        game_id: str = "",
        state_snapshot: Optional[Dict[str, Any]] = None,
        max_age_sec: float = 30.0,
    ) -> str:
        """Returns ground-truth Crew departure context if the ship just left a raided/dark settlement."""
        now_m = time.monotonic()
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        sys_low = str(st.get("star_system") or "").strip().lower()
        with self._lock:
            candidates: List[Dict[str, Any]] = []
            if game_id and game_id in self._system_ctx:
                candidates.append(self._system_ctx[game_id])
            else:
                for cand in self._system_ctx.values():
                    if not isinstance(cand, dict):
                        continue
                    c_sys = str(cand.get("star_system") or "").strip().lower()
                    if not sys_low or not c_sys or c_sys == sys_low:
                        candidates.append(cand)
            for ctx in candidates:
                rec = ctx.get("last_departure_raid")
                if not isinstance(rec, tuple) or len(rec) != 2:
                    continue
                rec_ts, raid_snap = rec
                if (now_m - float(rec_ts or 0.0)) <= max_age_sec:
                    out = format_settlement_raid_grounding(raid_snap)
                    if out:
                        return out
        return ""

    def _record_event_chatter_routing(self, game_id: str, event_low: str, decision: str) -> None:
        with self._lock:
            self._event_chatter_routing[str(game_id)] = (
                str(event_low or "").strip().lower(),
                str(decision or "").strip().lower(),
                time.monotonic(),
            )

    def consume_event_chatter_routing(self, game_id: str, event_type: str) -> Optional[str]:
        """Pops and returns the pending routing decision ('suppress' / 'force_crew') if fresh (<=5s)."""
        ev_low = str(event_type or "").strip().lower()
        key = str(game_id or "")
        with self._lock:
            rec = self._event_chatter_routing.get(key)
            if not rec:
                return None
            rec_ev, rec_decision, rec_ts = rec
            if rec_ev != ev_low:
                return None
            self._event_chatter_routing.pop(key, None)
            if (time.monotonic() - rec_ts) > 5.0:
                return None
            return rec_decision if rec_decision in ("suppress", "force_crew") else None

    def _is_chitchat_crew_available(self, game_id: str) -> bool:
        gm = self.game_manager
        if gm is not None and hasattr(gm, "get_chitchat_settings"):
            try:
                cc = gm.get_chitchat_settings(game_id) or {}
                return str(cc.get("frequency") or "off").strip().lower() != "off"
            except Exception:
                return True
        return True

    def _is_active_trade_route_dock_stop(
        self,
        raw_event: Optional[Dict[str, Any]],
        state_snapshot: Optional[Dict[str, Any]],
    ) -> bool:
        plotter = getattr(self.game_manager, "ed_plotter", None) if self.game_manager else None
        if plotter is None or not hasattr(plotter, "get_snapshot"):
            return False
        try:
            snap = plotter.get_snapshot() or {}
        except Exception:
            return False
        active_rt = str(snap.get("active_route_type") or "").strip().lower()
        if active_rt not in ("cargo", "shadow"):
            return False
        route = (snap.get("routes") or {}).get(active_rt)
        hops = route.get("hops") if isinstance(route, dict) else None
        if not isinstance(hops, list) or not hops:
            return False
        ev = raw_event or {}
        st = state_snapshot or {}
        ev_sys = str(ev.get("StarSystem") or st.get("star_system") or "").strip().lower()
        ev_stn = str(ev.get("StationName") or st.get("station") or "").strip().lower()
        if not ev_sys:
            return False

        def _matches(hop: Any) -> bool:
            if not isinstance(hop, dict):
                return False
            h_sys = str(hop.get("system") or "").strip().lower()
            h_stn = str(hop.get("station") or "").strip().lower()
            return h_sys == ev_sys and (not h_stn or not ev_stn or h_stn == ev_stn)

        cur_idx = next((i for i, h in enumerate(hops) if isinstance(h, dict) and h.get("status") == "current"), None)
        if cur_idx is not None:
            return (cur_idx - 1 >= 0 and _matches(hops[cur_idx - 1])) or _matches(hops[cur_idx])
        return _matches(hops[-1])

    def _resolve_commander_name(self, game_id: str, ctx: Optional[Dict[str, Any]] = None) -> str:
        """Resolves the player's normalized Commander name from ctx, telemetry adapter, or profile."""
        if isinstance(ctx, dict):
            cmdr = format_commander_name(ctx.get("commander_name"))
            if cmdr:
                return cmdr
        cmdr = format_commander_name((self._get_ctx(game_id) or {}).get("commander_name"))
        if cmdr:
            return cmdr
        gm = self.game_manager
        if gm is not None:
            adapter = getattr(gm, "active_telemetry_adapter", None)
            if adapter is not None and hasattr(adapter, "get_state"):
                try:
                    cmdr = format_commander_name((adapter.get_state() or {}).get("commander_name"))
                    if cmdr:
                        return cmdr
                except Exception:
                    pass
            if hasattr(gm, "get_profile"):
                try:
                    prof = gm.get_profile(game_id) or {}
                    cmdr = format_commander_name(prof.get("commander_name"))
                    if cmdr:
                        return cmdr
                except Exception:
                    pass
        return ""

    def _ingest_commander_crime_event(self, ctx: Dict[str, Any], ev_low: str, raw_event: Dict[str, Any]) -> None:
        """Updates Commander Name, Notoriety, active bounties/fines ledger, and superpower rep."""
        with self._lock:
            if ev_low == "loadgame":
                cmdr = format_commander_name(raw_event.get("Commander"))
                if cmdr:
                    ctx["commander_name"] = cmdr
                    self.traffic_buffer.remove_matching(
                        lambda e, _c=cmdr: is_cmdr_or_player_crew_pilot(e.get("pilot_name"), commander_name=_c)
                    )
                return
            if ev_low == "commander":
                cmdr = format_commander_name(raw_event.get("Name"))
                if cmdr:
                    ctx["commander_name"] = cmdr
                    self.traffic_buffer.remove_matching(
                        lambda e, _c=cmdr: is_cmdr_or_player_crew_pilot(e.get("pilot_name"), commander_name=_c)
                    )
                return
            if ev_low == "statistics":
                crime = raw_event.get("Crime") if isinstance(raw_event.get("Crime"), dict) else {}
                if crime.get("Notoriety") is not None:
                    try:
                        ctx["notoriety"] = max(0, min(10, int(crime.get("Notoriety") or 0)))
                        ev_sec = _parse_iso_timestamp_sec(raw_event.get("timestamp"))
                        ctx["notoriety_updated_ts"] = ev_sec if ev_sec is not None else time.time()
                    except (TypeError, ValueError):
                        pass
                ts = str(raw_event.get("timestamp") or "").strip()
                if ts:
                    ctx["last_statistics_ts"] = ts
                return
            if ev_low == "commitcrime":
                bounties = ctx.setdefault("active_bounties_by_faction", {})
                fines = ctx.setdefault("active_fines_by_faction", {})
                fallback_fac = str(ctx.get("controlling_faction") or "").strip() or "Local Authority"
                jurisdictions = raw_event.get("Jurisdictions")
                any_confirmed = False

                if isinstance(jurisdictions, list) and jurisdictions:
                    # Elite Dangerous 4.5.x CommitCrime format with per-jurisdiction Confirmed flag
                    for jur in jurisdictions:
                        if not isinstance(jur, dict):
                            continue
                        if jur.get("Confirmed") is False:
                            continue
                        any_confirmed = True
                        fac = _pick_field(jur, "Name", "Faction") or fallback_fac
                        try:
                            b_val = int(jur.get("Bounty") or 0)
                        except (TypeError, ValueError):
                            b_val = 0
                        try:
                            f_val = int(jur.get("Fine") or 0)
                        except (TypeError, ValueError):
                            f_val = 0
                        if b_val > 0:
                            bounties[fac] = int(bounties.get(fac, 0)) + b_val
                        if f_val > 0:
                            fines[fac] = int(fines.get(fac, 0)) + f_val
                else:
                    # Legacy flat CommitCrime format
                    if raw_event.get("Confirmed") is False:
                        return
                    any_confirmed = True
                    fac = _pick_field(raw_event, "Faction") or fallback_fac
                    try:
                        b_val = int(raw_event.get("Bounty") or 0)
                    except (TypeError, ValueError):
                        b_val = 0
                    try:
                        f_val = int(raw_event.get("Fine") or 0)
                    except (TypeError, ValueError):
                        f_val = 0
                    if b_val > 0:
                        bounties[fac] = int(bounties.get(fac, 0)) + b_val
                    if f_val > 0:
                        fines[fac] = int(fines.get(fac, 0)) + f_val

                if any_confirmed:
                    ctype = str(raw_event.get("CrimeType") or "").strip().lower()
                    if "murder" in ctype:
                        cur_n = _compute_effective_notoriety(ctx)
                        ctx["notoriety"] = min(10, cur_n + 1)
                        ev_sec = _parse_iso_timestamp_sec(raw_event.get("timestamp"))
                        ctx["notoriety_updated_ts"] = ev_sec if ev_sec is not None else time.time()
                return
            if ev_low == "paybounties":
                bounties = ctx.setdefault("active_bounties_by_faction", {})
                ev_fac = _pick_field(raw_event, "Faction")
                if raw_event.get("AllFines") or raw_event.get("BrokerPercentage") is not None or not ev_fac:
                    bounties.clear()
                else:
                    fac_low = ev_fac.lower()
                    for k in [k for k in bounties if k.lower() == fac_low]:
                        bounties.pop(k, None)
                return
            if ev_low == "payfines":
                fines = ctx.setdefault("active_fines_by_faction", {})
                ev_fac = _pick_field(raw_event, "Faction")
                if raw_event.get("AllFines") or raw_event.get("BrokerPercentage") is not None or not ev_fac:
                    fines.clear()
                else:
                    fac_low = ev_fac.lower()
                    for k in [k for k in fines if k.lower() == fac_low]:
                        fines.pop(k, None)
                return
            if ev_low in ("died", "resurrect"):
                ctx["active_bounties_by_faction"] = {}
                ctx["active_fines_by_faction"] = {}
                return
            if ev_low == "reputation":
                rep_map = ctx.setdefault("superpower_reputation", {})
                for key in ("Federation", "Empire", "Alliance", "Independent"):
                    if raw_event.get(key) is not None:
                        try:
                            rep_map[key] = round(float(raw_event[key]), 1)
                        except (TypeError, ValueError):
                            pass

    def seed_commander_and_crime_state(self, game_id: str, journal_dir: Optional[str]) -> None:
        """
        Seeds Commander Name, Notoriety, active bounties/fines ledger, superpower rep,
        and latest system factions from the newest 3 `Journal.*.log` files without emitting audio.
        """
        if not game_id or not journal_dir:
            return
        expanded = os.path.expandvars(str(journal_dir).strip())
        if not expanded or not os.path.isdir(expanded):
            return
        seed_key = f"{game_id}:{os.path.abspath(expanded).lower()}"
        with self._lock:
            if seed_key in self._seeded_journal_dirs:
                return
            self._seeded_journal_dirs.add(seed_key)

        files = sorted(glob.glob(os.path.join(expanded, "Journal.*.log")), key=lambda p: os.path.basename(p))
        if not files:
            return
        ctx = self._get_ctx(game_id)
        persistent_events = frozenset({"loadgame", "commander", "reputation"})
        session_crime_events = frozenset({
            "statistics", "commitcrime", "paybounties", "payfines", "died", "resurrect",
        })
        recent_files = files[-3:]
        latest_file = recent_files[-1]
        for jf in recent_files:
            is_latest = (jf == latest_file)
            try:
                with open(jf, "r", encoding="utf-8", errors="replace") as fh:
                    for ln in fh:
                        s = ln.strip()
                        if not s:
                            continue
                        try:
                            ev = json.loads(s)
                        except Exception:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        ev_low = str(ev.get("event") or "").strip().lower()
                        if ev_low in persistent_events or (is_latest and ev_low in session_crime_events):
                            self._ingest_commander_crime_event(ctx, ev_low, ev)
                        elif ev_low in ("location", "fsdjump", "carrierjump"):
                            with self._lock:
                                sys_n = _pick_field(ev, "StarSystem")
                                if sys_n:
                                    ctx["star_system"] = sys_n
                                alleg = _pick_field(ev, "SystemAllegiance")
                                if alleg or "SystemAllegiance" in ev:
                                    ctx["allegiance"] = alleg
                                gov = _pick_field(ev, "SystemGovernment_Localised", "SystemGovernment")
                                if gov or "SystemGovernment_Localised" in ev or "SystemGovernment" in ev:
                                    ctx["government"] = gov
                                sec = _pick_field(ev, "SystemSecurity_Localised", "SystemSecurity")
                                if sec or "SystemSecurity_Localised" in ev or "SystemSecurity" in ev:
                                    ctx["security"] = sec
                                ctrl_raw = ev.get("SystemFaction")
                                ctrl_fac = (
                                    str(ctrl_raw.get("Name") or "").strip()
                                    if isinstance(ctrl_raw, dict)
                                    else str(ctrl_raw or "").strip()
                                )
                                if ctrl_fac or "SystemFaction" in ev:
                                    ctx["controlling_faction"] = ctrl_fac
                                if isinstance(ev.get("Factions"), list):
                                    parsed: List[Dict[str, Any]] = []
                                    for fac in ev["Factions"]:
                                        if not isinstance(fac, dict):
                                            continue
                                        fn = str(fac.get("Name") or "").strip()
                                        if not fn:
                                            continue
                                        try:
                                            mr = round(float(fac.get("MyReputation") or 0.0), 1) if fac.get("MyReputation") is not None else None
                                        except (TypeError, ValueError):
                                            mr = None
                                        parsed.append({
                                            "name": fn,
                                            "allegiance": str(fac.get("Allegiance") or "").strip(),
                                            "government": _pick_field(fac, "Government_Localised", "Government"),
                                            "faction_state": _pick_field(fac, "FactionState"),
                                            "my_reputation": mr,
                                            "is_controlling": bool(ctrl_fac and fn.lower() == ctrl_fac.lower()),
                                        })
                                    ctx["system_factions"] = parsed
            except Exception:
                continue

    def build_station_standing_context(
        self,
        game_id: str,
        raw_event: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
        *,
        for_departure: bool = False,
    ) -> Dict[str, Any]:
        """
        Resolves Commander Name, exact Station Faction reputation, local/external wanted
        status, Notoriety, Criminal vs. Lawful port tone, and elevated-ATC flag.
        """
        ev = raw_event if isinstance(raw_event, dict) else {}
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        prof = self.game_manager.get_profile(game_id) if hasattr(self.game_manager, "get_profile") else None

        with self._lock:
            ctx = self._get_ctx(game_id)
            prev_dock = dict(ctx.get("last_docked_station") or {}) if isinstance(ctx.get("last_docked_station"), dict) else {}
            cmdr = format_commander_name(st.get("commander_name") or ctx.get("commander_name") or "")
            legal_state = _pick_field(st, "legal_state", "legal_status") or str(ctx.get("legal_state") or "Clean")
            notoriety = _compute_effective_notoriety(ctx)
            if st.get("notoriety") is not None:
                try:
                    notoriety = max(notoriety, max(0, min(10, int(st.get("notoriety") or 0))))
                except (TypeError, ValueError):
                    pass
            bounties_map = {str(k): int(v) for k, v in (ctx.get("active_bounties_by_faction") or {}).items() if int(v or 0) > 0}
            fines_map = {str(k): int(v) for k, v in (ctx.get("active_fines_by_faction") or {}).items() if int(v or 0) > 0}
            super_rep = dict(ctx.get("superpower_reputation") or {})
            ctx_factions = [dict(f) for f in (ctx.get("system_factions") or []) if isinstance(f, dict)]
            sys_alleg = str(ctx.get("allegiance") or "").strip()
            sys_gov = str(ctx.get("government") or "").strip()
            sys_sec = str(ctx.get("security") or "").strip()
            sys_ctrl = str(ctx.get("controlling_faction") or "").strip()
            cur_sys = str(ctx.get("star_system") or "").strip()
            ctx_st_name = str(ctx.get("station_name") or "").strip()
            ctx_st_type = str(ctx.get("station_type") or "").strip()
            ctx_st_fac = str(ctx.get("station_faction") or "").strip()
            ctx_st_alleg = str(ctx.get("station_allegiance") or "").strip()
            ctx_st_gov = str(ctx.get("station_government") or "").strip()
            ctx_st_wanted = bool(ctx.get("station_wanted", False))
            ctx_st_fine = bool(ctx.get("station_active_fine", False))
            ctx_mid = ctx.get("market_id")

        src = prev_dock if (for_departure and prev_dock) else {}
        station_name = _pick_field(ev, "StationName") or str(src.get("station_name") or st.get("station") or ctx_st_name).strip()
        station_type = _pick_field(ev, "StationType") or str(src.get("station_type") or st.get("station_type") or ctx_st_type).strip()
        market_id = ev.get("MarketID") if ev.get("MarketID") is not None else (src.get("market_id") if src.get("market_id") is not None else ctx_mid)

        ev_fac_raw = ev.get("StationFaction")
        ev_fac = (
            str(ev_fac_raw.get("Name") or "").strip()
            if isinstance(ev_fac_raw, dict)
            else str(ev_fac_raw or "").strip()
        )
        station_faction = ev_fac or str(src.get("station_faction") or st.get("station_faction") or ctx_st_fac or sys_ctrl).strip()
        station_allegiance = _pick_field(ev, "StationAllegiance") or str(src.get("station_allegiance") or st.get("station_allegiance") or ctx_st_alleg or sys_alleg).strip()
        station_government = _pick_field(ev, "StationGovernment_Localised", "StationGovernment") or str(src.get("station_government") or st.get("station_government") or ctx_st_gov or sys_gov).strip()
        security = str(src.get("security") or st.get("system_security") or sys_sec).strip()

        # Prefer BGS tracker factions when available (freshest source), fallback to ctx_factions
        factions_list = ctx_factions
        if self.bgs_tracker is not None and hasattr(self.bgs_tracker, "get_state_snapshot"):
            try:
                bgs_snap = self.bgs_tracker.get_state_snapshot() or {}
                bgs_block = bgs_snap.get("bgs") if isinstance(bgs_snap, dict) else None
                bgs_facs = bgs_block.get("factions") if isinstance(bgs_block, dict) else None
                if isinstance(bgs_facs, list) and bgs_facs:
                    factions_list = bgs_facs
                if not station_faction and isinstance(bgs_block, dict) and bgs_block.get("controlling_faction"):
                    station_faction = str(bgs_block["controlling_faction"]).strip()
            except Exception:
                pass

        matched_fac: Optional[Dict[str, Any]] = None
        if station_faction:
            fac_low = station_faction.lower()
            for f in factions_list:
                if str(f.get("name") or "").strip().lower() == fac_low:
                    matched_fac = f
                    break
        if matched_fac is None and factions_list:
            for f in factions_list:
                if f.get("is_controlling"):
                    matched_fac = f
                    if not station_faction:
                        station_faction = str(f.get("name") or "").strip()
                    break

        rep_val: Optional[float] = None
        faction_state = ""
        if isinstance(matched_fac, dict):
            if matched_fac.get("my_reputation") is not None:
                try:
                    rep_val = float(matched_fac["my_reputation"])
                except (TypeError, ValueError):
                    rep_val = None
            faction_state = str(matched_fac.get("faction_state") or "").strip()
            if not station_allegiance and matched_fac.get("allegiance"):
                station_allegiance = str(matched_fac["allegiance"]).strip()
            if not station_government and matched_fac.get("government"):
                station_government = str(matched_fac["government"]).strip()

        if rep_val is None and station_allegiance:
            for sp_key in ("Federation", "Empire", "Alliance"):
                if sp_key.lower() == station_allegiance.lower() and sp_key in super_rep:
                    rep_val = float(super_rep[sp_key])
                    break

        reputation_tier = classify_reputation_tier(rep_val)
        legal_low = legal_state.strip().lower()

        station_fac_low = station_faction.lower()
        local_bounty_cr = sum(v for k, v in bounties_map.items() if station_fac_low and k.lower() == station_fac_low)
        local_fine_cr = sum(v for k, v in fines_map.items() if station_fac_low and k.lower() == station_fac_low)
        ext_bounty_items = [(k, v) for k, v in bounties_map.items() if not station_fac_low or k.lower() != station_fac_low]
        external_bounties_total = sum(v for _, v in ext_bounty_items)
        external_bounty_factions = [k for k, _ in ext_bounty_items]

        ev_wanted = bool(ev.get("Wanted", src.get("station_wanted", st.get("station_wanted", ctx_st_wanted))))
        ev_fine = bool(ev.get("ActiveFine", src.get("station_active_fine", st.get("station_active_fine", ctx_st_fine))))
        local_wanted = bool(ev_wanted or legal_low in ("wanted", "warrant") or local_bounty_cr > 0)
        local_hostile = bool(reputation_tier == "Hostile" or legal_low == "hostile")
        local_active_fine = bool(ev_fine or local_fine_cr > 0)
        has_external_criminal_record = bool(notoriety >= 1 or external_bounties_total > 0)

        owned_kind = self.match_owned_carrier(prof, station_name, market_id, station_type)
        if owned_kind:
            facility_kind = f"owned_{owned_kind}"
            is_crim = False
        elif "carrier" in station_type.lower() or _CARRIER_CALLSIGN_ONLY_RE.match(station_name):
            facility_kind = "visiting_carrier"
            is_crim = is_criminal_port(security, station_government, station_type)
        elif self._is_settlement_type(station_type, station_name):
            facility_kind = "settlement"
            is_crim = is_criminal_port(security, station_government, station_type)
        else:
            facility_kind = "station"
            is_crim = is_criminal_port(security, station_government, station_type)

        is_elevated_atc = bool(
            reputation_tier == "Allied"
            or local_hostile
            or local_wanted
            or has_external_criminal_record
        )

        return {
            "commander_name": cmdr,
            "star_system": str(ev.get("StarSystem") or src.get("star_system") or st.get("star_system") or cur_sys).strip(),
            "station_name": station_name,
            "station_type": station_type,
            "market_id": market_id,
            "facility_kind": facility_kind,
            "station_faction": station_faction,
            "controlling_faction": sys_ctrl,
            "station_allegiance": station_allegiance or sys_alleg,
            "allegiance": sys_alleg,
            "station_government": station_government or sys_gov,
            "government": sys_gov,
            "security": security,
            "faction_state": faction_state,
            "reputation_value": rep_val,
            "reputation_tier": reputation_tier,
            "legal_state": legal_state,
            "local_wanted": local_wanted,
            "local_hostile": local_hostile,
            "local_active_fine": local_active_fine,
            "notoriety": notoriety,
            "external_bounties_total": external_bounties_total,
            "external_bounty_factions": external_bounty_factions,
            "has_external_criminal_record": has_external_criminal_record,
            "is_criminal": is_crim,
            "is_elevated_atc": is_elevated_atc,
        }

    def trigger_station_transition_callout(
        self,
        game_id: str,
        phase: str,
        standing: Dict[str, Any],
        dispatch_async: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Delivers a radio-filtered Station / Settlement / Visiting Carrier ATC callout
        on `Docked` or `Undocked`, using Commander Name, Faction Reputation, and Crime status.
        """
        phase_low = str(phase or "docked").strip().lower()
        sender = str(standing.get("station_name") or "Flight Control").strip()
        station_type = str(standing.get("station_type") or "").strip()
        allegiance = str(standing.get("station_allegiance") or standing.get("allegiance") or "").strip()
        facility_kind = str(standing.get("facility_kind") or "station").strip().lower()
        emit_channel = (
            "visiting_carrier"
            if facility_kind == "visiting_carrier"
            else ("settlement" if facility_kind == "settlement" else "station")
        )
        speaker_label = self.format_speaker_label(emit_channel, sender, station_type=station_type)

        now_mono = time.monotonic()
        dedup_key = f"{game_id}:{phase_low}:{sender.lower()}"
        with self._lock:
            last_ts = self._last_station_transition_ts.get(dedup_key, 0.0)
            if (now_mono - last_ts) < 8.0:
                return None
            self._last_station_transition_ts[dedup_key] = now_mono

        prompt = self.build_station_transition_prompt(phase_low, standing)
        voice_name, accent = self.tts_manager.voice_selector.select_voice(sender, allegiance=allegiance)

        def _deliver() -> Dict[str, Any]:
            scope_fn = getattr(self.tts_manager, "ambient_generation_scope", None)
            with (scope_fn() if callable(scope_fn) else contextlib.nullcontext()):
                line = self._generate_radio_line(prompt, max_tokens=200)
                if line:
                    if phase_low == "docked":
                        line = sanitize_docked_callout(line)
                    st_type_san = "FleetCarrier" if facility_kind == "visiting_carrier" else station_type
                    line = sanitize_mail_slot_references(line, station_type=st_type_san, station_name=sender)
                    line = sanitize_npc_meta_terms(line)
                    line = sanitize_anarchy_terms(line)
                if not line:
                    return {"action": f"station_{phase_low}_skipped", "reason": "no_line"}
                spoken = self._speak_ambient(
                    game_id=game_id,
                    text=line,
                    voice_name=voice_name,
                    accent=accent,
                    sender=sender,
                    channel=emit_channel,
                    pace="natural",
                    speaker_label=speaker_label,
                )
            return {
                "action": f"station_{phase_low}_callout",
                "phase": phase_low,
                "sender": sender,
                "speaker_label": speaker_label,
                "channel": emit_channel,
                "voice": voice_name,
                "accent": accent,
                "standing": standing,
                "prompt": prompt,
                "line": line,
                "queued": spoken,
            }

        if dispatch_async:
            threading.Thread(target=_deliver, daemon=True, name="StationTransitionWorker").start()
            return {
                "action": f"station_{phase_low}_scheduled",
                "phase": phase_low,
                "sender": sender,
                "speaker_label": speaker_label,
                "channel": emit_channel,
                "standing": standing,
                "prompt": prompt,
            }
        return _deliver()

    def trigger_carrier_departure(
        self,
        game_id: str,
        roster_kind: str,
        carrier_name: str,
        dispatch_async: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Triggers a departure clearance/farewell from the user's owned Fleet or Squadron Carrier."""
        now_mono = time.monotonic()
        dedup_key = f"{game_id}:undocked:{carrier_name.lower()}"
        with self._lock:
            last_ts = self._last_station_transition_ts.get(dedup_key, 0.0)
            if (now_mono - last_ts) < 8.0:
                return None
            self._last_station_transition_ts[dedup_key] = now_mono
            ctx = self._get_ctx(game_id)
            cmdr_name = str(ctx.get("commander_name") or "").strip()
            telemetry_ctx = {
                "hull_health": ctx.get("hull_health"),
                "cargo_count": ctx.get("cargo_count"),
                "cargo_items": ctx.get("cargo_items"),
            }
        raw_callsign = self.game_manager.get_callsign(game_id) if hasattr(self.game_manager, "get_callsign") else ""
        speaker = self.select_carrier_speaker(game_id, roster_kind, telemetry_ctx=telemetry_ctx)
        speaker_label = self.format_speaker_label(roster_kind, speaker["name"])
        prompt = self.build_carrier_storytelling_prompt(
            roster_kind,
            speaker,
            carrier_name,
            telemetry_ctx,
            commander_name=cmdr_name,
            user_callsign=raw_callsign,
            is_departure=True,
        )

        def _deliver() -> Dict[str, Any]:
            scope_fn = getattr(self.tts_manager, "ambient_generation_scope", None)
            with (scope_fn() if callable(scope_fn) else contextlib.nullcontext()):
                line = self._generate_radio_line(prompt, max_tokens=220)
                if line:
                    line = sanitize_mail_slot_references(line, station_type="FleetCarrier", station_name=carrier_name)
                    line = sanitize_npc_meta_terms(line)
                    line = sanitize_anarchy_terms(line)
                if not line:
                    return {"action": "carrier_departure_skipped", "reason": "no_line"}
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
                "action": "carrier_departure",
                "roster_kind": roster_kind,
                "carrier_name": carrier_name,
                "speaker": speaker,
                "speaker_label": speaker_label,
                "prompt": prompt,
                "line": line,
                "queued": spoken,
            }

        if dispatch_async:
            threading.Thread(target=_deliver, daemon=True, name="CarrierDepartureWorker").start()
            return {
                "action": "carrier_departure_scheduled",
                "roster_kind": roster_kind,
                "speaker": speaker,
                "speaker_label": speaker_label,
                "prompt": prompt,
            }
        return _deliver()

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
            pad_num = self._pick_valid_pad("FleetCarrier", carrier_name, exclude_pad=self._last_chatter_pad)
            self._last_chatter_pad = pad_num
            cmdr_name = str(ctx.get("commander_name") or "").strip()
            telemetry_ctx = {
                "hull_health": ctx.get("hull_health"),
                "cargo_count": ctx.get("cargo_count"),
                "cargo_items": ctx.get("cargo_items"),
                "time_away_sec": time_away_sec,
                "pad_num": pad_num,
            }

        raw_callsign = self.game_manager.get_callsign(game_id) if hasattr(self.game_manager, "get_callsign") else ""
        speaker = self.select_carrier_speaker(game_id, roster_kind, telemetry_ctx=telemetry_ctx)
        speaker_label = self.format_speaker_label(roster_kind, speaker["name"])
        prompt = self.build_carrier_storytelling_prompt(
            roster_kind,
            speaker,
            carrier_name,
            telemetry_ctx,
            commander_name=cmdr_name,
            user_callsign=raw_callsign,
        )

        def _deliver() -> Dict[str, Any]:
            scope_fn = getattr(self.tts_manager, "ambient_generation_scope", None)
            with (scope_fn() if callable(scope_fn) else contextlib.nullcontext()):
                line = self._generate_radio_line(prompt, max_tokens=300)
                if line:
                    line = sanitize_mail_slot_references(line, station_type="FleetCarrier", station_name=carrier_name)
                    line = sanitize_npc_meta_terms(line)
                    line = sanitize_anarchy_terms(line)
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
        if (
            self.tts_manager.is_ambient_playing()
            or self.tts_manager.queued_ambient_count() >= self.tts_manager.max_ambient_queue
            or (hasattr(self.tts_manager, "is_ptt_or_user_active") and self.tts_manager.is_ptt_or_user_active())
        ):
            return None

        ctx = dict(self._get_ctx(game_id))
        cmdr_name = self._resolve_commander_name(game_id, ctx)
        if cmdr_name:
            ctx["commander_name"] = cmdr_name
        docked_or_station = bool(ctx.get("docked") or ctx.get("at_station_instance"))
        allegiance = ctx.get("allegiance") or ""

        mode = None
        if docked_or_station and settings.get("station_enabled", True):
            mode = "station"
        elif not ctx.get("docked") and settings.get("npc_enabled", True):
            mode = "npc"
        else:
            return None

        cameo_prompt = ""
        try_pop_culture_cameo = False
        if mode == "station":
            if is_settlement_compromised(ctx.get("settlement_raid")):
                return None
            prof = self.game_manager.get_profile(game_id) if hasattr(self.game_manager, "get_profile") else None
            carrier_kind = self.match_owned_carrier(
                prof,
                station_name=ctx.get("station_name") or "",
                market_id=ctx.get("market_id"),
                station_type=ctx.get("station_type") or "",
            )
            if carrier_kind and settings.get("carrier_enabled", True):
                with self._lock:
                    pad_num = self._pick_valid_pad("FleetCarrier", ctx.get("station_name") or "", exclude_pad=self._last_chatter_pad)
                    self._last_chatter_pad = pad_num
                telem_ctx = {
                    "hull_health": ctx.get("hull_health"),
                    "cargo_count": ctx.get("cargo_count"),
                    "cargo_items": ctx.get("cargo_items"),
                    "pad_num": pad_num,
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
                station_type_hint = ctx.get("station_type") or ""
                with self._lock:
                    pad_num = self._pick_valid_pad(station_type_hint, sender, exclude_pad=self._last_chatter_pad)
                    self._last_chatter_pad = pad_num
                ctx["pad_num"] = pad_num
                prompt = self.build_station_chatter_prompt(ctx)
                voice_name, accent = self.tts_manager.voice_selector.select_voice(sender, allegiance=allegiance)
                pace = "natural"
                emit_channel = "settlement" if self._is_settlement_type(station_type_hint, sender) else "station"
        else:
            ctx["known_facilities"] = self._get_established_system_facilities(
                ctx.get("star_system") or "",
                ctx=ctx,
            )
            ctx["foreign_facilities"] = self._get_foreign_system_facilities(
                ctx.get("star_system") or "",
                known_facilities=ctx.get("known_facilities") or [],
            )
            ctx["system_bodies"] = self._get_established_system_bodies(
                ctx.get("star_system") or "",
                ctx=ctx,
            )
            now_ts = time.time()
            with self._lock:
                cameo_cd_ok = (now_ts - self._last_pop_culture_cameo_ts) >= self._pop_culture_cameo_cooldown_sec
                recent_cameos = list(self._recent_pop_culture_cameos)
            try_pop_culture_cameo = (
                self._is_pop_culture_enabled(game_id)
                and cameo_cd_ok
                and (random.random() < self._pop_culture_cameo_prob)
            )
            if try_pop_culture_cameo:
                cameo_prompt = self.build_pop_culture_cameo_prompt(ctx, recent_cameos=recent_cameos)
            vessel = self.traffic_buffer.pick_vessel(
                star_system=ctx.get("star_system") or "",
                exclude_fn=lambda name, _c=cmdr_name: (
                    self.is_non_ship_entity(name)
                    or is_cmdr_or_player_crew_pilot(name, commander_name=_c)
                ),
            )
            if vessel is None:
                with self._lock:
                    recent_roles = list(self._recent_synth_roles)
                vessel = self.synthesize_local_ship(ctx, recent_roles=recent_roles)
                if vessel.get("role"):
                    with self._lock:
                        self._recent_synth_roles.append(str(vessel["role"]))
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
            nonlocal sender, voice_name, accent, speaker_label
            scope_fn = getattr(self.tts_manager, "ambient_generation_scope", None)
            tok_cap = 300 if emit_channel in ("fleet_carrier", "squadron_carrier") else 220
            used_prompt = prompt
            cameo_meta: Optional[Dict[str, str]] = None
            with (scope_fn() if callable(scope_fn) else contextlib.nullcontext()):
                line: Optional[str] = None
                if try_pop_culture_cameo and cameo_prompt:
                    cameo_meta = self._generate_pop_culture_cameo(cameo_prompt, max_tokens=260)
                    if cameo_meta and cmdr_name and (
                        contains_commander_name(cameo_meta.get("speaker_name"), cmdr_name)
                        or contains_commander_name(cameo_meta.get("line"), cmdr_name)
                    ):
                        cameo_meta = None
                    if cameo_meta:
                        line = cameo_meta["line"]
                        used_prompt = cameo_prompt
                        sender = cameo_meta["speaker_name"]
                        speaker_label = sender
                if line is None:
                    cameo_meta = None
                    used_prompt = prompt
                    line = self._generate_radio_line(prompt, max_tokens=tok_cap)
                if line:
                    st_type_for_line = (
                        "FleetCarrier"
                        if emit_channel in ("fleet_carrier", "squadron_carrier")
                        else (station_type_hint or ctx.get("station_type") or "")
                    )
                    line = sanitize_mail_slot_references(
                        line,
                        station_type=st_type_for_line,
                        station_name=ctx.get("station_name") or "",
                    )
                    line = sanitize_npc_meta_terms(line)
                    line = sanitize_anarchy_terms(line)
                if mode == "npc" and line:
                    if cmdr_name and (
                        contains_commander_name(line, cmdr_name)
                        or contains_commander_name(sender, cmdr_name)
                    ):
                        return {"action": "npc_skipped", "reason": "commander_name_leak"}
                    line = self._filter_hallucinated_facilities(
                        line,
                        ctx.get("known_facilities") or [],
                        star_system=ctx.get("star_system") or "",
                        foreign_facilities=ctx.get("foreign_facilities") or [],
                    ) or ""
                    if not line:
                        return {"action": "npc_skipped", "reason": "hallucinated_facility"}
                    if isinstance(ctx.get("system_bodies"), dict):
                        line = self._filter_hallucinated_system_bodies(
                            line,
                            ctx["system_bodies"],
                            star_system=ctx.get("star_system") or "",
                        ) or ""
                        if not line:
                            return {"action": "npc_skipped", "reason": "hallucinated_body_intel"}
                if not line:
                    return {"action": f"{mode}_skipped", "reason": "no_line"}
                if cameo_meta is not None:
                    with self._lock:
                        self._last_pop_culture_cameo_ts = time.time()
                        self._recent_pop_culture_cameos.append(cameo_meta["speaker_name"])
                    pref_acc = cameo_meta["accent"] if cameo_meta["accent"] != "default" else None
                    try:
                        voice_name, accent = self.tts_manager.voice_selector.select_voice(
                            cameo_meta["speaker_name"],
                            allegiance=allegiance,
                            gender=cameo_meta["gender"],
                            preferred_accent=pref_acc,
                        )
                    except TypeError:
                        voice_name, accent = self.tts_manager.voice_selector.select_voice(
                            cameo_meta["speaker_name"],
                            allegiance=allegiance,
                        )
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
            out_res: Dict[str, Any] = {
                "action": f"{mode}_chatter",
                "sender": sender,
                "speaker_label": speaker_label,
                "channel": emit_channel,
                "voice": voice_name,
                "accent": accent,
                "prompt": used_prompt,
                "line": line,
                "queued": queued,
            }
            if cameo_meta is not None:
                out_res["pop_culture_cameo"] = True
                out_res["cameo_gender"] = cameo_meta["gender"]
            return out_res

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
