"""The AI's tools: the real-world lookups Sardi Sahayak can do.

1. geocode_place      - turn "Barabanki" or "Kashmere Gate bus adda" into a map point
2. winter_conditions  - cold, fog (visibility), smog (PM2.5 -> Indian AQI) for a point
3. find_nearby        - hospitals, pharmacies, night shelters, police near a point
4. plan_safe_trip     - compare routes and departure times by fog, suggest safe stops
5. fog_smog_grid      - a grid of fog + smog forecasts for the web map

Data sources:
- Open-Meteo forecast + air-quality APIs (free, no key). These are FORECAST MODELS.
- Amazon Location Service (places, geocoding, routes).
- shelters.json (official night-shelter list you load yourself).
"""
import json
import re
import os
import datetime as dt
from concurrent.futures import ThreadPoolExecutor

import boto3

from common import (REGION, cache_get, cache_put, http_get_json, haversine_km)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
places = boto3.client("geo-places", region_name=REGION)
routes = boto3.client("geo-routes", region_name=REGION)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

DENSE_FOG_M = 200      # IMD: "dense fog" when visibility < 200 m
VERY_DENSE_FOG_M = 50  # IMD: "very dense fog" when visibility < 50 m


# ------------------------------------------------------------------ helpers
def _now_ist():
    return dt.datetime.now(IST)


def pm25_to_indian_aqi(pm25):
    """Approximate India's National AQI from PM2.5 (24h breakpoints, CPCB).

    Returns (aqi_number, category). It's an estimate from a forecast model.
    """
    if pm25 is None:
        return None, "unknown"
    bps = [(0, 30, 0, 50, "Good"), (30, 60, 51, 100, "Satisfactory"),
           (60, 90, 101, 200, "Moderate"), (90, 120, 201, 300, "Poor"),
           (120, 250, 301, 400, "Very Poor"), (250, 500, 401, 500, "Severe")]
    for lo, hi, alo, ahi, cat in bps:
        if pm25 <= hi:
            aqi = alo + (ahi - alo) * (pm25 - lo) / (hi - lo)
            return int(round(aqi)), cat
    return 500, "Severe"


def fog_label(vis_m):
    if vis_m is None:
        return "unknown"
    if vis_m < VERY_DENSE_FOG_M:
        return "very dense fog"
    if vis_m < DENSE_FOG_M:
        return "dense fog"
    if vis_m < 500:
        return "moderate fog"
    if vis_m < 1000:
        return "mist"
    return "clear"


def cold_label(min_temp_c):
    """Rough IMD-style thresholds for the plains."""
    if min_temp_c is None:
        return "unknown"
    if min_temp_c <= 2:
        return "severe cold wave"
    if min_temp_c <= 4:
        return "cold wave"
    if min_temp_c <= 10:
        return "very cold"
    return "normal"


def _multi_coords(points):
    lats = ",".join(f"{p[0]:.4f}" for p in points)
    lons = ",".join(f"{p[1]:.4f}" for p in points)
    return lats, lons


def _as_list(data):
    return data if isinstance(data, list) else [data]


def fetch_weather(points, days=2):
    """Hourly temperature + visibility for many points in ONE request (cached)."""
    key = "wx2:" + "|".join(f"{a:.2f},{b:.2f}" for a, b in points) + f":{days}"
    cached = cache_get(key)
    if cached:
        return cached
    lats, lons = _multi_coords(points)
    data = http_get_json(FORECAST_URL, {
        "latitude": lats, "longitude": lons,
        "hourly": "temperature_2m,visibility,relative_humidity_2m",
        "daily": "temperature_2m_min,temperature_2m_max",
        "timezone": "Asia/Kolkata", "forecast_days": days,
    })
    out = []
    for d in _as_list(data):
        h = d.get("hourly", {})
        out.append({
            "time": h.get("time", []),
            "temp": h.get("temperature_2m", []),
            "vis": h.get("visibility", []),
            "rh": h.get("relative_humidity_2m", []),
            "daily_min": (d.get("daily", {}) or {}).get("temperature_2m_min", []),
            "daily_max": (d.get("daily", {}) or {}).get("temperature_2m_max", []),
        })
    cache_put(key, out)
    return out


