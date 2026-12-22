"""
Planetary Surface Navigation & 2D Exobiology Clonal Colony Radar Projection.

Pure spherical/tangent-plane math and thread-safe waypoint state for Elite Dangerous.
All coordinates, bearings, turn deltas, and radar projections are computed here in Python
so Desktop Bridge (`panel.html`) and Phone Companion (`companion.html`) remain thin renderers.
"""

from __future__ import annotations

import math
import threading
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BODY_RADIUS_M = 1_000_000.0
DEFAULT_ARRIVAL_THRESHOLD_M = 150.0


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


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
    sin_dphi = math.sin(dphi * 0.5)
    sin_dlambda = math.sin(dlambda * 0.5)
    a = sin_dphi * sin_dphi + math.cos(phi1) * math.cos(phi2) * sin_dlambda * sin_dlambda
    a = max(0.0, min(1.0, a))
    return 2.0 * r * math.asin(math.sqrt(a))


def initial_bearing_deg(
    lat1_deg: float,
    lon1_deg: float,
    lat2_deg: float,
    lon2_deg: float,
) -> float:
    """
    Computes initial forward azimuth/bearing in degrees [0.0, 360.0) from
    (lat1_deg, lon1_deg) to (lat2_deg, lon2_deg), where North=0, East=90, South=180, West=270.
    """
    phi1 = math.radians(float(lat1_deg))
    phi2 = math.radians(float(lat2_deg))
    dlambda = math.radians(float(lon2_deg) - float(lon1_deg))
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    if abs(x) < 1e-12 and abs(y) < 1e-12:
        return 0.0
    bearing = math.degrees(math.atan2(y, x))
    return round(bearing % 360.0, 2) % 360.0


def relative_turn_delta_deg(heading_deg: float, bearing_deg: float) -> float:
    """
    Computes signed shortest turn angle in degrees in (-180.0, +180.0] from
    current `heading_deg` toward `bearing_deg` (positive = turn right/starboard,
    negative = turn left/port).
    """
    diff = (float(bearing_deg) - float(heading_deg) + 180.0) % 360.0 - 180.0
    if diff <= -180.0:
        diff += 360.0
    return round(diff, 2)


def project_tangent_plane_m(
    origin_lat: float,
    origin_lon: float,
    target_lat: float,
    target_lon: float,
    radius_m: Optional[float] = None,
) -> Tuple[float, float]:
    """
    Projects `(target_lat, target_lon)` onto a local North-Up tangent plane centered
    at `(origin_lat, origin_lon)` in meters: East = +x, North = +y.
    """
    r = float(radius_m) if (radius_m is not None and float(radius_m) > 0.0) else DEFAULT_BODY_RADIUS_M
    lat0_rad = math.radians(float(origin_lat))
    dlat_rad = math.radians(float(target_lat) - float(origin_lat))
    # Shortest signed longitude difference across +-180 antimeridian
    dlon_deg = ((float(target_lon) - float(origin_lon) + 180.0) % 360.0) - 180.0
    dlon_rad = math.radians(dlon_deg)
    dx_m = r * dlon_rad * math.cos(lat0_rad)
    dy_m = r * dlat_rad
    return round(dx_m, 2), round(dy_m, 2)


