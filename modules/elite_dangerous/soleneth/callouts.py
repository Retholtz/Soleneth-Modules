"""
Elite Dangerous Crew-Routed Callout Engines:
1. Exobiology Tracker & Science Officer Commentary (`exobiology`)
2. FSS High-Value Body & Bio Predictor (`fss_bio_predictor`)
3. Mining Prospector Callouts (`mining_prospector`)

All Elite-specific math, species payout rules, genus genetic diversity distances,
and ore allowlists live strictly inside `assets/game_modules/elite_dangerous/`.
"""

from __future__ import annotations

import asyncio
import collections
import math
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from core.logger import get_logger

logger = get_logger("EliteCallouts")

DEFAULT_BODY_RADIUS_M = 1_000_000.0
EARTH_GRAVITY_MS2 = 9.80665
MIN_HIGH_VALUE_BIO_CR = 7_000_000
MIN_PROSPECTOR_ORE_PCT = 15.0

CALLOUT_TOGGLES: List[Dict[str, Any]] = [
    {
        "key": "exobiology",
        "label": "Exobiology (Distance & Commentary)",
        "icon": "🧬",
        "default": True,
        "description": "Tracks Odyssey biological sample genetic diversity distances and delivers Science Officer analysis commentary.",
    },
    {
        "key": "fss_bio_predictor",
        "label": "FSS High-Value & Bio Predictor",
        "icon": "🔭",
        "default": True,
        "description": "Flags Earth-Like, Ammonia, Water, and Terraformable HMC worlds plus high-payout (>=7M Cr) bio predictions.",
    },
    {
        "key": "mining_prospector",
        "label": "Mining Prospector Callouts",
        "icon": "⛏️",
        "default": True,
        "description": "Alerts on core motherlodes, high-percentage valuable ores (>=15%), and depleted asteroids.",
    },
    {
        "key": "bgs_powerplay",
        "label": "BGS & Powerplay Alerts",
        "icon": "⚔️",
        "default": False,
        "description": "Routes Tactical/First Officer alerts on entering hostile rival Powerplay space, active system wars/civil wars, and debounced merit gains.",
    },
]

GENUS_MIN_DISTANCES_M: Dict[str, float] = {
    "bacterium": 500.0,
    "stratum": 500.0,
    "tussock": 200.0,
    "cactoida": 300.0,
    "osseus": 800.0,
    "fonticulua": 500.0,
    "frutexa": 150.0,
    "aleoida": 150.0,
    "concha": 150.0,
    "tubus": 800.0,
    "clypeus": 150.0,
    "electricae": 1000.0,
    "fungoida": 300.0,
    "recepta": 150.0,
    "fumerola": 100.0,
    "anemone": 100.0,
    "brain tree": 100.0,
    "braintree": 100.0,
}

SPECIES_BASE_VALUES_CR: Dict[str, int] = {
    # Aleoida
    "aleoida arcus": 7_252_500,
    "aleoida coronamus": 6_284_600,
    "aleoida gravis": 12_934_900,
    "aleoida laminiae": 3_385_200,
    "aleoida spica": 3_385_200,
    # Bacterium
    "bacterium acies": 1_000_000,
    "bacterium alcyoneum": 1_658_500,
    "bacterium aurasus": 1_000_000,
    "bacterium bullaris": 1_152_500,
    "bacterium cerbrus": 1_689_800,
    "bacterium cerulean": 1_689_800,
    "bacterium informem": 8_418_000,
    "bacterium nebulus": 5_289_900,
    "bacterium omentum": 4_638_900,
    "bacterium scopulum": 4_934_500,
    "bacterium tela": 1_949_000,
    "bacterium verrata": 3_897_000,
    "bacterium vesicula": 1_000_000,
    "bacterium volu": 7_774_700,
    # Cactoida
    "cactoida cortexum": 3_667_600,
    "cactoida lapis": 2_483_600,
    "cactoida peperatis": 2_483_600,
    "cactoida pullulanta": 3_667_600,
    "cactoida vermis": 16_202_800,
    # Clypeus
    "clypeus lacrimam": 8_418_000,
    "clypeus margaritus": 11_873_200,
    "clypeus speculumi": 16_202_800,
    # Concha
    "concha aureolas": 7_774_700,
    "concha biconcavis": 19_010_800,
    "concha labiata": 2_352_400,
    "concha renibus": 4_572_400,
    # Electricae
    "electricae pluma": 6_284_600,
    "electricae radialem": 6_284_600,
    # Fonticulua
    "fonticulua campestris": 1_000_000,
    "fonticulua digitos": 1_804_100,
    "fonticulua fluctus": 20_000_000,
    "fonticulua lapida": 3_111_000,
    "fonticulua segmentatus": 19_010_800,
    "fonticulua upupam": 5_727_600,
    # Frutexa
    "frutexa acus": 7_774_700,
    "frutexa collum": 1_639_800,
    "frutexa fera": 1_632_500,
    "frutexa flabellum": 1_808_900,
    "frutexa flammasis": 10_326_000,
    "frutexa metallicum": 1_632_500,
    "frutexa sfloris": 1_632_500,
    # Fumerola
    "fumerola aquatis": 6_284_600,
    "fumerola carbosis": 6_284_600,
    "fumerola extremus": 16_202_800,
    "fumerola nitris": 7_500_900,
    # Fungoida
    "fungoida bullarum": 3_703_200,
    "fungoida gelata": 3_330_300,
    "fungoida setisis": 1_670_100,
    "fungoida stabitis": 2_680_300,
    # Osseus
    "osseus cornibus": 1_483_000,
    "osseus discus": 12_934_900,
    "osseus fractus": 4_027_800,
    "osseus pellebantus": 9_739_000,
    "osseus pumice": 3_156_300,
    "osseus spiralis": 2_404_700,
    # Recepta
    "recepta conditivus": 14_313_700,
    "recepta deltahedronix": 16_202_800,
    "recepta umbrix": 12_934_900,
    # Stratum
    "stratum araneamus": 2_448_900,
    "stratum cucumisis": 16_202_800,
    "stratum excisus": 2_448_900,
    "stratum frigus": 2_637_500,
    "stratum laminamus": 2_788_300,
    "stratum limaxus": 1_362_000,
    "stratum paleas": 1_362_000,
    "stratum tectonicas": 19_010_800,
    # Tubus
    "tubus cavas": 11_873_200,
    "tubus compagibus": 7_774_700,
    "tubus concolor": 2_637_500,
    "tubus rosarium": 2_637_500,
    "tubus sororibus": 5_727_600,
    # Tussock
    "tussock albata": 3_252_500,
    "tussock capillum": 7_025_800,
    "tussock caputus": 3_472_400,
    "tussock catena": 1_766_600,
    "tussock cultro": 1_766_600,
    "tussock divisia": 1_766_600,
    "tussock ignis": 1_849_000,
    "tussock pennata": 5_853_800,
    "tussock pennatis": 1_000_000,
    "tussock propagito": 1_000_000,
    "tussock serrati": 4_447_100,
    "tussock stigmasis": 19_010_800,
    "tussock triticum": 7_774_700,
    "tussock ventusa": 3_227_700,
    "tussock virgam": 14_313_700,
}

GENUS_FALLBACK_VALUES_CR: Dict[str, int] = {
    "bacterium": 1_000_000,
    "stratum": 2_637_500,
    "tussock": 2_800_000,
    "cactoida": 3_400_000,
    "osseus": 2_500_000,
    "fonticulua": 1_900_000,
    "frutexa": 2_800_000,
    "aleoida": 3_300_000,
    "concha": 3_900_000,
    "tubus": 2_400_000,
    "clypeus": 8_418_000,
    "electricae": 6_284_600,
    "fungoida": 2_400_000,
    "recepta": 8_500_000,
    "fumerola": 7_500_000,
}

HIGH_VALUE_ORES: Dict[str, str] = {
    "platinum": "Platinum",
    "painite": "Painite",
    "osmium": "Osmium",
    "low temperature diamonds": "Low Temperature Diamonds",
    "lowtemperaturediamond": "Low Temperature Diamonds",
    "lowtemperaturediamonds": "Low Temperature Diamonds",
    "void opals": "Void Opals",
    "voidopal": "Void Opals",
    "voidopals": "Void Opals",
    "opal": "Void Opals",
    "alexandrite": "Alexandrite",
    "benitoite": "Benitoite",
    "grandidierite": "Grandidierite",
    "monazite": "Monazite",
    "musgravite": "Musgravite",
    "rhodplumsite": "Rhodplumsite",
    "serendibite": "Serendibite",
    "tritium": "Tritium",
}

_DOCKING_DENIED_REASONS: Dict[str, str] = {
    "nospace": "no landing pads are available right now",
    "toofar": "we're outside the 7.5 kilometer request range",
    "distance": "we're outside the 7.5 kilometer request range",
    "activefighter": "our fighter is still deployed",
    "offences": "traffic control flagged active offences or a bounty",
    "hostile": "the station is hostile",
    "jumpinprogress": "a carrier jump is in progress",
    "restrictedaccess": "docking access is restricted",
    "noreason": "",
    "unknown": "",
    "": "",
}