def fetch_air(points, days=2):
    """Hourly PM2.5 for many points in ONE request (cached)."""
    key = "air:" + "|".join(f"{a:.2f},{b:.2f}" for a, b in points) + f":{days}"
    cached = cache_get(key)
    if cached:
        return cached
    lats, lons = _multi_coords(points)
    data = http_get_json(AIR_URL, {
        "latitude": lats, "longitude": lons, "hourly": "pm2_5",
        "timezone": "Asia/Kolkata", "forecast_days": days,
    })
    out = [{"time": d.get("hourly", {}).get("time", []),
            "pm25": d.get("hourly", {}).get("pm2_5", [])} for d in _as_list(data)]
    cache_put(key, out)
    return out


def smog_visibility(vis_m, pm25, rh=None):
    """How far you can really see when fog AND smog are both present.

    Weather models forecast visibility from moisture (fog), but mostly ignore pollution haze.
    We add the light that PM2.5 particles scatter (Koschmieder: visibility = 3.912 / extinction).
    Dry PM2.5 scatters about 3 m2 per gram; in humid winter air the particles swell and scatter
    2-6x more (hygroscopic growth), which is why Delhi's "smog" can cut visibility below 500 m.
    """
    if vis_m is None and pm25 is None:
        return None
    b = 3.912 / max(vis_m if vis_m is not None else 50000, 1)      # fog / weather part
    if pm25:
        r = min(max(rh or 70, 0), 97) / 100
        growth = 1.0 if r < 0.4 else (1 - r) ** -0.6                  # swelling in humid air
        b += 3.0e-6 * growth * pm25                                    # smog part (per metre)
    return round(3.912 / b)


def _hour_index(times, when):
    """Index of the forecast hour closest to `when` (IST datetime)."""
    target = when.strftime("%Y-%m-%dT%H:00")
    if target in times:
        return times.index(target)
    best, best_i = None, 0
    for i, t in enumerate(times):
        try:
            tt = dt.datetime.fromisoformat(t).replace(tzinfo=IST)
        except Exception:
            continue
        diff = abs((tt - when).total_seconds())
        if best is None or diff < best:
            best, best_i = diff, i
    return best_i


# ------------------------------------------------------------------ 1. geocode
def geocode_place(place):
    """Find a place in India. Returns {lat, lon, label} or an error."""
    key = "geo:" + place.strip().lower()
    cached = cache_get(key)
    if cached:
        return cached
    res = places.geocode(QueryText=place, MaxResults=1,
                         Filter={"IncludeCountries": ["IND"]})
    items = res.get("ResultItems", [])
    if not items:
        # Geocode handles addresses; landmarks ("bus adda") work better with text search
        res = places.search_text(QueryText=place, MaxResults=1,
                                 BiasPosition=[78.96, 22.59],  # centre of India
                                 Filter={"IncludeCountries": ["IND"]})
        items = res.get("ResultItems", [])
    if not items:
        return {"error": f"Could not find '{place}' in India. Ask for a nearby town or landmark."}
    it = items[0]
    lon, lat = it["Position"]
    out = {"lat": lat, "lon": lon, "label": it.get("Title") or place}
    cache_put(key, out, seconds=7 * 86400)
    return out


# ------------------------------------------------------------------ 2. conditions
def winter_conditions(lat, lon):
    """Cold, fog and smog for one place, now and over the next 24 hours."""
    pts = [(lat, lon)]
    with ThreadPoolExecutor(2) as ex:
        fw = ex.submit(fetch_weather, pts)
        fa = ex.submit(fetch_air, pts)
        wx, air = fw.result()[0], fa.result()[0]
    now = _now_ist()
    i = _hour_index(wx["time"], now)
    temps = wx["temp"][i:i + 24]
    vis = [v for v in wx["vis"][i:i + 24] if v is not None]
    # hours of dense fog in the next 24h
    fog_hours = [wx["time"][i + k][11:16] for k, v in enumerate(wx["vis"][i:i + 24])
                 if v is not None and v < DENSE_FOG_M]
    j = _hour_index(air["time"], now)
    pm_now = air["pm25"][j] if air["pm25"] else None
    pm_next = [p for p in air["pm25"][j:j + 24] if p is not None]
    aqi_now, aqi_cat = pm25_to_indian_aqi(pm_now)
    aqi_max, aqi_max_cat = pm25_to_indian_aqi(max(pm_next) if pm_next else None)
    tonight_min = min(temps) if temps else None
    return {
        "source": "Open-Meteo forecast models (not live sensors)",
        "temperature_now_c": wx["temp"][i] if wx["temp"] else None,
        "lowest_next_24h_c": tonight_min,
        "cold_status": cold_label(tonight_min),
        "visibility_now_m": wx["vis"][i] if wx["vis"] else None,
        "fog_now": fog_label(wx["vis"][i] if wx["vis"] else None),
        "worst_visibility_next_24h_m": min(vis) if vis else None,
        "dense_fog_hours_next_24h": fog_hours[:12],
        "aqi_now_estimated": aqi_now, "aqi_now_category": aqi_cat,
        "aqi_worst_next_24h": aqi_max, "aqi_worst_category": aqi_max_cat,
    }