class SurfaceNavManager:
    """
    Tracks live planetary surface position/heading/altitude, user-set Lat/Lon waypoints,
    and 2D tangent-plane projection for active Exobiology clonal colony samples.
    """

    def __init__(self, arrival_threshold_m: float = DEFAULT_ARRIVAL_THRESHOLD_M) -> None:
        self._lock = threading.RLock()
        self.arrival_threshold_m = float(arrival_threshold_m)
        self._live: Dict[str, Any] = {
            "lat": None,
            "lon": None,
            "heading": None,
            "altitude": None,
            "planet_radius": None,
            "body": "",
        }
        self._waypoint: Optional[Dict[str, Any]] = None

    def set_waypoint(self, lat: Any, lon: Any, label: str = "") -> Dict[str, Any]:
        lat_f = _safe_float(lat)
        lon_f = _safe_float(lon)
        if lat_f is None or lon_f is None:
            return {"success": False, "error": "Valid numeric latitude and longitude are required."}
        if lat_f < -90.0 or lat_f > 90.0:
            return {"success": False, "error": "Latitude must be between -90 and 90 degrees."}
        if lon_f < -180.0 or lon_f > 180.0:
            return {"success": False, "error": "Longitude must be between -180 and 180 degrees."}
        clean_lbl = str(label or "").strip() or f"{lat_f:.4f}, {lon_f:.4f}"
        with self._lock:
            self._waypoint = {
                "lat": round(lat_f, 6),
                "lon": round(lon_f, 6),
                "label": clean_lbl,
            }
            wp_copy = dict(self._waypoint)
        return {"success": True, "waypoint": wp_copy}

    def clear_waypoint(self) -> Dict[str, Any]:
        with self._lock:
            had_wp = self._waypoint is not None
            self._waypoint = None
        return {"success": True, "cleared": had_wp}

    def update_from_telemetry(
        self,
        event_type: str,
        raw_event: Optional[Dict[str, Any]] = None,
        state_snapshot: Optional[Dict[str, Any]] = None,
    ) -> None:
        ev = raw_event if isinstance(raw_event, dict) else {}
        st = state_snapshot if isinstance(state_snapshot, dict) else {}
        ev_low = str(event_type or ev.get("event") or "").strip().lower()

        if ev_low in ("leavebody", "fsdjump", "carrierjump", "died"):
            with self._lock:
                self._waypoint = None
                self._live["lat"] = None
                self._live["lon"] = None
                self._live["heading"] = None
                self._live["altitude"] = None
                if ev_low in ("fsdjump", "carrierjump"):
                    self._live["planet_radius"] = None
                    self._live["body"] = ""
            return

        raw_st = ev.get("raw_status") if isinstance(ev.get("raw_status"), dict) else {}
        lat = _safe_float(ev.get("Latitude"))
        if lat is None:
            lat = _safe_float(raw_st.get("Latitude"))
        if lat is None:
            lat = _safe_float(st.get("latitude") if "latitude" in st else st.get("Latitude"))

        lon = _safe_float(ev.get("Longitude"))
        if lon is None:
            lon = _safe_float(raw_st.get("Longitude"))
        if lon is None:
            lon = _safe_float(st.get("longitude") if "longitude" in st else st.get("Longitude"))

        heading = _safe_float(ev.get("Heading"))
        if heading is None:
            heading = _safe_float(raw_st.get("Heading"))
        if heading is None:
            heading = _safe_float(st.get("heading") if "heading" in st else st.get("Heading"))

        altitude = _safe_float(ev.get("Altitude"))
        if altitude is None:
            altitude = _safe_float(raw_st.get("Altitude"))
        if altitude is None:
            altitude = _safe_float(st.get("altitude") if "altitude" in st else st.get("Altitude"))

        rad = _safe_float(ev.get("PlanetRadius") or ev.get("Radius"))
        if rad is None:
            rad = _safe_float(raw_st.get("PlanetRadius"))
        if rad is None:
            rad = _safe_float(st.get("planet_radius") if "planet_radius" in st else st.get("PlanetRadius"))

        body = str(
            ev.get("BodyName")
            or raw_st.get("BodyName")
            or st.get("status_body_name")
            or st.get("body")
            or ""
        ).strip()

        with self._lock:
            if lat is not None:
                self._live["lat"] = lat
            elif "latitude" in st and st.get("latitude") is None:
                self._live["lat"] = None
            if lon is not None:
                self._live["lon"] = lon
            elif "longitude" in st and st.get("longitude") is None:
                self._live["lon"] = None
            if heading is not None:
                self._live["heading"] = heading % 360.0
            elif "heading" in st and st.get("heading") is None:
                self._live["heading"] = None
            if altitude is not None:
                self._live["altitude"] = altitude
            elif "altitude" in st and st.get("altitude") is None:
                self._live["altitude"] = None
            if rad is not None and rad > 0:
                self._live["planet_radius"] = rad
            if body:
                self._live["body"] = body

    def build_snapshot(
        self,
        telemetry: Optional[Dict[str, Any]] = None,
        active_sample: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        tel = telemetry if isinstance(telemetry, dict) else {}
        with self._lock:
            lat = _safe_float(tel.get("latitude"))
            if lat is None:
                lat = self._live.get("lat")
            lon = _safe_float(tel.get("longitude"))
            if lon is None:
                lon = self._live.get("lon")
            heading = _safe_float(tel.get("heading"))
            if heading is None:
                heading = self._live.get("heading")
            else:
                heading = heading % 360.0
            altitude = _safe_float(tel.get("altitude"))
            if altitude is None:
                altitude = self._live.get("altitude")
            radius = _safe_float(tel.get("planet_radius"))
            if radius is None or radius <= 0:
                radius = self._live.get("planet_radius")
            if (radius is None or radius <= 0) and isinstance(active_sample, dict):
                radius = _safe_float(active_sample.get("body_radius"))
            body = str(
                tel.get("status_body_name")
                or tel.get("body")
                or self._live.get("body")
                or ""
            ).strip()

            active_surface = (lat is not None and lon is not None)

            wp_out: Optional[Dict[str, Any]] = None
            if self._waypoint is not None:
                wp_lat = float(self._waypoint["lat"])
                wp_lon = float(self._waypoint["lon"])
                wp_out = {
                    "label": self._waypoint["label"],
                    "lat": wp_lat,
                    "lon": wp_lon,
                    "distance_m": None,
                    "bearing_deg": None,
                    "turn_delta_deg": None,
                    "arrived": False,
                }
                if active_surface and lat is not None and lon is not None:
                    dist_m = haversine_distance_m(lat, lon, wp_lat, wp_lon, radius)
                    brg = initial_bearing_deg(lat, lon, wp_lat, wp_lon)
                    wp_out["distance_m"] = round(dist_m, 1)
                    wp_out["bearing_deg"] = round(brg, 1)
                    if heading is not None:
                        wp_out["turn_delta_deg"] = round(relative_turn_delta_deg(heading, brg), 1)
                    wp_out["arrived"] = dist_m <= self.arrival_threshold_m

            radar_out: Optional[Dict[str, Any]] = None
            if isinstance(active_sample, dict):
                samples = list(active_sample.get("samples") or [])
                min_dist = float(active_sample.get("min_distance_m") or 500.0)
                points: List[Dict[str, Any]] = []
                min_seen_dist: Optional[float] = None
                clear_of_all = False
                if active_surface and lat is not None and lon is not None and samples:
                    all_cleared = True
                    for idx, pt in enumerate(samples, start=1):
                        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                            continue
                        s_lat = _safe_float(pt[0])
                        s_lon = _safe_float(pt[1])
                        if s_lat is None or s_lon is None:
                            continue
                        dist_m = haversine_distance_m(lat, lon, s_lat, s_lon, radius)
                        dx_m, dy_m = project_tangent_plane_m(lat, lon, s_lat, s_lon, radius)
                        cleared = dist_m >= min_dist
                        if not cleared:
                            all_cleared = False
                        if min_seen_dist is None or dist_m < min_seen_dist:
                            min_seen_dist = dist_m
                        points.append({
                            "idx": idx,
                            "lat": round(s_lat, 6),
                            "lon": round(s_lon, 6),
                            "dx_m": dx_m,
                            "dy_m": dy_m,
                            "dist_m": round(dist_m, 1),
                            "cleared": cleared,
                        })
                    clear_of_all = bool(points) and all_cleared
                radar_out = {
                    "species": str(active_sample.get("species") or ""),
                    "genus": str(active_sample.get("genus") or ""),
                    "display_name": str(active_sample.get("display_name") or "Biological Sample"),
                    "samples_done": int(active_sample.get("sample_count") or len(samples)),
                    "min_distance_m": round(min_dist, 1),
                    "clear_of_all": clear_of_all,
                    "nearest_margin_m": round(min_seen_dist - min_dist, 1) if min_seen_dist is not None else None,
                    "points": points,
                }

            return {
                "active_surface": active_surface,
                "lat": round(lat, 6) if lat is not None else None,
                "lon": round(lon, 6) if lon is not None else None,
                "heading": round(heading, 1) if heading is not None else None,
                "altitude": round(altitude, 1) if altitude is not None else None,
                "planet_radius": round(radius, 1) if radius is not None else None,
                "body": body,
                "waypoint": wp_out,
                "radar": radar_out,
            }
