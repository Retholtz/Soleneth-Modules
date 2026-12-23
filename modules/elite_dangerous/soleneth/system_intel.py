"""
core/ed_system_intel.py - Elite Dangerous System Explorer Intel (EDSM + Live Journal Merger)

Provides an Icarus Terminal-style snapshot of the current star system's:
- System metadata (allegiance, government, economy, security, population, coordinates, faction)
- Celestial bodies (stars, planets, moons, landability, gravity, temp, atmosphere, bio/geo signals, materials)
- Orbital stations, planetary ports, and surface settlements grouped with parent bodies

Strictly non-blocking during telemetry polling: returns cached snapshots immediately (0 ms) and
schedules at most one background EDSM + recent-journal fetch per system change.
"""

from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.logger import get_logger
from core.version import APP_VERSION

logger = get_logger("EDSystemIntel")

EDSM_API_V1_URL = "https://www.edsm.net/api-v1"
EDSM_BASE_URL = "https://www.edsm.net/api-system-v1"
SPANSH_DUMP_URL = "https://spansh.co.uk/api/dump"
SPANSH_STATIONS_SEARCH_URL = "https://spansh.co.uk/api/stations/search"
SYSTEM_CACHE_TTL_SEC = 180.0
TRADERS_CACHE_TTL_SEC = 300.0
FAILURE_RETRY_SEC = 30.0
DEFAULT_JOURNAL_GLOB = os.path.join("%USERPROFILE%", "Saved Games", "Frontier Developments", "Elite Dangerous", "Journal.*.log")

_KNOWN_BIO_GENERA: Tuple[str, ...] = (
    "Stratum",
    "Bacterium",
    "Tussock",
    "Frutexa",
    "Fonticulua",
    "Clypeus",
    "Concha",
    "Recepta",
    "Aleoida",
    "Cactoida",
    "Osseus",
    "Tubus",
    "Fumerola",
    "Electricae",
    "Fungoida",
    "Anemone",
)

_BIO_CODE_OVERRIDES: Dict[str, str] = {
    "amphora": "Amphora Plant",
    "anemone": "Luteolum Anemone",
    "bark": "Bark Mounds",
    "braintree": "Brain Trees",
    "brain_tree": "Brain Trees",
    "crystal": "Crystalline Shards",
    "shrooms": "Fungal Gourds",
    "tube": "Sinuous Tubers",
    "sinuous": "Sinuous Tubers",
    "barnacle": "Thargoid Barnacles",
    "lagrange": "Lagrange Cloud",
}