def _clean_token(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.startswith("$") and ";" in s:
        s = s.split(";", 1)[-1].strip()
    return s


def _normalize_key(raw: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(raw or "").strip().lower()).strip()


def _normalize_compact(raw: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(raw or "").strip().lower())


def format_credits(amount: int) -> str:
    val = max(0, int(amount or 0))
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M Cr"
    if val >= 1_000:
        return f"{val / 1_000:.0f}K Cr"
    return f"{val} Cr"


def get_genus_min_distance(genus: str, species: str = "") -> float:
    """Returns the Odyssey minimum genetic diversity distance in meters for a genus/species."""
    blob = f"{_normalize_key(genus)} {_normalize_key(species)}".strip()
    for key, dist in GENUS_MIN_DISTANCES_M.items():
        if key in blob:
            return float(dist)
    return 500.0


def estimate_species_value(species: str, genus: str = "") -> int:
    """Returns estimated Vista Genomics base payout in credits."""
    sp_norm = _normalize_key(species)
    if sp_norm in SPECIES_BASE_VALUES_CR:
        return SPECIES_BASE_VALUES_CR[sp_norm]
    for sp_key, val in SPECIES_BASE_VALUES_CR.items():
        if sp_key and sp_key in sp_norm:
            return val
    gen_norm = _normalize_key(genus) or (sp_norm.split(" ", 1)[0] if sp_norm else "")
    for g_key, val in GENUS_FALLBACK_VALUES_CR.items():
        if g_key in gen_norm:
            return val
    return 1_000_000


def haversine_distance_m(
    lat1_deg: float,
    lon1_deg: float,
    lat2_deg: float,
    lon2_deg: float,
    radius_m: Optional[float] = None,
) -> float:
    """
    Computes spherical great-circle surface distance in meters between two
    (latitude, longitude) degree coordinate pairs on a body of radius `radius_m`.
    """
    r = float(radius_m) if (radius_m is not None and float(radius_m) > 0.0) else DEFAULT_BODY_RADIUS_M
    phi1 = math.radians(float(lat1_deg))
    phi2 = math.radians(float(lat2_deg))
    dphi = math.radians(float(lat2_deg) - float(lat1_deg))
    dlambda = math.radians(float(lon2_deg) - float(lon1_deg))
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(dlambda / 2.0) ** 2)
    )
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return r * c


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def predict_high_value_bio(
    body_data: Dict[str, Any],
    reported_genuses: Optional[List[str]] = None,
    min_value_cr: int = MIN_HIGH_VALUE_BIO_CR,
) -> List[Dict[str, Any]]:
    """
    Predicts high-payout Odyssey biological species candidates from FSS/DSS body scan telemetry.
    Returns candidate dicts sorted by base payout descending, filtered to >= `min_value_cr`.
    """
    if not isinstance(body_data, dict):
        return []

    planet_cls = _normalize_key(body_data.get("PlanetClass"))
    atmo = _normalize_key(body_data.get("AtmosphereType") or body_data.get("Atmosphere"))
    if "carbondioxide" in atmo:
        atmo = atmo.replace("carbondioxide", "carbon dioxide")
    if "sulphurdioxide" in atmo:
        atmo = atmo.replace("sulphurdioxide", "sulphur dioxide")
    volcanism = _normalize_key(body_data.get("Volcanism"))
    temp_k = _safe_float(body_data.get("SurfaceTemperature"))
    raw_grav = _safe_float(body_data.get("SurfaceGravity"))
    grav_g = (raw_grav / EARTH_GRAVITY_MS2) if raw_grav is not None else None

    is_hmc = "high metal content" in planet_cls or planet_cls == "hmc"
    is_rocky = "rocky" in planet_cls
    is_icy = "icy" in planet_cls
    has_atmo = bool(atmo and atmo not in ("none", "no atmosphere"))

    genuses_norm = {_normalize_key(g) for g in (reported_genuses or []) if str(g or "").strip()}

    def _genus_allowed(genus_name: str) -> bool:
        if not genuses_norm:
            return True
        g_low = genus_name.lower()
        if g_low == "frutexa" and any("shrub" in g for g in genuses_norm):
            return True
        return any(g_low in g for g in genuses_norm)

    candidates: List[Dict[str, Any]] = []

    # 1. Stratum Tectonicas (~19.0M Cr): HMC, thin atmosphere, SurfaceTemp >= 165 K
    if _genus_allowed("stratum") and is_hmc and has_atmo and (temp_k is None or temp_k >= 165.0):
        candidates.append({
            "species": "Stratum Tectonicas",
            "genus": "Stratum",
            "value": SPECIES_BASE_VALUES_CR["stratum tectonicas"],
        })

    # 2. Fonticulua Fluctus (~20.0M Cr): Icy body, Oxygen atmosphere
    if _genus_allowed("fonticulua") and is_icy and "oxygen" in atmo and (temp_k is None or temp_k <= 200.0):
        candidates.append({
            "species": "Fonticulua Fluctus",
            "genus": "Fonticulua",
            "value": SPECIES_BASE_VALUES_CR["fonticulua fluctus"],
        })

    # 3. Tussock Stigmasis (~19.0M Cr): Rocky or HMC, Sulphur Dioxide atmosphere
    if _genus_allowed("tussock") and (is_rocky or is_hmc) and "sulphur" in atmo:
        candidates.append({
            "species": "Tussock Stigmasis",
            "genus": "Tussock",
            "value": SPECIES_BASE_VALUES_CR["tussock stigmasis"],
        })

    # 4. Stratum Cucumisis (~16.2M Cr): Rocky body, Carbon Dioxide / Sulphur Dioxide, Temp >= 190 K
    if _genus_allowed("stratum") and is_rocky and ("carbon dioxide" in atmo or "sulphur" in atmo) and (temp_k is None or temp_k >= 190.0):
        candidates.append({
            "species": "Stratum Cucumisis",
            "genus": "Stratum",
            "value": SPECIES_BASE_VALUES_CR["stratum cucumisis"],
        })

    # 5. Clypeus Speculumi (~16.2M Cr): Rocky / HMC, Carbon Dioxide / Water, Temp >= 190 K, low G
    if (
        _genus_allowed("clypeus")
        and (is_rocky or is_hmc)
        and ("carbon dioxide" in atmo or "water" in atmo)
        and (temp_k is None or temp_k >= 190.0)
        and (grav_g is None or grav_g <= 0.27)
    ):
        candidates.append({
            "species": "Clypeus Speculumi",
            "genus": "Clypeus",
            "value": SPECIES_BASE_VALUES_CR["clypeus speculumi"],
        })

    # 6. Concha Biconcavis (~19.0M Cr): Rocky / HMC, thin Nitrogen atmosphere, low gravity (CO2 Concha is Labiata ~2.35M)
    if (
        _genus_allowed("concha")
        and (is_rocky or is_hmc)
        and "nitrogen" in atmo
        and (grav_g is None or grav_g <= 0.28)
    ):
        candidates.append({
            "species": "Concha Biconcavis",
            "genus": "Concha",
            "value": SPECIES_BASE_VALUES_CR["concha biconcavis"],
        })

    # 7. Recepta Deltahedronix / Conditivus (~14.3M - 16.2M Cr)
    if _genus_allowed("recepta") and (is_rocky or is_hmc or is_icy) and (
        "sulphur" in atmo or "oxygen" in atmo or (bool(genuses_norm) and "carbon dioxide" in atmo)
    ):
        sp_name = "Recepta Conditivus" if is_icy else "Recepta Deltahedronix"
        candidates.append({
            "species": sp_name,
            "genus": "Recepta",
            "value": SPECIES_BASE_VALUES_CR[sp_name.lower()],
        })

    # 8. Cactoida Vermis (~16.2M Cr): Rocky / HMC, Water or Sulphur Dioxide when Cactoida confirmed
    if _genus_allowed("cactoida") and bool(genuses_norm) and (is_rocky or is_hmc) and ("water" in atmo or "sulphur" in atmo):
        candidates.append({
            "species": "Cactoida Vermis",
            "genus": "Cactoida",
            "value": SPECIES_BASE_VALUES_CR["cactoida vermis"],
        })

    # 9. Aleoida Gravis (~12.9M Cr): Rocky / HMC, Carbon Dioxide, Temp >= 190 K when Aleoida confirmed
    if _genus_allowed("aleoida") and bool(genuses_norm) and (is_rocky or is_hmc) and "carbon dioxide" in atmo and (temp_k is None or temp_k >= 190.0):
        candidates.append({
            "species": "Aleoida Gravis",
            "genus": "Aleoida",
            "value": SPECIES_BASE_VALUES_CR["aleoida gravis"],
        })

    # 10. Bacterium Informem / Volu (~7.7M - 8.4M Cr): Nitrogen or Oxygen atmosphere (routine CO2/Ammonia Bacterium stays silent)
    if _genus_allowed("bacterium") and (is_rocky or is_hmc or is_icy) and ("nitrogen" in atmo or "oxygen" in atmo):
        if "nitrogen" in atmo:
            candidates.append({
                "species": "Bacterium Informem",
                "genus": "Bacterium",
                "value": SPECIES_BASE_VALUES_CR["bacterium informem"],
            })
        elif "oxygen" in atmo and volcanism:
            candidates.append({
                "species": "Bacterium Volu",
                "genus": "Bacterium",
                "value": SPECIES_BASE_VALUES_CR["bacterium volu"],
            })

    # 11. Frutexa Acus (~7.77M Cr): Rocky body, thin Carbon Dioxide, low gravity (only when Frutexa/Shrubs confirmed)
    if (
        bool(genuses_norm)
        and _genus_allowed("frutexa")
        and is_rocky
        and "carbon dioxide" in atmo
        and (grav_g is None or grav_g <= 0.28)
    ):
        candidates.append({
            "species": "Frutexa Acus",
            "genus": "Frutexa",
            "value": SPECIES_BASE_VALUES_CR["frutexa acus"],
        })

    # 12. Tubus Compagibus (~7.77M Cr): Rocky body, thin Carbon Dioxide, 158-195 K, <0.16g (only when Tubus confirmed)
    if (
        bool(genuses_norm)
        and _genus_allowed("tubus")
        and is_rocky
        and "carbon dioxide" in atmo
        and (temp_k is None or 158.0 <= temp_k <= 195.0)
        and (grav_g is None or grav_g <= 0.16)
    ):
        candidates.append({
            "species": "Tubus Compagibus",
            "genus": "Tubus",
            "value": SPECIES_BASE_VALUES_CR["tubus compagibus"],
        })

    filtered = [c for c in candidates if int(c["value"]) >= int(min_value_cr)]
    deduped: Dict[str, Dict[str, Any]] = {}
    for c in filtered:
        key = c["species"].lower()
        if key not in deduped or c["value"] > deduped[key]["value"]:
            deduped[key] = c
    return sorted(deduped.values(), key=lambda x: x["value"], reverse=True)