# ------------------------------------------------------------------ 3. nearby
_SHELTERS = None
KIND_QUERIES = {
    "hospital": ["hospital"],
    "pharmacy": ["pharmacy", "medical store"],
    "police": ["police station"],
    "fuel": ["petrol pump"],
    "food": ["dhaba", "restaurant"],
    "shelter": ["night shelter", "rain basera", "homeless shelter"],
}


def _load_shelters():
    global _SHELTERS
    if _SHELTERS is None:
        path = os.path.join(os.path.dirname(__file__), "shelters.json")
        try:
            with open(path, encoding="utf-8") as f:
                _SHELTERS = [s for s in json.load(f).get("shelters", [])
                             if s.get("lat") and s.get("lon")]
        except Exception:
            _SHELTERS = []
    return _SHELTERS


def _search(query, lat, lon, radius_m):
    res = places.search_text(QueryText=query, MaxResults=10,
                             Filter={"Circle": {"Center": [lon, lat], "Radius": radius_m}})
    out = []
    for it in res.get("ResultItems", []):
        plon, plat = it["Position"]
        phones = [p.get("Value") for p in (it.get("Contacts") or {}).get("Phones", [])][:1]
        out.append({
            "name": it.get("Title"),
            "address": (it.get("Address") or {}).get("Label"),
            "lat": plat, "lon": plon,
            "distance_km": round(haversine_km(lat, lon, plat, plon), 1),
            "phone": phones[0] if phones else None,
            "source": "Amazon Location Service",
        })
    return out


SHELTER_NAME = re.compile(r"shelter|basera|baseraa|ashray|ashraya|aashray|homeless|night home|"
                          r"आश्रय|रैन|रेन बसेरा|बसेरा", re.I)


def find_nearby(lat, lon, kind="hospital", limit=3, radius_km=10):
    """Closest places of one kind. Shelters come from the official list first."""
    kind = kind if kind in KIND_QUERIES else "hospital"
    key = f"near2:{kind}:{lat:.3f},{lon:.3f}:{radius_km}"
    cached = cache_get(key)
    if cached:
        return cached[:limit]
    results = []
    if kind == "shelter":
        for s in _load_shelters():
            d = haversine_km(lat, lon, s["lat"], s["lon"])
            if d <= max(radius_km, 25):
                results.append({**s, "distance_km": round(d, 1),
                                "source": s.get("source", "official shelter list")})
    for q in KIND_QUERIES[kind]:
        if len(results) >= limit * 2:
            break
        try:
            found = _search(q, lat, lon, int(radius_km * 1000))
        except Exception as e:  # keep going if one search fails
            print("search failed", q, e)
            continue
        if kind == "shelter":
            # Text search is fuzzy ("rain basera" also matches "Rain Tree" restaurant): keep real shelters only.
            found = [r for r in found if SHELTER_NAME.search(r.get("name") or "")]
        results += found
    # remove duplicates (same name close together) and sort by distance
    seen, uniq = set(), []
    for r in sorted(results, key=lambda r: r["distance_km"]):
        k = (r.get("name") or "").lower()[:25]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    cache_put(key, uniq, seconds=6 * 3600)
    return uniq[:limit]


# ------------------------------------------------------------------ 4. safe trip
def _route_options(o, d, depart):
    res = routes.calculate_routes(
        Origin=[o["lon"], o["lat"]], Destination=[d["lon"], d["lat"]],
        TravelMode="Car", MaxAlternatives=2, LegGeometryFormat="Simple",
        DepartureTime=depart.isoformat(timespec="seconds"),
    )
    out = []
    for r in res.get("Routes", []):
        coords = []
        for leg in r.get("Legs", []):
            coords += (leg.get("Geometry") or {}).get("LineString") or []
        summ = r.get("Summary", {})
        labels = [((lbl.get("RouteNumber") or {}).get("Value")
                   or (lbl.get("Name") or {}).get("Value"))
                  for lbl in r.get("MajorRoadLabels", [])]
        out.append({"coords": coords,
                    "distance_km": round(summ.get("Distance", 0) / 1000, 1),
                    "duration_min": round(summ.get("Duration", 0) / 60),
                    "via": ", ".join([l for l in labels if l][:2]) or "main route"})
    return out