def _humanize_bio_name(raw: Any) -> str:
    """Converts internal ED Codex / exobiology codes (e.g. '$Codex_Ent_Stratum_07_Name;' or 'ex_frutexa_01') to clean names."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "$" not in s and ";" not in s and "_" not in s:
        return s

    cleaned = s.lstrip("$").rstrip(";").strip()
    low = cleaned.lower()

    for genus in _KNOWN_BIO_GENERA:
        g_low = genus.lower()
        if re.search(rf"(?:^|[_\s]){re.escape(g_low)}(?:$|[_\s\d])", low):
            m = re.search(rf"{re.escape(g_low)}[_ ]+([a-z]+)", low)
            if m and m.group(1) not in ("genus", "name", "ent", "codex", "type", "species"):
                epithet = m.group(1).capitalize()
                return f"{genus} {epithet}"
            return genus

    for token, label in _BIO_CODE_OVERRIDES.items():
        if token in low:
            return label

    # Strip known Codex / bio code scaffolding and clean remaining tokens
    stripped = re.sub(r"^(?:codex_ent|codex|ex|bio)_+", "", low)
    stripped = re.sub(r"_(?:genus_name|species_name|name|genus|species|ent)$", "", stripped)
    parts = [p for p in re.split(r"[_\s]+", stripped) if p and not p.isdigit() and p not in ("name", "genus", "ent", "codex", "ex")]
    if parts:
        return " ".join(p.capitalize() for p in parts)
    return cleaned.replace("_", " ").strip()


def _default_edsm_fetch(endpoint: str, system_name: str, timeout_sec: float = 5.0) -> Any:
    """HTTPS-only GET helper for EDSM public system endpoints."""
    ep = str(endpoint or "").strip().lower()
    if ep == "system":
        qs = urllib.parse.urlencode({"systemName": system_name, "showInformation": 1, "showCoordinates": 1, "showId": 1})
        url = f"{EDSM_API_V1_URL}/system?{qs}"
    else:
        qs = urllib.parse.urlencode({"systemName": system_name})
        url = f"{EDSM_BASE_URL}/{ep}?{qs}"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "www.edsm.net":
        raise ValueError(f"Blocked non-EDSM HTTPS URL: {url}")
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": f"Soleneth/{APP_VERSION} (EDSystemIntel)"},
    )
    with urllib.request.urlopen(req, timeout=max(2.0, min(15.0, float(timeout_sec)))) as resp:
        raw = resp.read(6_000_000).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _default_spansh_fetch(id64: int, timeout_sec: float = 6.0) -> Any:
    """HTTPS-only GET helper for Spansh EDDN-fed system dumps by numeric id64."""
    clean_id = int(id64)
    url = f"{SPANSH_DUMP_URL}/{clean_id}"
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "spansh.co.uk":
        raise ValueError(f"Blocked non-Spansh HTTPS URL: {url}")
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": f"Soleneth/{APP_VERSION} (EDSystemIntel)"},
    )
    with urllib.request.urlopen(req, timeout=max(2.0, min(15.0, float(timeout_sec)))) as resp:
        raw = resp.read(8_000_000).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _resolve_journal_files(journal_paths: Optional[List[str]] = None, max_files: int = 12) -> List[str]:
    patterns = [DEFAULT_JOURNAL_GLOB] if journal_paths is None else list(journal_paths)
    found: List[str] = []
    for pat in patterns:
        expanded = os.path.expandvars(os.path.expanduser(str(pat or "").strip()))
        if not expanded:
            continue
        if os.path.isfile(expanded):
            found.append(expanded)
        else:
            found.extend(glob.glob(expanded))
    uniq = sorted({os.path.abspath(p) for p in found if os.path.isfile(p)}, reverse=True)
    return uniq[: max(1, int(max_files))]


def _normalize_station_record(st: Dict[str, Any], source: str = "edsm") -> Optional[Dict[str, Any]]:
    name = str(st.get("name") or st.get("StationName") or "").strip()
    if not name:
        return None
    raw_type = str(st.get("type") or st.get("StationType") or "Station").strip()
    body_obj = st.get("body") if isinstance(st.get("body"), dict) else {}
    body_name = str(body_obj.get("name") or st.get("BodyName") or st.get("bodyName") or "").strip()

    economy = str(
        st.get("economy")
        or st.get("primaryEconomy")
        or st.get("StationEconomy_Localised")
        or st.get("StationEconomy")
        or ""
    ).strip()
    sec_econ = str(st.get("secondEconomy") or st.get("secondaryEconomy") or "").strip()
    if economy and sec_econ and sec_econ.lower() != "none":
        economy = f"{economy} / {sec_econ}"

    allegiance = str(st.get("allegiance") or st.get("StationAllegiance") or "").strip()
    government = str(st.get("government") or st.get("StationGovernment_Localised") or st.get("StationGovernment") or "").strip()
    dist_ls = st.get("distanceToArrival")
    if dist_ls is None:
        dist_ls = st.get("DistFromStarLS")

    max_pad = str(st.get("maxLandingPadSize") or st.get("LandingPadSize") or "").strip().upper()
    if not max_pad:
        # Infer from journal LandingPads or Spansh landingPads dict or facility type
        lpads = st.get("LandingPads") if isinstance(st.get("LandingPads"), dict) else st.get("landingPads")
        if isinstance(lpads, dict):
            if (lpads.get("Large") or lpads.get("large") or 0) > 0:
                max_pad = "L"
            elif (lpads.get("Medium") or lpads.get("medium") or 0) > 0:
                max_pad = "M"
            elif (lpads.get("Small") or lpads.get("small") or 0) > 0:
                max_pad = "S"
        elif any(k in raw_type.lower() for k in ("coriolis", "orbis", "ocellus", "asteroid", "carrier", "mega", "planetary port")):
            max_pad = "L"
        elif "outpost" in raw_type.lower():
            max_pad = "M"

    services = st.get("otherServices") or st.get("StationServices") or st.get("services") or []
    clean_services: List[str] = []
    if isinstance(services, list):
        for s in services:
            if isinstance(s, dict):
                s_lbl = str(s.get("name") or s.get("service") or "").strip()
            else:
                s_lbl = str(s).strip()
            s_lbl = s_lbl.replace("_", " ").strip()
            if s_lbl and s_lbl not in clean_services:
                clean_services.append(s_lbl)

    is_settlement = (
        "settlement" in raw_type.lower()
        or "odyssey" in raw_type.lower()
        or "surface" in raw_type.lower()
        or source == "settlement_journal"
    )
    is_planetary = is_settlement or "planetary" in raw_type.lower() or "outpost" in raw_type.lower() and bool(body_name)

    return {
        "id": f"station:{name.lower()}",
        "kind": "settlement" if is_settlement else "station",
        "name": name,
        "type": raw_type or ("Settlement" if is_settlement else "Station"),
        "body_name": body_name,
        "distance_ls": round(float(dist_ls), 1) if isinstance(dist_ls, (int, float)) else None,
        "max_pad": max_pad or "",
        "allegiance": allegiance,
        "government": government,
        "economy": economy,
        "services": clean_services[:20],
        "is_settlement": is_settlement,
        "is_planetary": is_planetary,
        "latitude": st.get("Latitude"),
        "longitude": st.get("Longitude"),
        "source": source,
    }


def _normalize_body_record(b: Dict[str, Any], source: str = "edsm") -> Optional[Dict[str, Any]]:
    name = str(b.get("name") or b.get("BodyName") or "").strip()
    if not name:
        return None
    btype = str(b.get("type") or ("Star" if b.get("StarType") else ("Planet" if b.get("PlanetClass") else "Body"))).strip()
    subtype = str(
        b.get("subType")
        or b.get("StarType")
        or b.get("PlanetClass")
        or ("Star" if btype.lower() == "star" else "Body")
    ).strip()
    dist_ls = b.get("distanceToArrival")
    if dist_ls is None:
        dist_ls = b.get("DistanceFromArrivalLS")

    # Gravity: EDSM already returns Earth G; ED Journal `SurfaceGravity` is m/s^2 (divide by 9.80665)
    gravity_g = b.get("gravity")
    if gravity_g is None and isinstance(b.get("SurfaceGravity"), (int, float)):
        gravity_g = float(b["SurfaceGravity"]) / 9.80665

    temp_k = b.get("surfaceTemperature")
    if temp_k is None:
        temp_k = b.get("SurfaceTemperature")

    radius_km = b.get("radius")
    if radius_km is None and isinstance(b.get("Radius"), (int, float)):
        radius_km = float(b["Radius"]) / 1000.0

    landable = b.get("isLandable")
    if landable is None:
        landable = bool(b.get("Landable", False))

    atmo = str(b.get("atmosphereType") or b.get("Atmosphere") or b.get("AtmosphereType") or "").strip()
    if atmo.lower() in ("none", "no atmosphere"):
        atmo = "No Atmosphere"

    volcanism = str(b.get("volcanismType") or b.get("Volcanism") or "").strip()
    terraform = str(b.get("terraformingState") or b.get("TerraformState") or "").strip()
    spectral = str(b.get("spectralClass") or b.get("StarType") or "").strip()

    # Materials dict or list
    materials_out: List[Dict[str, Any]] = []
    raw_mats = b.get("materials") or b.get("Materials")
    if isinstance(raw_mats, dict):
        for mk, mv in raw_mats.items():
            try:
                materials_out.append({"name": str(mk).title(), "pct": round(float(mv), 2)})
            except (TypeError, ValueError):
                pass
    elif isinstance(raw_mats, list):
        for m in raw_mats:
            if isinstance(m, dict) and m.get("Name"):
                try:
                    materials_out.append({
                        "name": str(m.get("Name_Localised") or m.get("Name")).title(),
                        "pct": round(float(m.get("Percent") or 0.0), 2),
                    })
                except (TypeError, ValueError):
                    pass
    materials_out.sort(key=lambda x: -x["pct"])

    # Composition (Ice, Rock, Metal) from Journal or EDSM
    comp_out: Dict[str, float] = {}
    raw_comp = b.get("solidComposition") or b.get("Composition")
    if isinstance(raw_comp, dict):
        for ck, cv in raw_comp.items():
            try:
                val = float(cv)
                if val > 0:
                    comp_out[str(ck).title()] = round(val * 100.0 if val <= 1.0 else val, 1)
            except (TypeError, ValueError):
                pass

    rings = []
    for rg in (b.get("rings") or b.get("Rings") or []):
        if isinstance(rg, dict) and (rg.get("name") or rg.get("Name")):
            r_in = rg.get("InnerRad")
            r_out = rg.get("OuterRad")
            if r_in is None and isinstance(rg.get("innerRadius"), (int, float)):
                r_in = float(rg["innerRadius"]) * 1000.0
            if r_out is None and isinstance(rg.get("outerRadius"), (int, float)):
                r_out = float(rg["outerRadius"]) * 1000.0
            rings.append({
                "name": str(rg.get("name") or rg.get("Name")),
                "class": str(rg.get("type") or rg.get("RingClass") or "").replace("eRingClass_", ""),
                "inner_rad_m": float(r_in) if isinstance(r_in, (int, float)) else None,
                "outer_rad_m": float(r_out) if isinstance(r_out, (int, float)) else None,
            })

    parents = b.get("parents") or b.get("Parents") or []
    is_moon = False
    parent_body_id = None
    if isinstance(parents, list) and parents and isinstance(parents[0], dict):
        first_parent_key = next(iter(parents[0].keys()), "")
        is_moon = first_parent_key.lower() == "planet"
        raw_pid = next(iter(parents[0].values()), None)
        if isinstance(raw_pid, int):
            parent_body_id = raw_pid

    orb_sec = None
    if isinstance(b.get("OrbitalPeriod"), (int, float)):
        orb_sec = float(b["OrbitalPeriod"])
    elif isinstance(b.get("orbitalPeriod"), (int, float)):
        # EDSM orbitalPeriod is in Earth days
        orb_sec = float(b["orbitalPeriod"]) * 86400.0

    ecc = None
    if isinstance(b.get("Eccentricity"), (int, float)):
        ecc = float(b["Eccentricity"])
    elif isinstance(b.get("orbitalEccentricity"), (int, float)):
        ecc = float(b["orbitalEccentricity"])

    sma_m = None
    if isinstance(b.get("SemiMajorAxis"), (int, float)):
        sma_m = float(b["SemiMajorAxis"])
    elif isinstance(b.get("semiMajorAxis"), (int, float)):
        raw_sma = float(b["semiMajorAxis"])
        # EDSM semiMajorAxis is in AU (< 10000); Spansh/Journal may be in meters
        sma_m = raw_sma * 1.495978707e11 if raw_sma < 10_000.0 else raw_sma

    bio_signals = 0
    geo_signals = 0
    bio_species: List[str] = []
    signals_detail: List[str] = []
    raw_sig = b.get("signals")
    if isinstance(raw_sig, dict):
        sig_map = raw_sig.get("signals") if isinstance(raw_sig.get("signals"), dict) else {}
        for sk, sv in sig_map.items():
            try:
                cnt = int(sv or 0)
            except (TypeError, ValueError):
                cnt = 0
            if cnt <= 0:
                continue
            sk_str = str(sk or "")
            if "biological" in sk_str.lower():
                bio_signals = max(bio_signals, cnt)
            elif "geological" in sk_str.lower():
                geo_signals = max(geo_signals, cnt)
            clean_lbl = sk_str.replace("$SAA_SignalType_", "").rstrip(";").strip() or "Signal"
            entry = f"{clean_lbl}: {cnt}"
            if entry not in signals_detail:
                signals_detail.append(entry)
        for gen in (raw_sig.get("genuses") or []):
            raw_g = str(gen.get("name") or gen.get("genus") or "") if isinstance(gen, dict) else str(gen or "")
            gname = _humanize_bio_name(raw_g)
            if gname and gname not in bio_species:
                bio_species.append(gname)

    raw_wf = b.get("WasFootfalled") if "WasFootfalled" in b else b.get("wasFootfalled")
    was_footfalled = bool(raw_wf) if isinstance(raw_wf, bool) else None

    return {
        "id": f"body:{name.lower()}",
        "kind": "star" if (btype.lower() == "star" or bool(b.get("StarType"))) else ("moon" if is_moon else "planet"),
        "name": name,
        "type": btype,
        "subtype": subtype,
        "spectral_class": spectral,
        "distance_ls": round(float(dist_ls), 1) if isinstance(dist_ls, (int, float)) else None,
        "landable": bool(landable),
        "gravity_g": round(float(gravity_g), 2) if isinstance(gravity_g, (int, float)) else None,
        "temp_k": int(round(float(temp_k))) if isinstance(temp_k, (int, float)) else None,
        "radius_km": int(round(float(radius_km))) if isinstance(radius_km, (int, float)) else None,
        "atmosphere": atmo,
        "volcanism": volcanism,
        "terraform_state": terraform,
        "was_footfalled": was_footfalled,
        "bio_signals": bio_signals,
        "geo_signals": geo_signals,
        "bio_species": bio_species,
        "signals_detail": signals_detail,
        "materials": materials_out[:12],
        "composition": comp_out,
        "rings": rings,
        "body_id": b.get("bodyId") if b.get("bodyId") is not None else b.get("BodyID"),
        "parent_body_id": parent_body_id,
        "orbital_period_sec": round(orb_sec, 1) if orb_sec is not None else None,
        "eccentricity": round(ecc, 4) if ecc is not None else None,
        "semi_major_axis_m": sma_m,
        "anomalies": [],
        "source": source,
    }


def annotate_body_bio_value(body: Dict[str, Any], system_population: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    Computes local exobiology species candidates and Vista Genomics base / First Footfall
    payout estimates for a normalized body dict without any network calls.
    """
    if not isinstance(body, dict):
        return None
    bio_count = int(body.get("bio_signals") or 0)
    bio_species = [str(s).strip() for s in (body.get("bio_species") or []) if str(s or "").strip()]
    if bio_count <= 0 and not bio_species:
        return None

    try:
        from .callouts import (
            MIN_HIGH_VALUE_BIO_CR,
            estimate_species_value,
            format_credits,
            predict_high_value_bio,
        )
    except Exception:
        return None

    grav_g = body.get("gravity_g")
    surface_gravity_ms2 = (float(grav_g) * 9.80665) if isinstance(grav_g, (int, float)) else None
    pred_input = {
        "PlanetClass": body.get("subtype") or body.get("type") or "",
        "AtmosphereType": body.get("atmosphere") or "",
        "Volcanism": body.get("volcanism") or "",
        "SurfaceTemperature": body.get("temp_k"),
        "SurfaceGravity": surface_gravity_ms2,
    }
    raw_preds = predict_high_value_bio(
        pred_input,
        reported_genuses=bio_species or None,
        min_value_cr=0,
    )
    predicted_high_value: List[Dict[str, Any]] = []
    for cand in raw_preds:
        base_cr = int(cand.get("value") or 0)
        ff_cr = base_cr * 5
        predicted_high_value.append({
            "species": str(cand.get("species") or ""),
            "genus": str(cand.get("genus") or ""),
            "base_cr": base_cr,
            "first_footfall_cr": ff_cr,
            "base_display": format_credits(base_cr),
            "ff_display": format_credits(ff_cr),
        })
    predicted_high_value.sort(key=lambda c: -c["base_cr"])

    confirmed_species_values: List[Dict[str, Any]] = []
    for sp in bio_species:
        base_cr = int(estimate_species_value(sp))
        ff_cr = base_cr * 5
        confirmed_species_values.append({
            "name": sp,
            "base_cr": base_cr,
            "first_footfall_cr": ff_cr,
            "base_display": format_credits(base_cr),
            "ff_display": format_credits(ff_cr),
        })
    confirmed_species_values.sort(key=lambda c: -c["base_cr"])

    max_base_candidates = [c["base_cr"] for c in predicted_high_value] + [c["base_cr"] for c in confirmed_species_values]
    max_single_base_cr = max(max_base_candidates) if max_base_candidates else 0
    max_single_ff_cr = max_single_base_cr * 5
    worth_scanning = (
        any(c["base_cr"] >= MIN_HIGH_VALUE_BIO_CR for c in predicted_high_value)
        or any(c["base_cr"] >= MIN_HIGH_VALUE_BIO_CR for c in confirmed_species_values)
    )
    tier = "high_value" if worth_scanning else "low_to_moderate"
    raw_wf = body.get("was_footfalled")
    sys_populated = False
    if system_population is not None:
        try:
            sys_populated = int(system_population) > 0
        except (TypeError, ValueError):
            sys_populated = False
    if sys_populated:
        first_footfall_eligible: Optional[bool] = False
    else:
        first_footfall_eligible = (not raw_wf) if isinstance(raw_wf, bool) else None

    if worth_scanning:
        high_cands = [c for c in predicted_high_value if c["base_cr"] >= MIN_HIGH_VALUE_BIO_CR][:2]
        if not high_cands:
            high_cands = [
                {"species": c["name"], "base_display": c["base_display"], "ff_display": c["ff_display"]}
                for c in confirmed_species_values if c["base_cr"] >= MIN_HIGH_VALUE_BIO_CR
            ][:2]
        if first_footfall_eligible is True:
            cand_parts = [f"{c['species']} (~{c['base_display']} base / ~{c['ff_display']} w/ First Footfall)" for c in high_cands]
        else:
            cand_parts = [f"{c['species']} (~{c['base_display']} regular)" for c in high_cands]
        summary = f"High-value candidate: {', '.join(cand_parts)}."
    else:
        thresh_txt = format_credits(MIN_HIGH_VALUE_BIO_CR)
        summary = (
            f"No high-value (>={thresh_txt} base) exobiology species predicted for this body's class, "
            "atmosphere, and surface temperature (likely routine 1M–4M Cr base genera"
            + ("; 5x with First Footfall)." if first_footfall_eligible is True else ").")
        )

    return {
        "worth_scanning": worth_scanning,
        "tier": tier,
        "first_footfall_eligible": first_footfall_eligible,
        "predicted_high_value": predicted_high_value,
        "confirmed_species_values": confirmed_species_values,
        "max_single_base_cr": max_single_base_cr,
        "max_single_ff_cr": max_single_ff_cr,
        "summary": summary,
    }