HIGH_G_CAUTION = 1.5
HIGH_G_URGENT = 2.5
FAST_ORBIT_MAX_SEC = 43200.0
EXTREME_ECCENTRICITY_MIN = 0.85
CLOSE_MOON_RADIUS_MULT = 3.0
MAX_ANOMALY_CALLOUTS_PER_SYSTEM = 3

NOTABLE_VOICE_ANOMALIES = (
    "RINGED LANDABLE",
    "FAST ORBIT",
    "EXTREME ECCENTRICITY",
    "SHEPHERD MOON",
    "CLOSE MOON",
)


def classify_body_anomalies(
    body_data: Dict[str, Any],
    parent_body: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """
    Deterministic astronomical anomaly classifier supporting both raw ED Journal `Scan`
    dicts and normalized `system_intel.py` body records.
    """
    if not isinstance(body_data, dict):
        return []

    tags: List[str] = []

    if "landable" in body_data:
        landable = bool(body_data.get("landable"))
    elif "isLandable" in body_data:
        landable = bool(body_data.get("isLandable"))
    else:
        landable = bool(body_data.get("Landable"))

    grav_g = _safe_float(body_data.get("gravity_g"))
    if grav_g is None:
        grav_g = _safe_float(body_data.get("gravity"))
    if grav_g is None:
        sg = _safe_float(body_data.get("SurfaceGravity"))
        if sg is not None:
            grav_g = sg / EARTH_GRAVITY_MS2

    if landable and grav_g is not None and grav_g >= HIGH_G_CAUTION:
        tags.append("HIGH-G")

    rings = body_data.get("rings") if isinstance(body_data.get("rings"), list) else (
        body_data.get("Rings") if isinstance(body_data.get("Rings"), list) else []
    )
    if landable and len(rings) > 0:
        tags.append("RINGED LANDABLE")

    orb_sec = _safe_float(body_data.get("orbital_period_sec"))
    if orb_sec is None:
        orb_sec = _safe_float(body_data.get("OrbitalPeriod"))
    if orb_sec is not None and 0.0 < orb_sec < FAST_ORBIT_MAX_SEC:
        tags.append("FAST ORBIT")

    ecc = _safe_float(body_data.get("eccentricity"))
    if ecc is None:
        ecc = _safe_float(body_data.get("Eccentricity"))
    if ecc is None:
        ecc = _safe_float(body_data.get("orbitalEccentricity"))
    if ecc is not None and ecc >= EXTREME_ECCENTRICITY_MIN:
        tags.append("EXTREME ECCENTRICITY")

    # Moon checks (close moon & shepherd moon)
    is_moon = str(body_data.get("kind") or "").strip().lower() == "moon"
    if not is_moon:
        parents = body_data.get("parents") or body_data.get("Parents") or []
        if isinstance(parents, list) and parents and isinstance(parents[0], dict):
            first_key = next(iter(parents[0].keys()), "")
            is_moon = str(first_key).strip().lower() == "planet"

    sma_m = _safe_float(body_data.get("semi_major_axis_m"))
    if sma_m is None:
        sma_m = _safe_float(body_data.get("SemiMajorAxis"))

    if is_moon and sma_m is not None and sma_m > 0.0 and isinstance(parent_body, dict):
        p_rad_m = _safe_float(parent_body.get("Radius"))
        if p_rad_m is None:
            p_rad_km = _safe_float(parent_body.get("radius_km")) or _safe_float(parent_body.get("radius"))
            if p_rad_km is not None:
                p_rad_m = p_rad_km * 1000.0
        if p_rad_m is not None and p_rad_m > 0.0 and sma_m <= (CLOSE_MOON_RADIUS_MULT * p_rad_m):
            tags.append("CLOSE MOON")

        p_rings = parent_body.get("rings") if isinstance(parent_body.get("rings"), list) else (
            parent_body.get("Rings") if isinstance(parent_body.get("Rings"), list) else []
        )
        for pr in p_rings:
            if not isinstance(pr, dict):
                continue
            r_in = _safe_float(pr.get("inner_rad_m"))
            if r_in is None:
                r_in = _safe_float(pr.get("InnerRad"))
            if r_in is None:
                r_in_km = _safe_float(pr.get("innerRadius"))
                if r_in_km is not None:
                    r_in = r_in_km * 1000.0
            r_out = _safe_float(pr.get("outer_rad_m"))
            if r_out is None:
                r_out = _safe_float(pr.get("OuterRad"))
            if r_out is None:
                r_out_km = _safe_float(pr.get("outerRadius"))
                if r_out_km is not None:
                    r_out = r_out_km * 1000.0
            if r_in is not None and r_out is not None and r_out >= r_in > 0.0:
                if r_in <= sma_m <= r_out:
                    tags.append("SHEPHERD MOON")
                    break

    return tags


class EliteCalloutsEngine:
    """
    Processes live Elite Dangerous journal and Status.json events to emit
    crew-routed Exobiology, FSS High-Value / Bio Predictor, and Mining Prospector callouts.
    """

    def __init__(
        self,
        game_manager: Any = None,
        engine: Any = None,
        journal_indexer: Any = None,
        callout_dispatcher: Optional[Callable[[Dict[str, Any]], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
        dedup_window_sec: float = 4.0,
        bgs_tracker: Any = None,
        merit_debounce_sec: float = 15.0,
    ) -> None:
        self.game_manager = game_manager
        self.engine = engine
        self.journal_indexer = journal_indexer
        self.bgs_tracker = bgs_tracker
        self._callout_dispatcher = callout_dispatcher
        self._clock = clock or time.monotonic
        self._dedup_window_sec = max(0.0, float(dedup_window_sec))
        self._merit_debounce_sec = max(0.05, float(merit_debounce_sec))

        self._lock = threading.RLock()
        self._toggle_overrides: Dict[str, Dict[str, bool]] = {}

        # Exobiology live state
        self._active_sample: Optional[Dict[str, Any]] = None
        self._last_coords: Dict[str, Any] = {
            "latitude": None,
            "longitude": None,
            "planet_radius": None,
            "body_name": "",
        }
        self._current_system: str = ""

        # FSS / DSS scan & bio signal caches
        self._body_scans: Dict[str, Dict[str, Any]] = {}
        self._body_radii: Dict[str, float] = {}
        self._body_was_footfalled: Dict[str, bool] = {}
        self._body_has_human_signals: Dict[str, bool] = {}
        self._system_populations: Dict[str, int] = {}
        self._body_bio_signals: Dict[str, Dict[str, Any]] = {}
        self._announced_hv_bodies: Set[str] = set()
        self._announced_bio_bodies: Set[str] = set()
        self._announced_high_g_bodies: Set[str] = set()
        self._announced_anomaly_bodies: Set[str] = set()
        self._system_anomaly_callout_count: Dict[str, int] = {}

        # BGS & Powerplay alerts state
        self._pledged_power: str = ""
        self._announced_hostile_systems: Set[str] = set()
        self._announced_conflict_systems: Set[str] = set()
        self._announced_massacre_stacks: Set[str] = set()
        self._announced_target_bounties: Set[str] = set()
        self._pending_merits_total: int = 0
        self._pending_merits_power: str = ""
        self._pending_merits_game_id: str = ""
        self._merit_timer: Optional[threading.Timer] = None

        # Rapid-fire dedup & serialized delivery worker
        self._recent_callouts: Dict[str, float] = {}
        self._queue: Deque[Dict[str, Any]] = collections.deque(maxlen=2)
        self._wake_event = threading.Event()
        self._running = True
        self._worker: Optional[threading.Thread] = None

    def start(self) -> None:
        with self._lock:
            self._running = True
            if self._callout_dispatcher is None and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(
                    target=self._worker_loop,
                    daemon=True,
                    name="EliteCalloutsWorker",
                )
                self._worker.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            if self._merit_timer is not None:
                try:
                    self._merit_timer.cancel()
                except Exception:
                    pass
                self._merit_timer = None
            self._pending_merits_total = 0
            self._queue.clear()
            self._wake_event.set()
        th = self._worker
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)
        self._worker = None

    def on_callout_settings_changed(self, game_id: str, settings: Dict[str, bool]) -> None:
        if not game_id or not isinstance(settings, dict):
            return
        with self._lock:
            self._toggle_overrides[str(game_id)] = {str(k): bool(v) for k, v in settings.items()}

    def _is_toggle_enabled(self, game_id: str, key: str) -> bool:
        if self.game_manager is not None and hasattr(self.game_manager, "get_module_callout_settings"):
            try:
                settings = self.game_manager.get_module_callout_settings(game_id, schema=CALLOUT_TOGGLES)
                if key in settings:
                    return bool(settings[key])
            except Exception:
                pass
        with self._lock:
            ov = self._toggle_overrides.get(str(game_id or ""))
            if ov and key in ov:
                return bool(ov[key])
        for spec in CALLOUT_TOGGLES:
            if spec["key"] == key:
                return bool(spec.get("default", True))
        return True

    def _resolve_crew_member(
        self,
        game_id: str,
        preferred_roles: Tuple[str, ...],
        topic_hint: str,
    ) -> Dict[str, Optional[str]]:
        """
        Resolves the target crew member from the Ship Crew Roster when enabled,
        matching preferred officer roles (e.g. 'science', 'navigation') and falling
        back to the primary co-pilot.
        """
        gm = self.game_manager
        if gm is None:
            return {"id": None, "name": None, "position": None, "voice": None, "accent": None}

        try:
            roster_enabled = bool(
                hasattr(gm, "is_character_roster_enabled") and gm.is_character_roster_enabled(game_id)
            )
            if not roster_enabled:
                return {"id": None, "name": None, "position": None, "voice": None, "accent": None}

            roster = [m for m in (gm.get_character_roster(game_id) if hasattr(gm, "get_character_roster") else []) if m.get("enabled", True)]
            chosen = None
            for role_tok in preferred_roles:
                rt = role_tok.lower()
                for m in roster:
                    blob = " ".join([
                        str(m.get("id") or ""),
                        str(m.get("position") or ""),
                        str(m.get("name") or ""),
                    ]).lower()
                    if rt in blob:
                        chosen = m
                        break
                if chosen is not None:
                    break

            if chosen is None and hasattr(gm, "resolve_roster_character"):
                chosen = gm.resolve_roster_character(
                    game_id,
                    char_id=preferred_roles[0] if preferred_roles else None,
                    topic_hint=topic_hint,
                    require_enabled=True,
                )

            if isinstance(chosen, dict):
                return {
                    "id": str(chosen.get("id") or "") or None,
                    "name": str(chosen.get("name") or "") or None,
                    "position": str(chosen.get("position") or "") or None,
                    "voice": str(chosen.get("voice") or "") or None,
                    "accent": str(chosen.get("accent") or "") or None,
                }
        except Exception as e:
            logger.debug("[ED_CALLOUTS] Crew resolution error: %s", e)

        return {"id": None, "name": None, "position": None, "voice": None, "accent": None}

    def _is_ptt_or_user_active(self) -> bool:
        eng = self.engine
        if eng is None:
            return False
        if getattr(eng, "is_user_speaking", False) or getattr(eng, "_user_speaking", False):
            return True
        if getattr(eng, "_ptt_active", False):
            return True
        audio = getattr(eng, "audio", None)
        if audio is not None and (getattr(audio, "ptt_active", False) or getattr(audio, "_is_in_speech", False)):
            return True
        return False

    def _deliver_payload(self, payload: Dict[str, Any]) -> bool:
        if callable(self._callout_dispatcher):
            try:
                self._callout_dispatcher(payload)
                return True
            except Exception as e:
                logger.debug("[ED_CALLOUTS] Custom dispatcher error: %s", e)
                return False

        eng = self.engine
        if eng is None or not getattr(eng, "is_running", False):
            return False

        # Preempt ambient radio (callout priority > ambient radio, < active user PTT)
        tts_mgr = getattr(eng, "tts_manager", None)
        if tts_mgr is not None and hasattr(tts_mgr, "preempt_ambient"):
            try:
                tts_mgr.preempt_ambient("module_callout")
            except Exception:
                pass

        if self._is_ptt_or_user_active():
            return False

        coro_fn = getattr(eng, "inject_tactical_alert", None)
        if not callable(coro_fn):
            return False
        loop = getattr(eng, "loop", None) or getattr(eng, "_loop", None)
        if loop is None or not getattr(loop, "is_running", lambda: False)():
            return False

        try:
            coro = coro_fn(
                payload["text"],
                voice_name=payload.get("voice_name"),
                voice_accent=payload.get("voice_accent"),
                topic_hint=payload.get("topic_hint"),
                character_id=payload.get("character_id"),
            )
            asyncio.run_coroutine_threadsafe(coro, loop)
            return True
        except Exception as e:
            logger.debug("[ED_CALLOUTS] inject_tactical_alert dispatch error: %s", e)
            return False

    def _worker_loop(self) -> None:
        while self._running:
            item: Optional[Dict[str, Any]] = None
            with self._lock:
                if self._queue and not self._is_ptt_or_user_active():
                    eng = self.engine
                    busy = bool(
                        eng is not None
                        and (
                            getattr(eng, "is_speaking", False)
                            or getattr(eng, "_is_speaking", False)
                            or getattr(eng, "is_tool_executing", False)
                        )
                    )
                    if not busy:
                        item = self._queue.popleft()
                if item is None:
                    self._wake_event.clear()
            if item is None:
                self._wake_event.wait(timeout=0.35)
                continue
            self._deliver_payload(item)
            time.sleep(0.15)

    def _emit_callout(
        self,
        game_id: str,
        category: str,
        preferred_roles: Tuple[str, ...],
        text: str,
        dedup_key: str,
        topic_hint: str = "",
    ) -> Optional[Dict[str, Any]]:
        clean_text = str(text or "").strip()
        if not clean_text:
            return None

        now = float(self._clock())
        with self._lock:
            last_ts = self._recent_callouts.get(dedup_key)
            if last_ts is not None and (now - last_ts) < self._dedup_window_sec:
                return None
            self._recent_callouts[dedup_key] = now
            # Bound dedup cache size
            if len(self._recent_callouts) > 256:
                cutoff = now - max(60.0, self._dedup_window_sec * 4.0)
                self._recent_callouts = {k: v for k, v in self._recent_callouts.items() if v >= cutoff}

        crew = self._resolve_crew_member(game_id, preferred_roles, topic_hint or category)
        payload = {
            "game_id": game_id,
            "category": category,
            "role": preferred_roles[0] if preferred_roles else "primary",
            "character_id": crew.get("id"),
            "character_name": crew.get("name"),
            "character_position": crew.get("position"),
            "voice_name": crew.get("voice"),
            "voice_accent": crew.get("accent"),
            "apply_bandpass": False,
            "text": clean_text,
            "topic_hint": topic_hint or category,
            "dedup_key": dedup_key,
        }

        if callable(self._callout_dispatcher):
            self._deliver_payload(payload)
            return payload

        if self.engine is None or not getattr(self.engine, "is_running", False):
            return None

        if self._is_ptt_or_user_active():
            return None

        # Preempt ambient radio immediately, then enqueue if worker running or deliver directly
        tts_mgr = getattr(self.engine, "tts_manager", None)
        if tts_mgr is not None and hasattr(tts_mgr, "preempt_ambient"):
            try:
                tts_mgr.preempt_ambient("module_callout")
            except Exception:
                pass

        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                self._queue.append(payload)
                self._wake_event.set()
                return payload

        self._deliver_payload(payload)
        return payload

    # ------------------------------------------------------------------
    # Body Key & Telemetry Context Helpers
    # ------------------------------------------------------------------

    def get_active_exobiology_sample(self) -> Optional[Dict[str, Any]]:
        """Returns a thread-safe shallow copy of the active exobiology sample state."""
        with self._lock:
            if not isinstance(self._active_sample, dict):
                return None
            snap = dict(self._active_sample)
            snap["samples"] = list(self._active_sample.get("samples") or [])
            return snap

    def _resolve_system_name(self, raw_event: Dict[str, Any], state_snapshot: Optional[Dict[str, Any]]) -> str:
        sys_name = str(raw_event.get("StarSystem") or "").strip()
        if not sys_name and isinstance(state_snapshot, dict):
            sys_name = str(state_snapshot.get("star_system") or "").strip()
        if sys_name:
            self._current_system = sys_name
        return sys_name or self._current_system or "unknown_system"

    def _body_keys_for_event(self, raw_event: Dict[str, Any], state_snapshot: Optional[Dict[str, Any]]) -> Tuple[str, str]:
        sys_name = self._resolve_system_name(raw_event, state_snapshot)
        body_id = raw_event.get("BodyID")
        body_name = str(raw_event.get("BodyName") or raw_event.get("Body") or "").strip()
        primary_key = f"{sys_name.lower()}::id:{body_id}" if body_id is not None else f"{sys_name.lower()}::name:{body_name.lower()}"
        name_key = f"{sys_name.lower()}::name:{body_name.lower()}" if body_name else primary_key
        return primary_key, name_key

    def _update_cached_coords(self, raw_event: Dict[str, Any], state_snapshot: Optional[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float], Optional[float], str]:
        lat = _safe_float(raw_event.get("Latitude"))
        lon = _safe_float(raw_event.get("Longitude"))
        rad = _safe_float(raw_event.get("PlanetRadius") or raw_event.get("Radius"))
        body_name = str(raw_event.get("BodyName") or raw_event.get("Body") or "").strip()

        raw_st = raw_event.get("raw_status")
        if isinstance(raw_st, dict):
            if lat is None:
                lat = _safe_float(raw_st.get("Latitude"))
            if lon is None:
                lon = _safe_float(raw_st.get("Longitude"))
            if rad is None:
                rad = _safe_float(raw_st.get("PlanetRadius"))
            if not body_name:
                body_name = str(raw_st.get("BodyName") or "").strip()

        if isinstance(state_snapshot, dict):
            if lat is None:
                lat = _safe_float(state_snapshot.get("latitude") or state_snapshot.get("Latitude"))
            if lon is None:
                lon = _safe_float(state_snapshot.get("longitude") or state_snapshot.get("Longitude"))
            if rad is None:
                rad = _safe_float(state_snapshot.get("planet_radius") or state_snapshot.get("PlanetRadius"))
            if not body_name:
                body_name = str(
                    state_snapshot.get("status_body_name")
                    or state_snapshot.get("body")
                    or ""
                ).strip()

        with self._lock:
            if lat is not None:
                self._last_coords["latitude"] = lat
            if lon is not None:
                self._last_coords["longitude"] = lon
            if rad is not None and rad > 0:
                self._last_coords["planet_radius"] = rad
            if body_name:
                self._last_coords["body_name"] = body_name
            return (
                self._last_coords.get("latitude"),
                self._last_coords.get("longitude"),
                self._last_coords.get("planet_radius"),
                str(self._last_coords.get("body_name") or ""),
            )

    def _lookup_prior_exobiology(self, genus: str, species: str, ev_ts: str = "") -> Optional[int]:
        """Returns count of PRIOR Analyse scans for this species in history.db, or None if unavailable."""
        idx = self.journal_indexer
        if idx is None and self.game_manager is not None:
            idx = getattr(self.game_manager, "ed_journal_indexer", None)
        if idx is None or not hasattr(idx, "query_history"):
            return None
        try:
            target = species or genus
            if not target:
                return None
            res = idx.query_history("exobiology", target=target, limit=10)
            if not isinstance(res, dict) or not res.get("success"):
                return None
            items = res.get("items") or []
            sp_low = species.strip().lower()
            gen_low = genus.strip().lower()
            for item in items:
                it_sp = str(item.get("species") or "").strip().lower()
                it_gen = str(item.get("genus") or "").strip().lower()
                if (sp_low and it_sp == sp_low) or (not sp_low and gen_low and it_gen == gen_low):
                    total_scans = int(item.get("scans") or 0)
                    last_scan = str(item.get("last_scan") or "").strip()
                    # JournalIndexer.process_live_event runs right before callouts on the same event;
                    # if last_scan matches this event timestamp, subtract the just-recorded scan.
                    if ev_ts and last_scan == ev_ts and total_scans > 0:
                        return total_scans - 1
                    return total_scans
            return 0
        except Exception as e:
            logger.debug("[ED_CALLOUTS] Exobiology history lookup error: %s", e)
            return None

    # ------------------------------------------------------------------
    # Event Ingestion
    # ------------------------------------------------------------------

    def handle_telemetry_event(
        self,
        game_id: str,
        event_type: str,
        raw_event: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Ingests a single live telemetry or journal event and dispatches any matching
        module callouts (subject to per-game module_callouts toggles).
        Returns the list of emitted callout payloads (useful for inspection & testing).
        """
        if not game_id:
            return []
        ev = raw_event if isinstance(raw_event, dict) else {}
        ev_name = str(event_type or ev.get("event") or "").strip()
        ev_low = ev_name.lower()
        emitted: List[Dict[str, Any]] = []

        if ev_low in ("location", "fsdjump", "carrierjump"):
            sys_resolved = self._resolve_system_name(ev, state_snapshot)
            raw_pop = ev.get("Population")
            if sys_resolved and raw_pop is not None:
                try:
                    pop_int = int(raw_pop)
                    with self._lock:
                        self._system_populations[sys_resolved.lower()] = pop_int
                except (TypeError, ValueError):
                    pass

        # Keep pledged Power warm regardless of toggle state
        if ev_low == "powerplay":
            with self._lock:
                self._pledged_power = str(ev.get("Power") or "").strip()
            return emitted
        if ev_low in ("powerplayjoin", "powerplaydefect"):
            with self._lock:
                self._pledged_power = str(ev.get("Power") or ev.get("ToPower") or "").strip()
            return emitted
        if ev_low == "powerplayleave":
            with self._lock:
                self._pledged_power = ""
            return emitted

        # Always keep body radius & coordinate caches warm even if a toggle is briefly flipped
        if ev_low == "scan":
            b_key, b_name_key = self._body_keys_for_event(ev, state_snapshot)
            rad = _safe_float(ev.get("Radius"))
            raw_wf = ev.get("WasFootfalled")
            with self._lock:
                self._body_scans[b_key] = dict(ev)
                self._body_scans[b_name_key] = dict(ev)
                if rad is not None and rad > 0:
                    self._body_radii[b_key] = rad
                    self._body_radii[b_name_key] = rad
                if isinstance(raw_wf, bool):
                    self._body_was_footfalled[b_key] = raw_wf
                    self._body_was_footfalled[b_name_key] = raw_wf
        elif ev_low in ("fssbodysignals", "saasignalsfound"):
            raw_wf = ev.get("WasFootfalled")
            has_human = any(
                isinstance(sig, dict)
                and (
                    "human" in f"{sig.get('Type', '')} {sig.get('Type_Localised', '')}".lower()
                    or "saa_signaltype_human" in str(sig.get("Type") or "").lower()
                )
                and int(sig.get("Count") or 0) > 0
                for sig in (ev.get("Signals") or [])
            )
            if isinstance(raw_wf, bool) or has_human:
                b_key, b_name_key = self._body_keys_for_event(ev, state_snapshot)
                with self._lock:
                    if isinstance(raw_wf, bool):
                        self._body_was_footfalled[b_key] = raw_wf
                        self._body_was_footfalled[b_name_key] = raw_wf
                    if has_human:
                        self._body_has_human_signals[b_key] = True
                        self._body_has_human_signals[b_name_key] = True

        lat, lon, rad, status_body = self._update_cached_coords(ev, state_snapshot)

        # 1. Exobiology Lifecycle & Distance Tracker
        if ev_low in ("leavebody", "fsdjump", "carrierjump", "died"):
            with self._lock:
                self._active_sample = None
                if ev_low in ("fsdjump", "carrierjump", "died"):
                    if ev_low in ("fsdjump", "carrierjump"):
                        self._last_coords["latitude"] = None
                        self._last_coords["longitude"] = None
                        self._announced_high_g_bodies.clear()
                        self._announced_anomaly_bodies.clear()
                    self._announced_target_bounties.clear()
            if ev_low == "fsdjump" and self._is_toggle_enabled(game_id, "bgs_powerplay"):
                emitted.extend(self._handle_bgs_powerplay_jump(game_id, ev))
            return emitted

        if ev_low == "approachbody":
            if self._is_toggle_enabled(game_id, "fss_bio_predictor"):
                out = self._handle_approach_body(game_id, ev, state_snapshot)
                if out:
                    emitted.append(out)
            return emitted

        if ev_low == "powerplaymerits":
            if self._is_toggle_enabled(game_id, "bgs_powerplay"):
                self._handle_powerplay_merits(game_id, ev)
            return emitted

        if ev_low == "scanorganic":
            if self._is_toggle_enabled(game_id, "exobiology"):
                out = self._handle_scan_organic(game_id, ev, state_snapshot, lat, lon, rad, status_body)
                if out:
                    emitted.append(out)
            else:
                # Still clear active sample on Analyse when disabled so stale trackers don't linger
                if str(ev.get("ScanType") or "").strip().lower() == "analyse":
                    with self._lock:
                        self._active_sample = None
            return emitted

        # Live Status coordinate check for active exobiology sample
        if lat is not None and lon is not None:
            if self._is_toggle_enabled(game_id, "exobiology"):
                out = self._check_exobiology_distance(game_id, lat, lon, rad)
                if out:
                    emitted.append(out)

        # 2. FSS High-Value Body & Bio Predictor
        if ev_low == "scan":
            if self._is_toggle_enabled(game_id, "fss_bio_predictor"):
                emitted.extend(self._handle_fss_scan(game_id, ev, state_snapshot))
            return emitted

        if ev_low in ("fssbodysignals", "saasignalsfound"):
            if self._is_toggle_enabled(game_id, "fss_bio_predictor"):
                out = self._handle_body_signals(game_id, ev, state_snapshot)
                if out:
                    emitted.append(out)
            return emitted

        # 3. Mining Prospector
        if ev_low == "prospectedasteroid":
            if self._is_toggle_enabled(game_id, "mining_prospector"):
                out = self._handle_prospected_asteroid(game_id, ev)
                if out:
                    emitted.append(out)
            return emitted

        # 4. Target Global & Unconfirmed Bounty Scan (4.5.0.0 Law & Disorder)
        if ev_low in ("shiptargeted", "shiptargetted"):
            out = self._handle_ship_targeted(game_id, ev, state_snapshot=state_snapshot)
            if out:
                emitted.append(out)
            return emitted

        # 5. Manual Docking Request Denial (surfaces Station + Reason e.g. NoSpace)
        if ev_low == "dockingdenied":
            out = self._handle_docking_denied(game_id, ev)
            if out:
                emitted.append(out)
            return emitted

        return emitted

    # ------------------------------------------------------------------
    # A. Exobiology Sub-Engine
    # ------------------------------------------------------------------

    def _resolve_body_radius_m(
        self,
        raw_event: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
        status_rad: Optional[float],
        status_body: str,
    ) -> float:
        if status_rad is not None and status_rad > 0:
            return float(status_rad)
        sys_name = self._resolve_system_name(raw_event, state_snapshot).lower()
        body_id = raw_event.get("Body") if raw_event.get("Body") is not None else raw_event.get("BodyID")
        body_name = str(raw_event.get("BodyName") or status_body or "").strip()
        with self._lock:
            if body_id is not None and f"{sys_name}::id:{body_id}" in self._body_radii:
                return self._body_radii[f"{sys_name}::id:{body_id}"]
            if body_name and f"{sys_name}::name:{body_name.lower()}" in self._body_radii:
                return self._body_radii[f"{sys_name}::name:{body_name.lower()}"]
        return DEFAULT_BODY_RADIUS_M

    def _resolve_body_was_footfalled(
        self,
        raw_event: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
        status_body: str,
    ) -> Optional[bool]:
        raw_wf = raw_event.get("WasFootfalled")
        if isinstance(raw_wf, bool):
            return raw_wf
        sys_name = self._resolve_system_name(raw_event, state_snapshot).lower()
        body_id = raw_event.get("Body") if raw_event.get("Body") is not None else raw_event.get("BodyID")
        body_name = str(
            raw_event.get("BodyName")
            or status_body
            or (state_snapshot.get("status_body_name") if isinstance(state_snapshot, dict) else "")
            or (state_snapshot.get("body") if isinstance(state_snapshot, dict) else "")
            or ""
        ).strip()
        with self._lock:
            if body_id is not None and f"{sys_name}::id:{body_id}" in self._body_was_footfalled:
                return self._body_was_footfalled[f"{sys_name}::id:{body_id}"]
            if body_name and f"{sys_name}::name:{body_name.lower()}" in self._body_was_footfalled:
                return self._body_was_footfalled[f"{sys_name}::name:{body_name.lower()}"]
        return None

    def _is_body_first_footfall_eligible(
        self,
        raw_event: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
        status_body: str,
    ) -> bool:
        """
        Determines whether a body can genuinely earn the 5x First Footfall Vista Genomics bonus.
        Requires `WasFootfalled is False`, uninhabited system (Population == 0 or unknown),
        and no human surface signals on the body.
        """
        if self._resolve_body_was_footfalled(raw_event, state_snapshot, status_body) is not False:
            return False

        sys_name = self._resolve_system_name(raw_event, state_snapshot).lower()
        body_id = raw_event.get("Body") if raw_event.get("Body") is not None else raw_event.get("BodyID")
        body_name = str(
            raw_event.get("BodyName")
            or status_body
            or (state_snapshot.get("status_body_name") if isinstance(state_snapshot, dict) else "")
            or (state_snapshot.get("body") if isinstance(state_snapshot, dict) else "")
            or ""
        ).strip()

        with self._lock:
            pop = self._system_populations.get(sys_name)
            has_human = bool(
                (body_id is not None and self._body_has_human_signals.get(f"{sys_name}::id:{body_id}"))
                or (body_name and self._body_has_human_signals.get(f"{sys_name}::name:{body_name.lower()}"))
            )

        if pop is None and isinstance(state_snapshot, dict) and state_snapshot.get("system_population") is not None:
            try:
                pop = int(state_snapshot["system_population"])
            except (TypeError, ValueError):
                pop = None

        if pop is not None and pop > 0:
            return False
        if has_human:
            return False
        return True

    def _handle_scan_organic(
        self,
        game_id: str,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
        lat: Optional[float],
        lon: Optional[float],
        rad: Optional[float],
        status_body: str,
    ) -> Optional[Dict[str, Any]]:
        scan_type = str(ev.get("ScanType") or "").strip().lower()
        genus = _clean_token(ev.get("Genus_Localised") or ev.get("Genus"))
        species = _clean_token(ev.get("Species_Localised") or ev.get("Species"))
        display_name = species or genus or "biological sample"
        species_key = (species or genus or "").strip().lower()
        sys_name = self._resolve_system_name(ev, state_snapshot).lower()
        body_id = ev.get("Body") if ev.get("Body") is not None else ev.get("BodyID")
        body_name = str(ev.get("BodyName") or status_body or "").strip()
        body_key = (
            f"{sys_name}::id:{body_id}"
            if body_id is not None
            else (f"{sys_name}::name:{body_name.lower()}" if body_name else "")
        )

        if scan_type in ("log", "sample"):
            min_dist = get_genus_min_distance(genus, species)
            body_radius = self._resolve_body_radius_m(ev, state_snapshot, rad, status_body)
            pt: Optional[Tuple[float, float]] = (
                (float(lat), float(lon))
                if (lat is not None and lon is not None)
                else None
            )
            with self._lock:
                existing = self._active_sample if isinstance(self._active_sample, dict) else None
                same_species = bool(
                    existing
                    and existing.get("species_key") == species_key
                    and (
                        not existing.get("body_key")
                        or not body_key
                        or existing.get("body_key") == body_key
                    )
                )
                if scan_type == "sample" and same_species:
                    samples = list(existing.get("samples") or [])
                    if pt is not None and pt not in samples:
                        samples.append(pt)
                    sample_count = max(2, len(samples)) if samples else 2
                    existing["samples"] = samples
                    existing["body_radius"] = body_radius
                    existing["sample_count"] = sample_count
                    existing["min_distance_m"] = min_dist
                    existing["distance_cleared_announced"] = False
                    if body_key:
                        existing["body_key"] = body_key
                else:
                    samples = [pt] if pt is not None else []
                    sample_count = 1 if (scan_type == "log" or not same_species) else 2
                    self._active_sample = {
                        "species": species,
                        "genus": genus,
                        "species_key": species_key,
                        "body_key": body_key,
                        "display_name": display_name,
                        "samples": samples,
                        "body_radius": body_radius,
                        "sample_count": sample_count,
                        "min_distance_m": min_dist,
                        "distance_cleared_announced": False,
                    }
            return None

        if scan_type == "analyse":
            with self._lock:
                self._active_sample = None
            ev_ts = str(ev.get("timestamp") or "").strip()
            prior_scans = self._lookup_prior_exobiology(genus, species, ev_ts=ev_ts)
            base_val = estimate_species_value(species, genus)
            is_first_footfall = self._is_body_first_footfall_eligible(ev, state_snapshot, status_body)
            est_val = base_val * 5 if is_first_footfall else base_val
            val_str = format_credits(est_val)
            ff_suffix = " with First Footfall bonus" if is_first_footfall else ""

            if prior_scans is None or prior_scans == 0:
                msg = (
                    f"Analysis complete on {display_name} — first recorded scan in your log! "
                    f"Estimated Vista Genomics value: {val_str}{ff_suffix}."
                )
            else:
                val_label = "estimated value is" if is_first_footfall else "regular value is"
                msg = (
                    f"Analysis complete on {display_name}. You have logged this species {prior_scans} "
                    f"time{'s' if prior_scans != 1 else ''} before; {val_label} {val_str}{ff_suffix}."
                )

            return self._emit_callout(
                game_id=game_id,
                category="exobiology",
                preferred_roles=("science", "exobiology"),
                text=msg,
                dedup_key=f"exo_analyse:{display_name.lower()}:{ev_ts}",
                topic_hint=f"exobiology science analysis {display_name}",
            )

        return None

    def _check_exobiology_distance(
        self,
        game_id: str,
        lat: float,
        lon: float,
        rad: Optional[float],
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            sample = self._active_sample
            if not isinstance(sample, dict):
                return None
            if sample.get("distance_cleared_announced"):
                return None
            samples = list(sample.get("samples") or [])
            if not samples:
                # Seed missing sample origin if coordinates arrived right after ScanOrganic
                sample["samples"] = [(float(lat), float(lon))]
                return None
            if rad is not None and rad > 0:
                sample["body_radius"] = float(rad)
            body_rad = sample.get("body_radius")
            min_dist_from_all = min(
                haversine_distance_m(s_lat, s_lon, lat, lon, body_rad)
                for (s_lat, s_lon) in samples
            )
            min_dist = float(sample.get("min_distance_m") or 500.0)
            if min_dist_from_all < min_dist:
                return None
            sample["distance_cleared_announced"] = True
            display_name = sample.get("display_name") or "sample"
            sample_num = int(sample.get("sample_count") or 1) + 1

        msg = (
            f"Genetic diversity distance cleared for {display_name} "
            f"({int(round(min_dist_from_all))} meters from all prior sites). Clear for sample {sample_num}."
        )
        return self._emit_callout(
            game_id=game_id,
            category="exobiology",
            preferred_roles=("science", "exobiology"),
            text=msg,
            dedup_key=f"exo_dist:{display_name.lower()}:{sample_num}",
            topic_hint=f"exobiology science sample distance {display_name}",
        )

    # ------------------------------------------------------------------
    # B. FSS High-Value Body & Bio Predictor Sub-Engine
    # ------------------------------------------------------------------

    def _handle_fss_scan(
        self,
        game_id: str,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        b_key, b_name_key = self._body_keys_for_event(ev, state_snapshot)
        body_name = str(ev.get("BodyName") or "Unidentified Body").strip()
        planet_cls = str(ev.get("PlanetClass") or "").strip()
        planet_low = planet_cls.lower()
        terraform_state = str(ev.get("TerraformState") or "").strip().lower()
        is_terraformable = "terraform" in terraform_state

        hv_desc = ""
        if "earthlike" in planet_low or "earth-like" in planet_low:
            hv_desc = f"Earth-Like World detected: {body_name}."
        elif "ammonia" in planet_low:
            hv_desc = f"Ammonia World detected: {body_name}."
        elif "water world" in planet_low or "waterworld" in planet_low:
            hv_desc = (
                f"Terraformable Water World detected: {body_name}."
                if is_terraformable
                else f"Water World detected: {body_name}."
            )
        elif ("high metal content" in planet_low or planet_low == "hmc") and is_terraformable:
            hv_desc = f"Terraformable High Metal Content World detected: {body_name}."
        elif ("rocky body" in planet_low or planet_low == "rocky") and is_terraformable:
            hv_desc = f"Terraformable Rocky World detected: {body_name}."

        if hv_desc:
            with self._lock:
                already_hv = b_key in self._announced_hv_bodies
                if not already_hv:
                    self._announced_hv_bodies.add(b_key)
            if not already_hv:
                res = self._emit_callout(
                    game_id=game_id,
                    category="fss_high_value",
                    preferred_roles=("navigation", "nav"),
                    text=hv_desc,
                    dedup_key=f"fss_hv:{b_key}",
                    topic_hint=f"navigation fss scan high value planet {body_name}",
                )
                if res:
                    results.append(res)

        # Bio predictor check if signals were already recorded or included directly
        with self._lock:
            sig_info = self._body_bio_signals.get(b_key) or self._body_bio_signals.get(b_name_key)
        bio_count = int((sig_info or {}).get("bio_count") or ev.get("BioSignals") or 0)
        genuses = list((sig_info or {}).get("genuses") or [])
        if bio_count > 0 or genuses:
            bio_res = self._evaluate_bio_prediction(game_id, b_key, b_name_key, ev, genuses, state_snapshot=state_snapshot)
            if bio_res:
                results.append(bio_res)

        # Astronomical anomaly detector (batched & throttled per system visit)
        anom_res = self._evaluate_body_anomalies(game_id, b_key, b_name_key, ev, state_snapshot)
        if anom_res:
            results.append(anom_res)

        return results

    def _resolve_parent_body_scan(
        self,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        parents = ev.get("Parents") or []
        if not isinstance(parents, list) or not parents:
            return None
        first_p = parents[0]
        if not isinstance(first_p, dict) or not first_p:
            return None
        parent_id = next(iter(first_p.values()), None)
        if parent_id is None:
            return None
        sys_low = self._resolve_system_name(ev, state_snapshot).lower()
        p_key = f"{sys_low}::id:{parent_id}"
        with self._lock:
            return self._body_scans.get(p_key)

    def _evaluate_body_anomalies(
        self,
        game_id: str,
        b_key: str,
        b_name_key: str,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        parent_scan = self._resolve_parent_body_scan(ev, state_snapshot)
        all_tags = classify_body_anomalies(ev, parent_body=parent_scan)
        notable = [t for t in all_tags if t in NOTABLE_VOICE_ANOMALIES]
        if not notable:
            return None

        sys_low = self._resolve_system_name(ev, state_snapshot).lower()
        with self._lock:
            if b_key in self._announced_anomaly_bodies or b_name_key in self._announced_anomaly_bodies:
                return None
            sys_cnt = int(self._system_anomaly_callout_count.get(sys_low, 0))
            if sys_cnt >= MAX_ANOMALY_CALLOUTS_PER_SYSTEM:
                return None
            self._announced_anomaly_bodies.add(b_key)
            self._announced_anomaly_bodies.add(b_name_key)
            self._system_anomaly_callout_count[sys_low] = sys_cnt + 1

        body_name = str(ev.get("BodyName") or "this body").strip()
        labels = [t.title() for t in notable]
        if len(labels) == 1:
            anom_txt = labels[0]
        else:
            anom_txt = ", ".join(labels[:-1]) + f" and {labels[-1]}"
        msg = f"Astronomical anomaly detected on {body_name}: {anom_txt}."
        return self._emit_callout(
            game_id=game_id,
            category="fss_anomaly",
            preferred_roles=("science", "exobiology"),
            text=msg,
            dedup_key=f"fss_anom:{b_key}",
            topic_hint=f"science astronomy anomaly {body_name} {' '.join(notable).lower()}",
        )

    def _handle_approach_body(
        self,
        game_id: str,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        b_key, b_name_key = self._body_keys_for_event(ev, state_snapshot)
        body_name = str(ev.get("BodyName") or ev.get("Body") or "target body").strip()
        with self._lock:
            if b_key in self._announced_high_g_bodies or b_name_key in self._announced_high_g_bodies:
                return None
            cached_scan = self._body_scans.get(b_key) or self._body_scans.get(b_name_key)

        src = dict(cached_scan) if isinstance(cached_scan, dict) else {}
        for k, v in ev.items():
            if v is not None:
                src[k] = v

        if "Landable" in src and src.get("Landable") is False:
            return None
        if "landable" in src and src.get("landable") is False:
            return None

        grav_g = _safe_float(src.get("gravity_g"))
        if grav_g is None:
            sg = _safe_float(src.get("SurfaceGravity"))
            if sg is not None:
                grav_g = sg / EARTH_GRAVITY_MS2
        if grav_g is None or grav_g < HIGH_G_CAUTION:
            return None

        with self._lock:
            self._announced_high_g_bodies.add(b_key)
            self._announced_high_g_bodies.add(b_name_key)

        if grav_g >= HIGH_G_URGENT:
            msg = f"Warning: Extreme high-gravity approach on {body_name} — {grav_g:.1f} G. Watch your descent speed."
            roles: Tuple[str, ...] = ("tactical", "science")
        else:
            msg = f"Caution: High-gravity approach on {body_name} — {grav_g:.1f} G."
            roles = ("science", "tactical")

        return self._emit_callout(
            game_id=game_id,
            category="high_g_approach",
            preferred_roles=roles,
            text=msg,
            dedup_key=f"high_g:{b_key}",
            topic_hint=f"high gravity planetary approach {body_name}",
        )

    def _handle_body_signals(
        self,
        game_id: str,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        b_key, b_name_key = self._body_keys_for_event(ev, state_snapshot)
        bio_count = 0
        for sig in (ev.get("Signals") or []):
            if not isinstance(sig, dict):
                continue
            s_type = f"{sig.get('Type', '')} {sig.get('Type_Localised', '')}".lower()
            if "biological" in s_type or "saasignal_biological" in s_type:
                try:
                    bio_count += int(sig.get("Count") or 0)
                except (TypeError, ValueError):
                    pass

        genuses: List[str] = []
        for g in (ev.get("Genuses") or []):
            if isinstance(g, dict):
                g_name = _clean_token(g.get("Genus_Localised") or g.get("Genus"))
            else:
                g_name = _clean_token(g)
            if g_name:
                genuses.append(g_name)

        if bio_count <= 0 and not genuses:
            return None

        with self._lock:
            sig_rec = {"bio_count": max(bio_count, len(genuses)), "genuses": genuses}
            self._body_bio_signals[b_key] = sig_rec
            self._body_bio_signals[b_name_key] = sig_rec
            scan_data = self._body_scans.get(b_key) or self._body_scans.get(b_name_key)

        if scan_data is None:
            return None

        return self._evaluate_bio_prediction(game_id, b_key, b_name_key, scan_data, genuses, state_snapshot=state_snapshot)

    def _evaluate_bio_prediction(
        self,
        game_id: str,
        b_key: str,
        b_name_key: str,
        scan_data: Dict[str, Any],
        genuses: List[str],
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            if b_key in self._announced_bio_bodies or b_name_key in self._announced_bio_bodies:
                return None

        preds = predict_high_value_bio(scan_data, reported_genuses=genuses, min_value_cr=MIN_HIGH_VALUE_BIO_CR)
        if not preds:
            return None

        with self._lock:
            self._announced_bio_bodies.add(b_key)
            self._announced_bio_bodies.add(b_name_key)

        body_name = str(scan_data.get("BodyName") or "this body").strip()
        top = preds[0]
        is_ff = self._is_body_first_footfall_eligible(scan_data, state_snapshot, "")
        est_val = int(top["value"]) * 5 if is_ff else int(top["value"])
        ff_note = " with First Footfall bonus" if is_ff else ""
        val_kind = "estimated value" if is_ff else "estimated regular value"
        extra = f" (and {preds[1]['species']})" if len(preds) > 1 else ""
        msg = (
            f"Bio predictor alert on {body_name}: high-value candidate {top['species']}{extra}, "
            f"{val_kind} {format_credits(est_val)}{ff_note}."
        )
        return self._emit_callout(
            game_id=game_id,
            category="fss_bio_predictor",
            preferred_roles=("science", "exobiology"),
            text=msg,
            dedup_key=f"fss_bio:{b_key}",
            topic_hint=f"science exobiology bio prediction {body_name} {top['species']}",
        )

    # ------------------------------------------------------------------
    # C. Mining Prospector Sub-Engine
    # ------------------------------------------------------------------

    def _handle_prospected_asteroid(
        self,
        game_id: str,
        ev: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        content_blob = f"{ev.get('Content_Localised', '')} {ev.get('Content', '')}".lower()
        remaining = _safe_float(ev.get("Remaining"))
        if (remaining is not None and remaining <= 0.0) or "depleted" in content_blob:
            return self._emit_callout(
                game_id=game_id,
                category="mining_prospector",
                preferred_roles=("science", "navigation"),
                text="Asteroid depleted.",
                dedup_key="prospector:depleted",
                topic_hint="mining prospector depleted asteroid",
            )

        raw_core = _clean_token(ev.get("MotherlodeMaterial_Localised") or ev.get("MotherlodeMaterial"))
        core_display = ""
        if raw_core:
            core_compact = _normalize_compact(raw_core)
            core_key = _normalize_key(raw_core)
            core_display = HIGH_VALUE_ORES.get(core_key) or HIGH_VALUE_ORES.get(core_compact) or raw_core

        matches: List[Tuple[float, str]] = []
        for mat in (ev.get("Materials") or []):
            if not isinstance(mat, dict):
                continue
            mat_name = _clean_token(mat.get("Name_Localised") or mat.get("Name"))
            if not mat_name:
                continue
            canonical = HIGH_VALUE_ORES.get(_normalize_key(mat_name)) or HIGH_VALUE_ORES.get(_normalize_compact(mat_name))
            if not canonical:
                continue
            prop = _safe_float(mat.get("Proportion"))
            if prop is not None and prop >= MIN_PROSPECTOR_ORE_PCT:
                matches.append((prop, canonical))

        matches.sort(key=lambda item: item[0], reverse=True)

        if not core_display and not matches:
            return None

        parts: List[str] = []
        if core_display:
            parts.append(f"{core_display} core detected")
        if matches:
            ore_str = ", ".join(f"{int(round(pct))}% {name}" for pct, name in matches)
            parts.append(ore_str)

        msg = f"Prospector report: {'; '.join(parts)}."
        dedup_sig = f"{core_display}:{','.join(f'{n}:{int(round(p))}' for p, n in matches)}"
        return self._emit_callout(
            game_id=game_id,
            category="mining_prospector",
            preferred_roles=("science", "navigation"),
            text=msg,
            dedup_key=f"prospector:{dedup_sig}",
            topic_hint=f"mining prospector {core_display} {' '.join(n for _, n in matches)}".strip(),
        )

    # ------------------------------------------------------------------
    # D. BGS & Powerplay 2.0 Callouts Sub-Engine
    # ------------------------------------------------------------------

    def _resolve_pledged_power(self) -> str:
        with self._lock:
            p = self._pledged_power
        if not p and self.bgs_tracker is not None and hasattr(self.bgs_tracker, "get_pledged_power"):
            try:
                p = str(self.bgs_tracker.get_pledged_power() or "").strip()
            except Exception:
                p = ""
        return p

    def _handle_bgs_powerplay_jump(self, game_id: str, ev: Dict[str, Any]) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        sys_name = str(ev.get("StarSystem") or "").strip()
        if not sys_name:
            return results

        # 1. Hostile Powerplay Space Entry -> Tactical Officer
        pledged = self._resolve_pledged_power()
        ctrl_power = str(ev.get("ControllingPower") or "").strip()
        pp_state = _clean_token(ev.get("PowerplayState"))
        if pledged and ctrl_power and ctrl_power.lower() != pledged.lower():
            sig = f"{sys_name.lower()}::{ctrl_power.lower()}::{pp_state.lower()}"
            with self._lock:
                already = sig in self._announced_hostile_systems
                if not already:
                    self._announced_hostile_systems.add(sig)
            if not already:
                state_part = f" {pp_state}" if pp_state else " territory"
                msg = f"Entering hostile space — {sys_name} is a {ctrl_power}{state_part}."
                res = self._emit_callout(
                    game_id=game_id,
                    category="bgs_powerplay",
                    preferred_roles=("tactical", "combat"),
                    text=msg,
                    dedup_key=f"pp_hostile:{sig}",
                    topic_hint=f"tactical combat hostile powerplay {sys_name} {ctrl_power}",
                )
                if res:
                    results.append(res)

        # 2. Active System Conflict (War / CivilWar) -> Tactical or First Officer
        for conf in (ev.get("Conflicts") or []):
            if not isinstance(conf, dict):
                continue
            wtype = str(conf.get("WarType") or "").strip().lower()
            if wtype not in ("war", "civilwar", "civil war"):
                continue
            f1 = (conf.get("Faction1") or {}).get("Name") or ""
            f2 = (conf.get("Faction2") or {}).get("Name") or ""
            if not f1 or not f2:
                continue
            c_sig = f"{sys_name.lower()}::{min(f1.lower(), f2.lower())}::{max(f1.lower(), f2.lower())}::{wtype}"
            with self._lock:
                already_c = c_sig in self._announced_conflict_systems
                if not already_c:
                    self._announced_conflict_systems.add(c_sig)
            if not already_c:
                kind_lbl = "civil war" if "civil" in wtype else "war"
                msg = f"Active {kind_lbl} in {sys_name}: {f1} versus {f2}."
                res = self._emit_callout(
                    game_id=game_id,
                    category="bgs_powerplay",
                    preferred_roles=("tactical", "first_officer"),
                    text=msg,
                    dedup_key=f"bgs_conflict:{c_sig}",
                    topic_hint=f"tactical conflict war {sys_name} {f1} {f2}",
                )
                if res:
                    results.append(res)
            break

        return results

    def _handle_powerplay_merits(self, game_id: str, ev: Dict[str, Any]) -> None:
        try:
            gained = int(ev.get("MeritsGained") or 0)
        except (TypeError, ValueError):
            gained = 0
        if gained <= 0:
            return
        power = str(ev.get("Power") or self._resolve_pledged_power() or "").strip()

        with self._lock:
            if self._merit_timer is not None:
                try:
                    self._merit_timer.cancel()
                except Exception:
                    pass
                self._merit_timer = None
            self._pending_merits_total += gained
            if power:
                self._pending_merits_power = power
            self._pending_merits_game_id = game_id
            timer = threading.Timer(self._merit_debounce_sec, self._flush_debounced_merits)
            timer.daemon = True
            self._merit_timer = timer
            timer.start()

    def _flush_debounced_merits(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._merit_timer = None
            total = self._pending_merits_total
            power = self._pending_merits_power
            gid = self._pending_merits_game_id
            self._pending_merits_total = 0
            if not self._running or total <= 0 or not gid:
                return None
        if not self._is_toggle_enabled(gid, "bgs_powerplay"):
            return None
        power_clause = f" for {power}" if power else ""
        msg = f"Earned {total:,} merits{power_clause}."
        return self._emit_callout(
            game_id=gid,
            category="bgs_powerplay",
            preferred_roles=("first_officer", "primary"),
            text=msg,
            dedup_key=f"pp_merits:{gid}:{total}:{power.lower()}",
            topic_hint=f"first_officer powerplay merits {power}",
        )

    def clear_massacre_callout_dedup(self) -> None:
        with self._lock:
            self._announced_massacre_stacks.clear()

    def _handle_ship_targeted(
        self,
        game_id: str,
        ev: Dict[str, Any],
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Parses 4.5.0.0 `ShipTargeted` global & unconfirmed bounty fields (`GlobalBounty`,
        `LocalUnconfirmedFactionBounty`, `LocalUnconfirmedPowerBounty`) and emits one
        deduplicated Tactical Officer callout per target.
        """
        if not bool(ev.get("TargetLocked")):
            return None
        try:
            scan_stage = int(ev.get("ScanStage") or 0)
        except (TypeError, ValueError):
            scan_stage = 0
        if scan_stage < 2:
            return None

        try:
            from .ambient_radio import extract_cmdr_name, format_commander_name
            target_cmdr = extract_cmdr_name(ev.get("PilotName_Localised"), ev.get("PilotName"))
            if target_cmdr:
                own_cmdr = ""
                if isinstance(state_snapshot, dict):
                    own_cmdr = format_commander_name(state_snapshot.get("commander_name"))
                gm = getattr(self, "game_manager", None)
                if not own_cmdr and gm is not None:
                    adapter = getattr(gm, "active_telemetry_adapter", None)
                    if adapter is not None and hasattr(adapter, "get_state"):
                        try:
                            own_cmdr = format_commander_name((adapter.get_state() or {}).get("commander_name"))
                        except Exception:
                            pass
                if not own_cmdr and gm is not None:
                    radio = getattr(gm, "ambient_radio", None)
                    if radio is not None and hasattr(radio, "_get_ctx"):
                        try:
                            own_cmdr = format_commander_name((radio._get_ctx(game_id) or {}).get("commander_name"))
                        except Exception:
                            pass
                if own_cmdr and target_cmdr.lower() == own_cmdr.lower():
                    return None
        except Exception:
            pass

        def _parse_int_credit(raw: Any) -> int:
            try:
                return max(0, int(float(raw or 0)))
            except (TypeError, ValueError):
                return 0

        global_bounty = _parse_int_credit(ev.get("GlobalBounty"))
        local_ucb = _parse_int_credit(ev.get("LocalUnconfirmedFactionBounty"))
        local_power_ucb = _parse_int_credit(ev.get("LocalUnconfirmedPowerBounty"))
        _global_fine = _parse_int_credit(ev.get("GlobalFine"))
        _local_ufine = _parse_int_credit(ev.get("LocalUnconfirmedFactionFine"))
        _local_power_ufine = _parse_int_credit(ev.get("LocalUnconfirmedPowerFine"))
        legal_status = str(ev.get("LegalStatus") or "").strip()

        if global_bounty <= 0 and local_ucb <= 0 and local_power_ucb <= 0:
            return None

        pilot = str(ev.get("PilotName_Localised") or ev.get("PilotName") or "").strip()
        ship = str(ev.get("Ship_Localised") or ev.get("Ship") or "").strip()
        faction = str(ev.get("Faction") or "").strip()
        target_key = "|".join([_normalize_key(pilot), _normalize_key(ship), _normalize_key(faction)])
        if target_key == "||":
            target_key = f"bounty:{global_bounty}:{local_ucb}:{local_power_ucb}"

        with self._lock:
            if target_key in self._announced_target_bounties:
                return None
            if len(self._announced_target_bounties) >= 128:
                self._announced_target_bounties.clear()
            self._announced_target_bounties.add(target_key)

        parts: List[str] = []
        if global_bounty > 0:
            parts.append(f"{format_credits(global_bounty)} global bounty")
        if local_ucb > 0:
            parts.append(f"{format_credits(local_ucb)} unconfirmed local bounty")
        if local_power_ucb > 0:
            parts.append(f"{format_credits(local_power_ucb)} unconfirmed power bounty")

        if len(parts) == 1:
            msg = f"Target scanned — {parts[0]}."
        elif len(parts) == 2:
            msg = f"Target scanned — {parts[0]}, plus {parts[1]}."
        else:
            msg = f"Target scanned — {parts[0]}, {parts[1]}, plus {parts[2]}."

        return self._emit_callout(
            game_id=game_id,
            category="target_bounty",
            preferred_roles=("tactical", "combat"),
            text=msg,
            dedup_key=f"target_bounty:{target_key}",
            topic_hint=f"tactical target bounty scan {pilot} {ship} {legal_status}".strip(),
        )

    def emit_massacre_stack_ready(
        self,
        game_id: str,
        stack: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Emits a deduplicated Tactical Officer callout when all missions in a massacre stack are ready."""
        if not isinstance(stack, dict) or not stack.get("all_ready"):
            return None
        target = str(stack.get("target_faction") or "target faction").strip()
        sys_name = str(stack.get("destination_system") or "").strip()
        m_count = int(stack.get("missions_total") or 0)
        rew = int(stack.get("total_reward_cr") or 0)
        sig = f"{target.lower()}::{sys_name.lower()}::{m_count}::{rew}"
        with self._lock:
            if sig in self._announced_massacre_stacks:
                return None
            self._announced_massacre_stacks.add(sig)

        rew_str = format_credits(rew)
        sys_part = f" in {sys_name}" if sys_name else ""
        msg = (
            f"Massacre stack complete: all {m_count} missions against {target}{sys_part} "
            f"are ready to turn in for {rew_str}."
        )
        return self._emit_callout(
            game_id=game_id,
            category="massacre_ready",
            preferred_roles=("tactical", "combat"),
            text=msg,
            dedup_key=f"massacre_ready:{sig}",
            topic_hint=f"tactical combat massacre missions complete {target} {sys_name}".strip(),
        )

    def emit_neutron_refuel_inserted(
        self,
        game_id: str,
        info: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Emits a concise Navigation Officer callout when a live-fuel refuel stop is spliced into the Neutron Highway."""
        if not isinstance(info, dict):
            return None
        sys_name = str(info.get("system") or "").strip()
        if not sys_name:
            return None
        star_cls = str(info.get("star_class") or "KGBFOAM").strip()
        next_hop = str(info.get("next_hop") or "").strip()
        fuel_pct = info.get("fuel_pct")
        pct_part = f"Fuel reserves are at {int(round(float(fuel_pct)))}%" if fuel_pct else "Fuel reserves are running low"
        next_part = f" before continuing to {next_hop}" if next_hop else ""
        msg = (
            f"{pct_part}, Commander — I've slotted an on-course Class {star_cls} fuel stop at "
            f"{sys_name} into your route and copied it to your clipboard{next_part}."
        )
        return self._emit_callout(
            game_id=game_id,
            category="neutron_refuel",
            preferred_roles=("navigation", "helmsman", "pilot"),
            text=msg,
            dedup_key=f"neutron_refuel:{sys_name.lower()}:{next_hop.lower()}",
            topic_hint=f"navigation neutron highway fuel scoop refuel {sys_name} {star_cls}".strip(),
        )

    def _handle_docking_denied(
        self,
        game_id: str,
        ev: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Emits a crew callout explaining why DockingDenied occurred on manual docking requests."""
        if self.game_manager is not None:
            last_macro_ts = float(getattr(self.game_manager, "_last_docking_macro_ts", 0.0) or 0.0)
            if last_macro_ts > 0.0 and (time.monotonic() - last_macro_ts) < 8.0:
                return None

        reason_raw = str(ev.get("Reason") or "").strip()
        stn = str(ev.get("StationName") or "").strip()
        stn_txt = f" at {stn}" if stn else ""
        reason_key = re.sub(r"[^a-z0-9]+", "", reason_raw.lower())
        human = _DOCKING_DENIED_REASONS.get(reason_key, reason_raw)
        msg = f"Docking denied{stn_txt} — {human}." if human else f"Docking denied{stn_txt}."
        return self._emit_callout(
            game_id=game_id,
            category="docking_denied",
            preferred_roles=("navigation", "primary"),
            text=msg,
            dedup_key=f"docking_denied:{stn.lower()}:{reason_key or 'generic'}",
            topic_hint="docking station clearance",
        )