def _sample(coords, every_km=10):
    """Points every ~10 km along the route, with how far along each one is."""
    if not coords:
        return []
    total, cum = 0.0, [0.0]
    for a, b in zip(coords, coords[1:]):
        total += haversine_km(a[1], a[0], b[1], b[0])
        cum.append(total)
    samples, next_at = [], 0.0
    for (lon, lat), c in zip(coords, cum):
        if c >= next_at:
            samples.append({"lat": lat, "lon": lon, "km": c,
                            "frac": c / total if total else 0})
            next_at += every_km
    if samples[-1]["frac"] < 1:
        lon, lat = coords[-1]
        samples.append({"lat": lat, "lon": lon, "km": total, "frac": 1.0})
    return samples[:45]


def _score(route, samples, wx, depart, air=None):
    """How far can you see along this route (fog + smog) if you leave at `depart`?"""
    dense_km, worst, segs = 0.0, None, []
    worst_aqi, smog_km = None, 0.0
    step = route["distance_km"] / max(len(samples) - 1, 1)
    first_fog = None
    for n, (s, w) in enumerate(zip(samples, wx)):
        when = depart + dt.timedelta(minutes=route["duration_min"] * s["frac"])
        i = _hour_index(w["time"], when)
        v_fog = w["vis"][i] if w["vis"] else None
        rh = w["rh"][i] if w.get("rh") else None
        pm = None
        if air and n < len(air) and air[n]["pm25"]:
            pm = air[n]["pm25"][_hour_index(air[n]["time"], when)]
        v = smog_visibility(v_fog, pm, rh) if pm else v_fog
        aqi = pm25_to_indian_aqi(pm)[0] if pm is not None else None
        if aqi is not None:
            worst_aqi = aqi if worst_aqi is None else max(worst_aqi, aqi)
        if v is not None and v < DENSE_FOG_M and (v_fog is None or v_fog >= DENSE_FOG_M):
            smog_km += step  # it's the smog, not the fog, that blinds you here
        segs.append({"lat": s["lat"], "lon": s["lon"], "vis_m": v, "aqi": aqi,
                     "at": when.strftime("%H:%M")})
        if v is not None:
            worst = v if worst is None else min(worst, v)
            if v < DENSE_FOG_M:
                dense_km += step
                if first_fog is None:
                    first_fog = s
    return {"dense_fog_km": round(dense_km), "worst_visibility_m": worst,
            "segments": segs, "first_fog": first_fog,
            "worst_aqi": worst_aqi, "smog_blind_km": round(smog_km)}


def pm25_to_aqi_cat(aqi):
    if aqi is None:
        return None
    for lim, cat in ((50, "Good"), (100, "Satisfactory"), (200, "Moderate"), (300, "Poor"), (400, "Very Poor")):
        if aqi <= lim:
            return cat
    return "Severe"


def _verdict(score):
    if score["dense_fog_km"] == 0 and (score["worst_visibility_m"] or 9999) >= 500:
        return "safe"
    if score["dense_fog_km"] <= 15:
        return "caution"
    return "risky"