def build_system_bio_summary(bodies_list: List[Dict[str, Any]], system_population: Optional[int] = None) -> Dict[str, Any]:
    """
    Aggregates per-body exobiology predictions into a compact system-wide `bio_summary`
    and attaches `bio_value_estimate` onto any body with biological signals or species.
    """
    total_bio_bodies = 0
    total_bio_signals = 0
    high_value_bodies: List[Dict[str, Any]] = []
    other_bio_bodies: List[Dict[str, Any]] = []

    try:
        from .callouts import MIN_HIGH_VALUE_BIO_CR, format_credits
    except Exception:
        MIN_HIGH_VALUE_BIO_CR = 7_000_000
        def format_credits(amt: int) -> str:
            return f"{amt} Cr"

    for b in (bodies_list or []):
        if not isinstance(b, dict):
            continue
        bio_cnt = int(b.get("bio_signals") or 0)
        has_sp = bool(b.get("bio_species"))
        if bio_cnt <= 0 and not has_sp:
            continue
        total_bio_bodies += 1
        total_bio_signals += max(bio_cnt, len(b.get("bio_species") or []))

        est = b.get("bio_value_estimate")
        if not isinstance(est, dict) or system_population is not None:
            recomputed = annotate_body_bio_value(b, system_population=system_population)
            if recomputed is not None:
                est = recomputed
                b["bio_value_estimate"] = est
        if not isinstance(est, dict):
            continue

        common_row = {
            "body": b.get("name"),
            "bio_signals": bio_cnt,
            "distance_ls": b.get("distance_ls"),
            "subtype": b.get("subtype"),
            "atmosphere": b.get("atmosphere"),
            "temp_k": b.get("temp_k"),
            "summary": est.get("summary"),
        }
        if est.get("worth_scanning"):
            preds = est.get("predicted_high_value") or []
            confs = est.get("confirmed_species_values") or []
            top_cand = preds[0]["species"] if preds else (confs[0]["name"] if confs else None)
            high_value_bodies.append({
                **common_row,
                "first_footfall_eligible": est.get("first_footfall_eligible"),
                "top_candidate": top_cand,
                "max_base_cr": est.get("max_single_base_cr", 0),
                "max_ff_cr": est.get("max_single_ff_cr", 0),
            })
        else:
            other_bio_bodies.append(common_row)

    high_value_bodies.sort(key=lambda r: (-int(r.get("max_base_cr") or 0), float(r.get("distance_ls") if r.get("distance_ls") is not None else 9e9)))
    has_high_value_bio = bool(high_value_bodies)

    if total_bio_bodies == 0:
        verdict = "No biological signals detected in this system."
    elif has_high_value_bio:
        best = high_value_bodies[0]
        base_disp = format_credits(int(best.get("max_base_cr") or 0))
        ff_disp = format_credits(int(best.get("max_ff_cr") or 0))
        if best.get("first_footfall_eligible") is True:
            cand_txt = f" ({best['top_candidate']}, ~{base_disp} base / ~{ff_disp} w/ First Footfall)" if best.get("top_candidate") else ""
        else:
            cand_txt = f" ({best['top_candidate']}, ~{base_disp} regular)" if best.get("top_candidate") else ""
        verdict = f"Yes — {len(high_value_bodies)} high-value biological target(s) found; top pick is {best['body']}{cand_txt}."
    else:
        thresh_txt = format_credits(MIN_HIGH_VALUE_BIO_CR)
        verdict = (
            f"No high-value (>={thresh_txt} base) exobiology candidates predicted across {total_bio_bodies} body/bodies "
            "based on current body class, atmosphere, and surface temperature."
        )

    return {
        "total_bio_bodies": total_bio_bodies,
        "total_bio_signals": total_bio_signals,
        "has_high_value_bio": has_high_value_bio,
        "high_value_bodies": high_value_bodies,
        "other_bio_bodies": other_bio_bodies,
        "verdict": verdict,
    }


def _extract_journal_system_data(star_system: str, journal_files: List[str]) -> Dict[str, Any]:
    """Scans recent journal files for system info, body scans, bio/geo signals, stations, & settlements."""
    sys_low = star_system.strip().lower()
    sys_info: Dict[str, Any] = {}
    bodies_by_name: Dict[str, Dict[str, Any]] = {}
    stations_by_name: Dict[str, Dict[str, Any]] = {}
    signals_by_body: Dict[str, Dict[str, Any]] = {}
    organics_by_body: Dict[str, List[str]] = {}
    total_bodies_fss: Optional[int] = None
    system_address: Optional[int] = None

    # Read chronological (oldest of the recent slice first so newest events win cleanly)
    for fp in reversed(journal_files):
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue

        cur_file_sys = ""
        for raw in lines:
            raw_s = raw.strip()
            if not raw_s or raw_s[0] != "{":
                continue
            try:
                ev = json.loads(raw_s)
            except Exception:
                continue
            ev_name = str(ev.get("event") or "")
            ev_sys = str(ev.get("StarSystem") or "").strip()
            if ev_name in ("Location", "FSDJump", "CarrierJump") and ev_sys:
                cur_file_sys = ev_sys

            active_sys = ev_sys or cur_file_sys
            if active_sys.lower() != sys_low:
                continue

            if ev_name in ("Location", "FSDJump", "CarrierJump"):
                if isinstance(ev.get("SystemAddress"), int) and ev["SystemAddress"] > 0:
                    system_address = int(ev["SystemAddress"])
                if ev.get("SystemAllegiance"):
                    sys_info["allegiance"] = str(ev["SystemAllegiance"])
                if ev.get("SystemGovernment_Localised") or ev.get("SystemGovernment"):
                    sys_info["government"] = str(ev.get("SystemGovernment_Localised") or ev.get("SystemGovernment"))
                if ev.get("SystemEconomy_Localised") or ev.get("SystemEconomy"):
                    econ = str(ev.get("SystemEconomy_Localised") or ev.get("SystemEconomy"))
                    sec_econ = str(ev.get("SystemSecondEconomy_Localised") or ev.get("SystemSecondEconomy") or "")
                    if sec_econ and sec_econ.lower() != "none":
                        econ = f"{econ} / {sec_econ}"
                    sys_info["economy"] = econ
                if ev.get("SystemSecurity_Localised") or ev.get("SystemSecurity"):
                    sys_info["security"] = str(ev.get("SystemSecurity_Localised") or ev.get("SystemSecurity"))
                if isinstance(ev.get("Population"), int):
                    sys_info["population"] = ev["Population"]
                if isinstance(ev.get("SystemFaction"), dict) and ev["SystemFaction"].get("Name"):
                    sys_info["controlling_faction"] = str(ev["SystemFaction"]["Name"])
                    if ev["SystemFaction"].get("FactionState"):
                        sys_info["faction_state"] = str(ev["SystemFaction"]["FactionState"])
                if ev.get("ControllingPower"):
                    sys_info["controlling_power"] = str(ev["ControllingPower"])
                if ev.get("PowerplayState"):
                    sys_info["power_state"] = str(ev["PowerplayState"])
                if isinstance(ev.get("StarPos"), list) and len(ev["StarPos"]) == 3:
                    sys_info["coords"] = [round(float(c), 2) for c in ev["StarPos"]]
            elif ev_name == "FSSDiscoveryScan":
                if isinstance(ev.get("BodyCount"), int):
                    total_bodies_fss = ev["BodyCount"]
            elif ev_name == "Scan":
                norm_b = _normalize_body_record(ev, source="journal")
                if norm_b:
                    bodies_by_name[norm_b["name"].lower()] = norm_b
            elif ev_name in ("FSSBodySignals", "SAASignalsFound"):
                bname = str(ev.get("BodyName") or "").strip().lower()
                if bname:
                    bucket = signals_by_body.setdefault(bname, {"bio": 0, "geo": 0, "details": [], "genuses": []})
                    for sig in (ev.get("Signals") or []):
                        if not isinstance(sig, dict):
                            continue
                        stype = str(sig.get("Type") or "")
                        slabel = str(sig.get("Type_Localised") or stype).strip()
                        cnt = int(sig.get("Count") or 0)
                        if "Biological" in stype:
                            bucket["bio"] = max(bucket["bio"], cnt)
                        elif "Geological" in stype:
                            bucket["geo"] = max(bucket["geo"], cnt)
                        if slabel and cnt > 0:
                            entry_str = f"{slabel}: {cnt}"
                            if entry_str not in bucket["details"]:
                                bucket["details"].append(entry_str)
                    for gen in (ev.get("Genuses") or []):
                        if isinstance(gen, dict):
                            glbl = _humanize_bio_name(gen.get("Genus_Localised") or gen.get("Genus") or "")
                            if glbl and glbl not in bucket["genuses"]:
                                bucket["genuses"].append(glbl)
            elif ev_name == "ScanOrganic":
                bname = str(ev.get("BodyName") or ev.get("Body") or "").strip().lower()
                sp = _humanize_bio_name(ev.get("Species_Localised") or ev.get("Species") or ev.get("Genus_Localised") or ev.get("Genus") or "")
                if bname and sp:
                    lst = organics_by_body.setdefault(bname, [])
                    if sp not in lst:
                        lst.append(sp)
            elif ev_name == "Docked":
                norm_s = _normalize_station_record(ev, source="journal")
                if norm_s:
                    stations_by_name[norm_s["name"].lower()] = norm_s
            elif ev_name == "ApproachSettlement":
                norm_set = _normalize_station_record(
                    {
                        "name": ev.get("Name"),
                        "type": "Planetary Settlement",
                        "BodyName": ev.get("BodyName"),
                        "Latitude": ev.get("Latitude"),
                        "Longitude": ev.get("Longitude"),
                    },
                    source="settlement_journal",
                )
                if norm_set:
                    stations_by_name.setdefault(norm_set["name"].lower(), norm_set)
            elif ev_name == "FSSSignalDiscovered" and ev.get("IsStation"):
                sig_name = str(ev.get("SignalName") or ev.get("SignalName_Localised") or "").strip()
                if sig_name:
                    norm_sig_st = _normalize_station_record(
                        {
                            "name": sig_name,
                            "type": str(ev.get("SignalType") or "Station"),
                        },
                        source="journal",
                    )
                    if norm_sig_st:
                        stations_by_name.setdefault(norm_sig_st["name"].lower(), norm_sig_st)

    return {
        "system_info": sys_info,
        "system_address": system_address,
        "bodies": bodies_by_name,
        "stations": stations_by_name,
        "signals": signals_by_body,
        "organics": organics_by_body,
        "total_bodies_fss": total_bodies_fss,
    }