def plan_safe_trip(origin, destination, depart_iso=None, include_geometry=False):
    """Compare routes and departure times by forecast fog; suggest safe stops."""
    o = origin if isinstance(origin, dict) else geocode_place(origin)
    d = destination if isinstance(destination, dict) else geocode_place(destination)
    if "error" in o or "error" in d:
        return {"error": (o.get("error") or d.get("error"))}
    try:
        depart = dt.datetime.fromisoformat(depart_iso) if depart_iso else _now_ist()
        if depart.tzinfo is None:
            depart = depart.replace(tzinfo=IST)
    except Exception:
        depart = _now_ist()

    opts = _route_options(o, d, depart)
    if not opts:
        return {"error": "No driving route found."}

    # Departure times to compare: as planned, +2h, +4h, +6h, tomorrow 10 AM
    tomorrow_10 = (depart + dt.timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    departures = [depart + dt.timedelta(hours=h) for h in (0, 2, 4, 6)] + [tomorrow_10]

    results = []
    for r in opts:
        samples = _sample(r["coords"])
        pts = [(s["lat"], s["lon"]) for s in samples]
        with ThreadPoolExecutor(2) as ex:
            fw, fa = ex.submit(fetch_weather, pts, 3), ex.submit(fetch_air, pts, 3)
            wx = fw.result()
            try:
                air = fa.result()
            except Exception as e:  # air data is a bonus; fog check still works without it
                print("air fetch failed", e)
                air = None
        planned = _score(r, samples, wx, depart, air)
        best_dep, best_score = depart, planned
        rank = lambda sc: (sc["dense_fog_km"], sc["worst_aqi"] or 0)
        for dep in departures[1:]:
            sc = _score(r, samples, wx, dep, air)
            if rank(sc) < rank(best_score):
                best_dep, best_score = dep, sc
        item = {
            "via": r["via"], "distance_km": r["distance_km"],
            "duration_min": r["duration_min"],
            "dense_fog_km_if_leaving_as_planned": planned["dense_fog_km"],
            "worst_visibility_m": planned["worst_visibility_m"],
            "verdict": _verdict(planned),
            "best_departure": best_dep.strftime("%a %d %b, %I:%M %p"),
            "dense_fog_km_at_best_departure": best_score["dense_fog_km"],
            "smog_blind_km": planned["smog_blind_km"],
            "worst_aqi": planned["worst_aqi"],
            "aqi_category": pm25_to_aqi_cat(planned["worst_aqi"]),
            "worst_aqi_at_best_departure": best_score["worst_aqi"],
        }
        if planned["first_fog"] and planned["first_fog"]["km"] > 5:
            item["fog_starts_after_km"] = round(planned["first_fog"]["km"])
        item["_first_fog"] = planned["first_fog"]
        if include_geometry:
            item["coords"] = r["coords"]
            item["segments"] = planned["segments"]
        results.append(item)

    results.sort(key=lambda x: (x["dense_fog_km_if_leaving_as_planned"], x["duration_min"]))
    best = results[0]

    # Safe places to stop BEFORE the first dense-fog stretch on the best route
    stops = []
    ff = best.get("_first_fog")
    if ff:
        for kind in ("fuel", "food"):
            try:
                stops += find_nearby(ff["lat"], ff["lon"], kind, limit=2, radius_km=8)
            except Exception as e:
                print("stop search failed", e)
    for r in results:
        r.pop("_first_fog", None)

    return {
        "source": "Amazon Location routes + Open-Meteo visibility forecast (forecast, not live)",
        "from": o.get("label"), "to": d.get("label"),
        "planned_departure": depart.strftime("%a %d %b, %I:%M %p"),
        "routes": results,
        "safe_stops_before_fog": stops[:3],
        "driving_tips": "If you must drive in fog: low beam + fog lamps, slow down, keep distance, "
                        "never stop on the carriageway; pull over only at a petrol pump or dhaba.",
    }


# ------------------------------------------------------------------ 5. map grid
def fog_smog_grid(lat, lon, span_deg=1.0, n=7):
    """n x n grid around a point, with 48h hourly visibility and AQI for the map."""
    step = span_deg / (n - 1)
    pts = [(round(lat - span_deg / 2 + r * step, 3), round(lon - span_deg / 2 + c * step, 3))
           for r in range(n) for c in range(n)]
    with ThreadPoolExecutor(2) as ex:
        fw = ex.submit(fetch_weather, pts)
        fa = ex.submit(fetch_air, pts)
        wx, air = fw.result(), fa.result()
    cells = []
    for (plat, plon), w, a in zip(pts, wx, air):
        cells.append({
            "lat": plat, "lon": plon,
            "vis": [smog_visibility(v, p, h) if p else v for v, p, h in
                    zip(w["vis"], a["pm25"] + [None] * len(w["vis"]), (w.get("rh") or []) + [None] * len(w["vis"]))],
            "temp": w["temp"],
            "aqi": [pm25_to_indian_aqi(p)[0] if p is not None else None for p in a["pm25"]],
        })
    return {"times": wx[0]["time"] if wx else [], "cell_deg": step, "cells": cells,
            "source": "Open-Meteo forecast models (not live sensors)"}