def _natural_body_sort_key(body: Dict[str, Any]) -> Tuple[float, str]:
    dist = body.get("distance_ls")
    return (float(dist) if isinstance(dist, (int, float)) else 9e9, str(body.get("name") or "").lower())


def _default_spansh_traders_fetch(reference_system: str, timeout_sec: float = 6.0) -> Any:
    """HTTPS-only POST search on Spansh EDDN stations endpoint for nearest Material Traders."""
    parsed = urllib.parse.urlparse(SPANSH_STATIONS_SEARCH_URL)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "spansh.co.uk":
        raise ValueError(f"Blocked non-Spansh HTTPS URL: {SPANSH_STATIONS_SEARCH_URL}")
    payload = json.dumps(
        {
            "filters": {
                "services": [{"name": "Material Trader"}],
                "type": {
                    "value": [
                        "Coriolis Starport",
                        "Orbis Starport",
                        "Ocellus Starport",
                        "Asteroid base",
                        "Outpost",
                        "Planetary Port",
                        "Planetary Outpost",
                    ]
                },
                "distance_to_arrival": {"comparison": "<=>", "value": [0, 25000]},
            },
            "sort": [{"distance": {"direction": "asc"}}],
            "size": 45,
            "page": 0,
            "reference_system": str(reference_system or "").strip(),
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        SPANSH_STATIONS_SEARCH_URL,
        data=payload,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": f"Soleneth/{APP_VERSION} (EDSystemIntel)",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=max(2.0, min(15.0, float(timeout_sec)))) as resp:
        raw = resp.read(6_000_000).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _classify_trader_type(economy: str) -> str:
    """Maps station primary economy to Elite Dangerous Material Trader specialty."""
    econ = str(economy or "").strip().lower()
    if any(k in econ for k in ("extraction", "refinery")):
        return "Raw"
    if "industrial" in econ:
        return "Manufactured"
    if any(k in econ for k in ("high tech", "military")):
        return "Encoded"
    return ""


class EDSystemIntelManager:
    """Thread-safe EDSM + Journal System Explorer cache for Elite Dangerous."""

    def __init__(
        self,
        edsm_fetcher: Optional[Callable[[str, str, float], Any]] = None,
        journal_paths: Optional[List[str]] = None,
        spansh_fetcher: Optional[Callable[[int, float], Any]] = None,
        traders_fetcher: Optional[Callable[[str, float], Any]] = None,
    ):
        self._edsm_fetcher = edsm_fetcher or _default_edsm_fetch
        self._spansh_fetcher = spansh_fetcher or _default_spansh_fetch
        self._traders_fetcher = traders_fetcher or _default_spansh_traders_fetch
        self._journal_paths = journal_paths
        self._lock = threading.RLock()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._inflight: set = set()
        self._last_failed: Dict[str, float] = {}
        self._traders_cache: Dict[str, Dict[str, Any]] = {}
        self._traders_inflight: set = set()
        self._traders_last_failed: Dict[str, float] = {}
        self._on_ready_callbacks: List[Callable[[str, Dict[str, Any]], None]] = []

    def register_on_ready_callback(self, cb: Callable[[str, Dict[str, Any]], None]) -> None:
        """Registers a callback invoked as cb(star_system, snapshot) when background intel completes."""
        if not callable(cb):
            return
        with self._lock:
            if cb not in self._on_ready_callbacks:
                self._on_ready_callbacks.append(cb)

    def _notify_ready(self, star_system: str, snapshot: Dict[str, Any]) -> None:
        with self._lock:
            callbacks = list(self._on_ready_callbacks)
        for cb in callbacks:
            try:
                cb(star_system, snapshot)
            except Exception as exc:
                logger.debug(f"[EDSystemIntel] on_ready callback failed for '{star_system}': {exc}")

    def get_cached_system_intel(self, star_system: str) -> Optional[Dict[str, Any]]:
        """0ms read-only lookup returning cached snapshot if present (even if slightly stale)."""
        clean_sys = str(star_system or "").strip()
        if not clean_sys or clean_sys.lower() in ("unknown", "—", "none"):
            return None
        with self._lock:
            cached = self._cache.get(clean_sys.lower())
            if isinstance(cached, dict) and isinstance(cached.get("data"), dict):
                return cached["data"]
        return None

    def build_system_intel_sync(
        self,
        star_system: str,
        adapter_state: Optional[dict] = None,
        fetch_edsm: bool = True,
        system_address: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Synchronously merges EDSM, Spansh (EDDN), and local ED journal scans."""
        clean_sys = str(star_system or "").strip()
        if not clean_sys or clean_sys.lower() in ("unknown", "—", "none"):
            return {"star_system": clean_sys or "Unknown", "bodies": [], "stations": [], "system_info": {}, "source": "standby"}

        jfiles = _resolve_journal_files(self._journal_paths)
        jdata = _extract_journal_system_data(clean_sys, jfiles)

        edsm_sys_info: Dict[str, Any] = {}
        edsm_bodies: Dict[str, Dict[str, Any]] = {}
        edsm_stations: Dict[str, Dict[str, Any]] = {}
        spansh_sys_info: Dict[str, Any] = {}
        spansh_bodies: Dict[str, Dict[str, Any]] = {}
        spansh_stations: Dict[str, Dict[str, Any]] = {}
        edsm_id64: Optional[int] = None
        spansh_body_count: Optional[int] = None

        sources_used: List[str] = []
        if jdata["bodies"] or jdata["stations"] or jdata["system_info"]:
            sources_used.append("Journal")

        if fetch_edsm:
            try:
                sys_raw = self._edsm_fetcher("system", clean_sys, 5.0)
                if isinstance(sys_raw, dict) and sys_raw.get("name"):
                    if isinstance(sys_raw.get("id64"), int) and sys_raw["id64"] > 0:
                        edsm_id64 = int(sys_raw["id64"])
                    info = sys_raw.get("information") if isinstance(sys_raw.get("information"), dict) else {}
                    if info.get("allegiance"):
                        edsm_sys_info["allegiance"] = str(info["allegiance"])
                    if info.get("government"):
                        edsm_sys_info["government"] = str(info["government"])
                    if info.get("economy"):
                        econ = str(info["economy"])
                        se = str(info.get("secondEconomy") or "")
                        if se and se.lower() != "none":
                            econ = f"{econ} / {se}"
                        edsm_sys_info["economy"] = econ
                    if info.get("security"):
                        edsm_sys_info["security"] = str(info["security"])
                    if isinstance(info.get("population"), int):
                        edsm_sys_info["population"] = info["population"]
                    if info.get("faction"):
                        edsm_sys_info["controlling_faction"] = str(info["faction"])
                    if info.get("factionState"):
                        edsm_sys_info["faction_state"] = str(info["factionState"])
                    coords = sys_raw.get("coords") if isinstance(sys_raw.get("coords"), dict) else None
                    if coords and all(k in coords for k in ("x", "y", "z")):
                        edsm_sys_info["coords"] = [round(float(coords["x"]), 2), round(float(coords["y"]), 2), round(float(coords["z"]), 2)]
            except Exception as exc:
                logger.debug(f"[EDSystemIntel] EDSM system lookup failed for '{clean_sys}': {exc}")

            try:
                bodies_raw = self._edsm_fetcher("bodies", clean_sys, 5.0)
                if isinstance(bodies_raw, dict):
                    if not edsm_id64 and isinstance(bodies_raw.get("id64"), int) and bodies_raw["id64"] > 0:
                        edsm_id64 = int(bodies_raw["id64"])
                    if isinstance(bodies_raw.get("bodies"), list):
                        for rb in bodies_raw["bodies"]:
                            if isinstance(rb, dict):
                                nb = _normalize_body_record(rb, source="edsm")
                                if nb:
                                    edsm_bodies[nb["name"].lower()] = nb
            except Exception as exc:
                logger.debug(f"[EDSystemIntel] EDSM bodies lookup failed for '{clean_sys}': {exc}")

            try:
                stations_raw = self._edsm_fetcher("stations", clean_sys, 5.0)
                if isinstance(stations_raw, dict):
                    if not edsm_id64 and isinstance(stations_raw.get("id64"), int) and stations_raw["id64"] > 0:
                        edsm_id64 = int(stations_raw["id64"])
                    if isinstance(stations_raw.get("stations"), list):
                        for rs in stations_raw["stations"]:
                            if isinstance(rs, dict):
                                ns = _normalize_station_record(rs, source="edsm")
                                if ns:
                                    edsm_stations[ns["name"].lower()] = ns
            except Exception as exc:
                logger.debug(f"[EDSystemIntel] EDSM stations lookup failed for '{clean_sys}': {exc}")

            if edsm_sys_info or edsm_bodies or edsm_stations:
                sources_used.insert(0, "EDSM")

            # Query Spansh EDDN system dump using SystemAddress override, Journal SystemAddress, or EDSM
            id64 = (
                int(system_address)
                if isinstance(system_address, int) and system_address > 0
                else None
            ) or jdata.get("system_address") or edsm_id64
            if id64:
                try:
                    sp_raw = self._spansh_fetcher(int(id64), 6.0)
                    sys_obj = sp_raw.get("system") if isinstance(sp_raw, dict) and isinstance(sp_raw.get("system"), dict) else sp_raw
                    if isinstance(sys_obj, dict) and (sys_obj.get("name") or sys_obj.get("bodies") or sys_obj.get("stations")):
                        if isinstance(sys_obj.get("bodyCount"), int):
                            spansh_body_count = sys_obj["bodyCount"]
                        if sys_obj.get("allegiance"):
                            spansh_sys_info["allegiance"] = str(sys_obj["allegiance"])
                        if sys_obj.get("government"):
                            spansh_sys_info["government"] = str(sys_obj["government"])
                        if sys_obj.get("primaryEconomy"):
                            econ = str(sys_obj["primaryEconomy"])
                            se = str(sys_obj.get("secondaryEconomy") or "")
                            if se and se.lower() != "none":
                                econ = f"{econ} / {se}"
                            spansh_sys_info["economy"] = econ
                        if sys_obj.get("security"):
                            spansh_sys_info["security"] = str(sys_obj["security"])
                        if isinstance(sys_obj.get("population"), int):
                            spansh_sys_info["population"] = sys_obj["population"]
                        cf = sys_obj.get("controllingFaction")
                        cf_name = cf.get("name") if isinstance(cf, dict) else (cf if isinstance(cf, str) else "")
                        if cf_name:
                            spansh_sys_info["controlling_faction"] = str(cf_name)
                        if sys_obj.get("controllingPower"):
                            spansh_sys_info["controlling_power"] = str(sys_obj["controllingPower"])
                        if sys_obj.get("powerState"):
                            spansh_sys_info["power_state"] = str(sys_obj["powerState"])
                        coords = sys_obj.get("coords") if isinstance(sys_obj.get("coords"), dict) else None
                        if coords and all(k in coords for k in ("x", "y", "z")):
                            spansh_sys_info["coords"] = [round(float(coords["x"]), 2), round(float(coords["y"]), 2), round(float(coords["z"]), 2)]

                        for rb in (sys_obj.get("bodies") or []):
                            if not isinstance(rb, dict):
                                continue
                            nb = _normalize_body_record(rb, source="spansh_eddn")
                            if nb:
                                spansh_bodies[nb["name"].lower()] = nb
                                for b_st in (rb.get("stations") or []):
                                    if isinstance(b_st, dict):
                                        st_copy = dict(b_st)
                                        if not st_copy.get("bodyName") and not isinstance(st_copy.get("body"), dict):
                                            st_copy["bodyName"] = nb["name"]
                                        ns = _normalize_station_record(st_copy, source="spansh_eddn")
                                        if ns:
                                            spansh_stations[ns["name"].lower()] = ns

                        for rs in (sys_obj.get("stations") or []):
                            if isinstance(rs, dict):
                                ns = _normalize_station_record(rs, source="spansh_eddn")
                                if ns:
                                    spansh_stations[ns["name"].lower()] = ns

                        if spansh_sys_info or spansh_bodies or spansh_stations:
                            if "EDSM" in sources_used:
                                idx_edsm = sources_used.index("EDSM")
                                sources_used.insert(idx_edsm + 1, "Spansh (EDDN)")
                            else:
                                sources_used.insert(0, "Spansh (EDDN)")
                except Exception as exc:
                    logger.debug(f"[EDSystemIntel] Spansh EDDN lookup failed for '{clean_sys}' (id64={id64}): {exc}")

        # Merge EDSM -> Spansh (EDDN) -> Journal (later non-empty fields enrich/override earlier ones)
        merged_sys_info = {**edsm_sys_info, **spansh_sys_info, **jdata["system_info"]}

        def _merge_record_layer(target_map: Dict[str, Dict[str, Any]], layer_map: Dict[str, Dict[str, Any]], tag: str) -> None:
            for k, rec in layer_map.items():
                if k in target_map:
                    base = dict(target_map[k])
                    for fk, fv in rec.items():
                        if fk in ("bio_signals", "geo_signals"):
                            base[fk] = max(int(base.get(fk) or 0), int(fv or 0))
                        elif fk in ("bio_species", "signals_detail") and isinstance(fv, list):
                            merged_lst = list(base.get(fk) or [])
                            for item in fv:
                                if item not in merged_lst:
                                    merged_lst.append(item)
                            base[fk] = merged_lst
                        elif fv not in (None, "", [], {}) or base.get(fk) in (None, "", [], {}):
                            base[fk] = fv
                    base["source"] = tag
                    target_map[k] = base
                else:
                    target_map[k] = rec

        merged_bodies: Dict[str, Dict[str, Any]] = dict(edsm_bodies)
        _merge_record_layer(merged_bodies, spansh_bodies, "Spansh + EDSM")
        _merge_record_layer(merged_bodies, jdata["bodies"], "Merged + Journal")

        # Attach bio/geo signals & organics onto bodies
        for bkey, sig in jdata["signals"].items():
            target = merged_bodies.get(bkey)
            if target:
                target["bio_signals"] = max(target.get("bio_signals", 0), sig.get("bio", 0))
                target["geo_signals"] = max(target.get("geo_signals", 0), sig.get("geo", 0))
                existing_sig = list(target.get("signals_detail") or [])
                for d_item in (sig.get("details") or []):
                    if d_item not in existing_sig:
                        existing_sig.append(d_item)
                target["signals_detail"] = existing_sig
                for g in (sig.get("genuses") or []):
                    if g not in target["bio_species"]:
                        target["bio_species"].append(g)
        for bkey, orgs in jdata["organics"].items():
            target = merged_bodies.get(bkey)
            if target:
                merged_orgs = list(target.get("bio_species") or [])
                for org in orgs:
                    if org not in merged_orgs:
                        merged_orgs.append(org)
                target["bio_species"] = merged_orgs
                target["bio_signals"] = max(target.get("bio_signals", 0), len(merged_orgs))

        merged_stations: Dict[str, Dict[str, Any]] = dict(edsm_stations)
        _merge_record_layer(merged_stations, spansh_stations, "Spansh + EDSM")
        _merge_record_layer(merged_stations, jdata["stations"], "Merged + Journal")

        # Associate stations/settlements onto parent bodies
        stations_list = sorted(merged_stations.values(), key=_natural_body_sort_key)
        stations_by_body: Dict[str, List[Dict[str, Any]]] = {}
        for st in stations_list:
            bname_low = str(st.get("body_name") or "").strip().lower()
            if bname_low:
                stations_by_body.setdefault(bname_low, []).append(st)

        bodies_list = sorted(merged_bodies.values(), key=_natural_body_sort_key)
        body_by_id: Dict[int, Dict[str, Any]] = {}
        for b in bodies_list:
            b["stations"] = stations_by_body.get(b["name"].lower(), [])
            bid = b.get("body_id")
            if isinstance(bid, int):
                body_by_id[bid] = b

        try:
            from .callouts import classify_body_anomalies
        except Exception:
            classify_body_anomalies = None

        if classify_body_anomalies is not None:
            for b in bodies_list:
                pid = b.get("parent_body_id")
                parent_b = body_by_id.get(pid) if isinstance(pid, int) else None
                b["anomalies"] = classify_body_anomalies(b, parent_body=parent_b)

        sys_pop_val = merged_sys_info.get("population") if isinstance(merged_sys_info, dict) else None
        bio_summary = build_system_bio_summary(bodies_list, system_population=sys_pop_val)
        settlements_count = sum(1 for s in stations_list if s.get("is_settlement"))
        orbital_count = len(stations_list) - settlements_count

        return {
            "star_system": clean_sys,
            "system_info": merged_sys_info,
            "body_count": jdata.get("total_bodies_fss") or spansh_body_count or len(bodies_list),
            "known_bodies": len(bodies_list),
            "station_count": orbital_count,
            "settlement_count": settlements_count,
            "bodies": bodies_list,
            "bio_summary": bio_summary,
            "stations": stations_list,
            "source": " + ".join(sources_used) if sources_used else "No data",
            "fetched_at": time.time(),
        }

    def precache_system(
        self,
        star_system: str,
        system_address: Optional[int] = None,
        adapter_state: Optional[dict] = None,
    ) -> bool:
        """
        Preemptively warms the system intel cache in a background thread (e.g. on route plot,
        FSDTarget, or StartJump). Returns True if a background fetch was started.
        """
        clean_sys = str(star_system or "").strip()
        if not clean_sys or clean_sys.lower() in ("unknown", "—", "none"):
            return False

        key = clean_sys.lower()
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and (now - float(cached.get("ts") or 0.0)) < SYSTEM_CACHE_TTL_SEC:
                return False
            last_fail = float(self._last_failed.get(key) or 0.0)
            if (now - last_fail) < FAILURE_RETRY_SEC or key in self._inflight:
                return False
            self._inflight.add(key)

        def _precache_worker() -> None:
            snap: Optional[Dict[str, Any]] = None
            try:
                snap = self.build_system_intel_sync(
                    clean_sys,
                    adapter_state=adapter_state,
                    fetch_edsm=True,
                    system_address=system_address,
                )
                with self._lock:
                    self._cache[key] = {"ts": time.monotonic(), "data": snap}
            except Exception as exc:
                logger.debug(f"[EDSystemIntel] Precache failed for '{clean_sys}': {exc}")
                with self._lock:
                    self._last_failed[key] = time.monotonic()
            finally:
                with self._lock:
                    self._inflight.discard(key)
            if snap is not None:
                self._notify_ready(clean_sys, snap)

        threading.Thread(target=_precache_worker, daemon=True, name="EDSystemIntelPrecache").start()
        return True

    def get_system_intel_nonblocking(
        self,
        star_system: str,
        adapter_state: Optional[dict] = None,
        system_address: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        0ms non-blocking lookup for 2 Hz telemetry polling: returns cached snapshot if fresh
        or kicks off one background refresh thread and returns stale/placeholder immediately.
        """
        clean_sys = str(star_system or "").strip()
        if not clean_sys or clean_sys.lower() in ("unknown", "—", "none"):
            return {
                "star_system": clean_sys or "Unknown",
                "system_info": {},
                "bodies": [],
                "stations": [],
                "source": "standby",
                "loading": False,
            }

        key = clean_sys.lower()
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and (now - float(cached.get("ts") or 0.0)) < SYSTEM_CACHE_TTL_SEC:
                return cached["data"]
            last_fail = float(self._last_failed.get(key) or 0.0)
            in_flight = key in self._inflight

        if not in_flight and (now - last_fail) >= FAILURE_RETRY_SEC:
            with self._lock:
                if key not in self._inflight:
                    self._inflight.add(key)

                    def _worker() -> None:
                        snap: Optional[Dict[str, Any]] = None
                        try:
                            snap = self.build_system_intel_sync(
                                clean_sys,
                                adapter_state=adapter_state,
                                fetch_edsm=True,
                                system_address=system_address,
                            )
                            with self._lock:
                                self._cache[key] = {"ts": time.monotonic(), "data": snap}
                        except Exception as exc:
                            logger.debug(f"[EDSystemIntel] Worker failed for '{clean_sys}': {exc}")
                            with self._lock:
                                self._last_failed[key] = time.monotonic()
                        finally:
                            with self._lock:
                                self._inflight.discard(key)
                        if snap is not None:
                            self._notify_ready(clean_sys, snap)

                    threading.Thread(target=_worker, daemon=True, name="EDSystemIntel").start()

        if cached:
            return cached["data"]
        return {
            "star_system": clean_sys,
            "system_info": {},
            "bodies": [],
            "stations": [],
            "source": "Loading system telemetry...",
            "loading": True,
        }

    def build_material_traders_sync(self, star_system: str) -> Dict[str, Any]:
        """Synchronously fetches and classifies nearest Material Traders via Spansh EDDN search."""
        clean_sys = str(star_system or "").strip()
        if not clean_sys or clean_sys.lower() in ("unknown", "—", "none"):
            return {"reference_system": clean_sys or "Unknown", "source": "standby", "traders": [], "loading": False}

        raw = self._traders_fetcher(clean_sys, 6.0)
        rows = raw.get("results") if isinstance(raw, dict) else []
        traders: List[Dict[str, Any]] = []
        for st in (rows or []):
            if not isinstance(st, dict):
                continue
            name = str(st.get("name") or "").strip()
            if not name:
                continue
            raw_svcs = st.get("services")
            if isinstance(raw_svcs, list):
                svc_names = {
                    str(s.get("name") if isinstance(s, dict) else s or "").strip().lower()
                    for s in raw_svcs
                }
                if "material trader" not in svc_names:
                    continue
            prim_econ = str(st.get("primary_economy") or "").strip()
            sec_econ = str(st.get("secondary_economy") or "").strip()
            trader_type = _classify_trader_type(prim_econ) or _classify_trader_type(sec_econ)
            if not trader_type:
                continue

            full_econ = prim_econ
            if full_econ and sec_econ and sec_econ.lower() != "none":
                full_econ = f"{full_econ} / {sec_econ}"
            elif not full_econ:
                full_econ = sec_econ

            raw_type = str(st.get("type") or "").strip()
            has_large = bool(st.get("has_large_pad"))
            max_pad = "L" if has_large else ("M" if "outpost" in raw_type.lower() or "medium" in str(st.get("max_landing_pad_size") or "").lower() else "M")
            if str(st.get("max_landing_pad_size") or "").strip().upper() in ("L", "M", "S"):
                max_pad = str(st["max_landing_pad_size"]).strip().upper()
            elif has_large or any(k in raw_type.lower() for k in ("coriolis", "orbis", "ocellus", "asteroid", "planetary port")):
                max_pad = "L"

            dist_ly = st.get("distance")
            dist_ls = st.get("distance_to_arrival")
            traders.append({
                "name": name,
                "system": str(st.get("system_name") or "").strip(),
                "type": raw_type or "Station",
                "trader_type": trader_type,
                "economy": full_econ,
                "government": str(st.get("government") or "").strip(),
                "allegiance": str(st.get("allegiance") or "").strip(),
                "max_pad": max_pad,
                "distance_ly": round(float(dist_ly), 2) if isinstance(dist_ly, (int, float)) else 0.0,
                "distance_ls": int(round(float(dist_ls))) if isinstance(dist_ls, (int, float)) else None,
                "is_planetary": "planetary" in raw_type.lower(),
            })

        traders.sort(
            key=lambda x: (
                float(x["distance_ly"]) if isinstance(x.get("distance_ly"), (int, float)) else 9e9,
                int(x["distance_ls"]) if isinstance(x.get("distance_ls"), (int, float)) else 9e9,
                x["name"].lower(),
            )
        )
        return {
            "reference_system": clean_sys,
            "source": "Spansh (EDDN)",
            "traders": traders,
            "loading": False,
            "fetched_at": time.time(),
        }

    def get_material_traders_nonblocking(self, star_system: str) -> Dict[str, Any]:
        """0ms non-blocking lookup for nearest Material Traders (300s cache + background worker)."""
        clean_sys = str(star_system or "").strip()
        if not clean_sys or clean_sys.lower() in ("unknown", "—", "none"):
            return {"reference_system": clean_sys or "Unknown", "source": "standby", "traders": [], "loading": False}

        key = clean_sys.lower()
        now = time.monotonic()
        with self._lock:
            cached = self._traders_cache.get(key)
            if cached and (now - float(cached.get("ts") or 0.0)) < TRADERS_CACHE_TTL_SEC:
                return cached["data"]
            last_fail = float(self._traders_last_failed.get(key) or 0.0)
            in_flight = key in self._traders_inflight

        if not in_flight and (now - last_fail) >= FAILURE_RETRY_SEC:
            with self._lock:
                if key not in self._traders_inflight:
                    self._traders_inflight.add(key)

                    def _worker() -> None:
                        try:
                            snap = self.build_material_traders_sync(clean_sys)
                            with self._lock:
                                self._traders_cache[key] = {"ts": time.monotonic(), "data": snap}
                        except Exception as exc:
                            logger.debug(f"[EDSystemIntel] Material traders lookup failed for '{clean_sys}': {exc}")
                            with self._lock:
                                self._traders_last_failed[key] = time.monotonic()
                        finally:
                            with self._lock:
                                self._traders_inflight.discard(key)

                    threading.Thread(target=_worker, daemon=True, name="EDMaterialTraders").start()

        if cached:
            return cached["data"]
        return {
            "reference_system": clean_sys,
            "source": "Searching Spansh (EDDN)...",
            "traders": [],
            "loading": True,
        }


_ED_SYSTEM_INTEL = EDSystemIntelManager()


def get_ed_system_intel_manager() -> EDSystemIntelManager:
    return _ED_SYSTEM_INTEL
