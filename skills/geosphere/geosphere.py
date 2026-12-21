#!/usr/bin/env python3
"""Read-only GeoSphere Austria weather, warnings & air-quality CLI helper.

Uses Python standard library only (zero third-party deps, zero secrets, zero daemons)
against GeoSphere Austria's public Data Hub API (``dataset.api.hub.geosphere.at/v1``)
and official GeoSphere/ZAMG warning feed (``warnungen.zamg.at/wsapp/api``).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

DATA_HUB_BASE = "https://dataset.api.hub.geosphere.at/v1"
WARNINGS_API_BASE = "https://warnungen.zamg.at/wsapp/api"

DEFAULT_STATION_ID = "11035"
DEFAULT_CITY = "vienna"
DEFAULT_TIMEOUT_S = 15.0

HttpFetcher = Callable[[str, float], dict[str, Any]]


@dataclass(frozen=True)
class CityPreset:
    """Austrian city coordinates and nearest primary TAWES station ID."""

    key: str
    label: str
    lat: float
    lon: float
    station_id: str
    station_name: str


CITY_PRESETS: dict[str, CityPreset] = {
    "vienna": CityPreset(
        key="vienna",
        label="Vienna",
        lat=48.2486,
        lon=16.3564,
        station_id="11035",
        station_name="WIEN/HOHE WARTE",
    ),
    "graz": CityPreset(
        key="graz",
        label="Graz",
        lat=47.0461,
        lon=15.4103,
        station_id="11238",
        station_name="GRAZ/STRASSGANG",
    ),
    "linz": CityPreset(
        key="linz",
        label="Linz",
        lat=48.2964,
        lon=14.2856,
        station_id="11060",
        station_name="LINZ-STADT",
    ),
    "salzburg": CityPreset(
        key="salzburg",
        label="Salzburg",
        lat=47.7911,
        lon=13.0542,
        station_id="11350",
        station_name="SALZBURG-FREISAAL",
    ),
    "innsbruck": CityPreset(
        key="innsbruck",
        label="Innsbruck",
        lat=47.2600,
        lon=11.3842,
        station_id="11320",
        station_name="INNSBRUCK/UNIVERSITAET",
    ),
    "klagenfurt": CityPreset(
        key="klagenfurt",
        label="Klagenfurt",
        lat=46.6483,
        lon=14.3183,
        station_id="11331",
        station_name="KLAGENFURT-FLUGHAFEN",
    ),
    "bregenz": CityPreset(
        key="bregenz",
        label="Bregenz",
        lat=47.4992,
        lon=9.7461,
        station_id="11101",
        station_name="BREGENZ",
    ),
}

_CITY_ALIASES: dict[str, str] = {
    "wien": "vienna",
    "vienna": "vienna",
    "graz": "graz",
    "linz": "linz",
    "salzburg": "salzburg",
    "innsbruck": "innsbruck",
    "klagenfurt": "klagenfurt",
    "bregenz": "bregenz",
}

TAWES_PARAMETERS = ("TL", "TP", "RF", "FF", "FFX", "DD", "P", "PRED", "RR", "SO", "SCHNEE")
NWP_PARAMETERS = ("2t", "2r", "tp", "10u", "10v", "10fg", "tcc", "msl", "sy")
NOWCAST_PARAMETERS = ("t2m", "rh2m", "rr", "ff", "fx", "dd")
CHEM_PARAMETERS = ("no2surf", "o3surf", "pm10surf", "pm25surf")

_WARNING_LEVELS: dict[int, str] = {
    0: "none",
    1: "yellow",
    2: "orange",
    3: "red",
    4: "violet",
}

_AQI_LABELS: dict[int, str] = {
    1: "Very Good",
    2: "Good",
    3: "Moderate",
    4: "Poor",
    5: "Very Poor",
    6: "Extremely Poor",
}

_WEATHER_SYMBOLS: dict[int, str] = {
    1: "Clear",
    2: "Mostly clear",
    3: "Partly cloudy",
    4: "Mostly cloudy",
    5: "Overcast",
    6: "Fog",
    7: "Light rain",
    8: "Rain",
    9: "Heavy rain",
    10: "Light snow",
    11: "Snow",
    12: "Sleet",
    13: "Thunderstorm",
}


class GeoSphereError(RuntimeError):
    """Raised when GeoSphere API requests or payloads fail validation."""


def fetch_json(url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    """Fetch JSON over HTTPS using Python stdlib ``urllib``."""
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "mypai-geosphere-skill/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:240]
        except Exception:
            pass
        raise GeoSphereError(f"HTTP {exc.code} from {url}: {body or exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GeoSphereError(f"Network error calling {url}: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GeoSphereError(f"Invalid JSON returned by {url}: {exc}") from exc
    if not isinstance(data, dict):
        raise GeoSphereError(f"Unexpected non-object JSON payload from {url}")
    return data


def resolve_location(
    *,
    city: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    station_id: str | None = None,
) -> dict[str, Any]:
    """Resolve city preset, explicit coordinates, or TAWES station ID."""
    if (lat is None) ^ (lon is None):
        raise GeoSphereError("Both --lat and --lon must be provided together.")

    preset: CityPreset | None = None
    if city:
        alias = _CITY_ALIASES.get(city.strip().lower())
        if alias is None:
            supported = ", ".join(sorted(CITY_PRESETS))
            raise GeoSphereError(f"Unknown city preset {city!r}. Supported: {supported}")
        preset = CITY_PRESETS[alias]
    elif lat is None and lon is None:
        preset = CITY_PRESETS[DEFAULT_CITY]

    resolved_lat = float(lat) if lat is not None else (preset.lat if preset else 48.2486)
    resolved_lon = float(lon) if lon is not None else (preset.lon if preset else 16.3564)
    if not (
        math.isfinite(resolved_lat)
        and math.isfinite(resolved_lon)
        and -90.0 <= resolved_lat <= 90.0
        and -180.0 <= resolved_lon <= 180.0
    ):
        raise GeoSphereError(f"Coordinates out of range: lat={resolved_lat}, lon={resolved_lon}")

    resolved_station = (
        station_id.strip()
        if station_id
        else (preset.station_id if preset and lat is None else DEFAULT_STATION_ID)
    )
    label = (
        f"{resolved_lat:.4f}, {resolved_lon:.4f}"
        if (lat is not None and lon is not None and city is None)
        else (preset.label if preset else f"Station {resolved_station}")
    )
    return {
        "label": label,
        "city": preset.key if preset else None,
        "lat": round(resolved_lat, 5),
        "lon": round(resolved_lon, 5),
        "station_id": resolved_station,
        "station_name": (
            preset.station_name if (preset and resolved_station == preset.station_id) else None
        ),
    }


def _deg_to_cardinal(deg: float | None) -> str | None:
    if deg is None or not math.isfinite(deg):
        return None
    dirs = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
    idx = int((deg + 22.5) // 45.0) % 8
    return dirs[idx]


def _safe_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return round(float(val), 2)
    return None


def _extract_feature_params(
    payload: dict[str, Any],
) -> tuple[list[str], dict[str, Any], list[float] | None]:
    timestamps = payload.get("timestamps")
    features = payload.get("features")
    if not isinstance(timestamps, list) or not isinstance(features, list) or not features:
        raise GeoSphereError("GeoSphere response missing timestamps or features.")
    first = features[0]
    if not isinstance(first, dict):
        raise GeoSphereError("Invalid feature entry in GeoSphere response.")
    props = first.get("properties")
    if not isinstance(props, dict) or not isinstance(props.get("parameters"), dict):
        raise GeoSphereError("GeoSphere feature missing properties.parameters.")
    geom = first.get("geometry")
    coords = geom.get("coordinates") if isinstance(geom, dict) else None
    coord_list = coords if isinstance(coords, list) else None
    return [str(t) for t in timestamps], props["parameters"], coord_list


def _series_value(params: dict[str, Any], key: str, idx: int) -> float | None:
    entry = params.get(key)
    if not isinstance(entry, dict):
        return None
    data = entry.get("data")
    if not isinstance(data, list) or idx >= len(data):
        return None
    return _safe_float(data[idx])


def fetch_observations(
    *,
    station_id: str = DEFAULT_STATION_ID,
    fetcher: HttpFetcher = fetch_json,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Fetch current 10-minute TAWES station observations."""
    qs = urllib.parse.urlencode(
        {
            "parameters": ",".join(TAWES_PARAMETERS),
            "station_ids": station_id,
        }
    )
    url = f"{DATA_HUB_BASE}/station/current/tawes-v1-10min?{qs}"
    payload = fetcher(url, timeout_s)
    timestamps, params, coords = _extract_feature_params(payload)
    if not timestamps:
        raise GeoSphereError(f"No observation timestamps returned for station {station_id}.")
    idx = len(timestamps) - 1
    wind_ms = _series_value(params, "FF", idx)
    gust_ms = _series_value(params, "FFX", idx)
    wind_deg = _series_value(params, "DD", idx)

    return {
        "kind": "observations",
        "source": "tawes-v1-10min",
        "station_id": str(
            payload["features"][0].get("properties", {}).get("station") or station_id
        ),
        "coordinates": (
            {"lon": coords[0], "lat": coords[1]} if coords and len(coords) >= 2 else None
        ),
        "timestamp": timestamps[idx],
        "temperature_c": _series_value(params, "TL", idx),
        "dew_point_c": _series_value(params, "TP", idx),
        "humidity_pct": _series_value(params, "RF", idx),
        "wind_ms": wind_ms,
        "wind_kmh": round(wind_ms * 3.6, 1) if wind_ms is not None else None,
        "gust_ms": gust_ms,
        "gust_kmh": round(gust_ms * 3.6, 1) if gust_ms is not None else None,
        "wind_deg": wind_deg,
        "wind_dir": _deg_to_cardinal(wind_deg),
        "pressure_hpa": _series_value(params, "P", idx),
        "pressure_msl_hpa": _series_value(params, "PRED", idx),
        "precip_10min_mm": _series_value(params, "RR", idx),
        "sunshine_s": _series_value(params, "SO", idx),
        "snow_depth_cm": _series_value(params, "SCHNEE", idx),
    }


def fetch_forecast(
    *,
    lat: float,
    lon: float,
    model: str = "nwp",
    hours: int = 24,
    fetcher: HttpFetcher = fetch_json,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Fetch short-range NWP AROME (``nwp``) or INCA nowcast (``nowcast``) forecast."""
    model_norm = model.strip().lower()
    if model_norm in ("nwp", "arome"):
        dataset = "nwp-v2-1h-1km"
        param_list: tuple[str, ...] = NWP_PARAMETERS
        max_steps = max(1, hours)
    elif model_norm in ("nowcast", "inca"):
        dataset = "nowcast-v1-15min-1km"
        param_list = NOWCAST_PARAMETERS
        max_steps = max(1, hours * 4)
    else:
        raise GeoSphereError(f"Unsupported forecast model {model!r}; use 'nwp' or 'nowcast'.")

    qs = urllib.parse.urlencode(
        {
            "parameters": ",".join(param_list),
            "lat_lon": f"{lat},{lon}",
        }
    )
    url = f"{DATA_HUB_BASE}/timeseries/forecast/{dataset}?{qs}"
    payload = fetcher(url, timeout_s)
    timestamps, params, _ = _extract_feature_params(payload)
    if not timestamps:
        raise GeoSphereError(f"Forecast dataset {dataset} returned zero timestamps.")

    steps: list[dict[str, Any]] = []
    for idx, ts in enumerate(timestamps[:max_steps]):
        if dataset == "nwp-v2-1h-1km":
            u10 = _series_value(params, "10u", idx)
            v10 = _series_value(params, "10v", idx)
            wind_ms = (
                round(math.hypot(u10, v10), 2) if (u10 is not None and v10 is not None) else None
            )
            wind_deg = (
                round((math.degrees(math.atan2(-u10, -v10)) + 360.0) % 360.0, 1)
                if (u10 is not None and v10 is not None)
                else None
            )
            gust_ms = _series_value(params, "10fg", idx)
            msl_pa = _series_value(params, "msl", idx)
            sy_raw = _series_value(params, "sy", idx)
            sy_code = int(round(sy_raw)) if sy_raw is not None else None
            steps.append(
                {
                    "timestamp": ts,
                    "temperature_c": _series_value(params, "2t", idx),
                    "humidity_pct": _series_value(params, "2r", idx),
                    "precip_mm": _series_value(params, "tp", idx),
                    "wind_ms": wind_ms,
                    "wind_kmh": round(wind_ms * 3.6, 1) if wind_ms is not None else None,
                    "wind_deg": wind_deg,
                    "wind_dir": _deg_to_cardinal(wind_deg),
                    "gust_ms": gust_ms,
                    "cloud_cover_pct": _series_value(params, "tcc", idx),
                    "pressure_msl_hpa": round(msl_pa / 100.0, 1) if msl_pa is not None else None,
                    "symbol_code": sy_code,
                    "symbol": _WEATHER_SYMBOLS.get(sy_code) if sy_code is not None else None,
                }
            )
        else:
            wind_ms = _series_value(params, "ff", idx)
            gust_ms = _series_value(params, "fx", idx)
            wind_deg = _series_value(params, "dd", idx)
            steps.append(
                {
                    "timestamp": ts,
                    "temperature_c": _series_value(params, "t2m", idx),
                    "humidity_pct": _series_value(params, "rh2m", idx),
                    "precip_mm": _series_value(params, "rr", idx),
                    "wind_ms": wind_ms,
                    "wind_kmh": round(wind_ms * 3.6, 1) if wind_ms is not None else None,
                    "wind_deg": wind_deg,
                    "wind_dir": _deg_to_cardinal(wind_deg),
                    "gust_ms": gust_ms,
                    "cloud_cover_pct": None,
                    "pressure_msl_hpa": None,
                    "symbol_code": None,
                    "symbol": None,
                }
            )

    return {
        "kind": "forecast",
        "source": dataset,
        "reference_time": payload.get("reference_time"),
        "coordinates": {"lat": lat, "lon": lon},
        "steps": steps,
    }


def fetch_warnings(
    *,
    lat: float,
    lon: float,
    lang: str = "en",
    fetcher: HttpFetcher = fetch_json,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Fetch active GeoSphere/ZAMG weather warnings for coordinates."""
    qs = urllib.parse.urlencode({"lon": lon, "lat": lat, "lang": lang})
    url = f"{WARNINGS_API_BASE}/getWarningsForCoords?{qs}"
    payload = fetcher(url, timeout_s)
    props = payload.get("properties")
    if not isinstance(props, dict):
        raise GeoSphereError("GeoSphere warnings response missing properties.")

    loc = props.get("location", {})
    loc_props = loc.get("properties", {}) if isinstance(loc, dict) else {}
    raw_warnings = props.get("warnings")
    if not isinstance(raw_warnings, list):
        raw_warnings = []

    parsed: list[dict[str, Any]] = []
    for item in raw_warnings:
        if not isinstance(item, dict):
            continue
        wprops = item.get("properties") if isinstance(item.get("properties"), dict) else item
        raw_info = wprops.get("rawinfo") if isinstance(wprops.get("rawinfo"), dict) else {}
        level_raw = wprops.get("warnstufeid", raw_info.get("wlevel"))
        try:
            level_num = int(level_raw) if level_raw is not None else 0
        except (TypeError, ValueError):
            level_num = 0
        parsed.append(
            {
                "id": wprops.get("warnid"),
                "type_id": wprops.get("warntypid", raw_info.get("wtype")),
                "level": level_num,
                "severity": _WARNING_LEVELS.get(level_num, f"level-{level_num}"),
                "headline": wprops.get("text") or wprops.get("title") or wprops.get("meteotext"),
                "description": wprops.get("meteotext") or wprops.get("auswirkungen"),
                "advice": wprops.get("empfehlungen"),
                "start": wprops.get("start") or raw_info.get("start"),
                "end": wprops.get("end") or raw_info.get("end"),
            }
        )

    return {
        "kind": "warnings",
        "source": "warnungen.zamg.at",
        "coordinates": {"lat": lat, "lon": lon},
        "municipality": loc_props.get("name"),
        "municipality_id": loc_props.get("gemeindenr"),
        "count": len(parsed),
        "warnings": parsed,
    }


def fetch_aqi(
    *,
    lat: float,
    lon: float,
    hours: int = 12,
    fetcher: HttpFetcher = fetch_json,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Fetch chemical weather concentrations (``chem-v2-1h-3km``) and daily AQI (``chem_aqi-v1-1d-3km``)."""
    chem_qs = urllib.parse.urlencode(
        {"parameters": ",".join(CHEM_PARAMETERS), "lat_lon": f"{lat},{lon}"}
    )
    chem_url = f"{DATA_HUB_BASE}/timeseries/forecast/chem-v2-1h-3km?{chem_qs}"
    chem_payload = fetcher(chem_url, timeout_s)
    timestamps, params, _ = _extract_feature_params(chem_payload)

    aqi_qs = urllib.parse.urlencode({"parameters": "aqi", "lat_lon": f"{lat},{lon}"})
    aqi_url = f"{DATA_HUB_BASE}/timeseries/forecast/chem_aqi-v1-1d-3km?{aqi_qs}"
    aqi_value: int | None = None
    aqi_label: str | None = None
    try:
        aqi_payload = fetcher(aqi_url, timeout_s)
        aqi_ts, aqi_params, _ = _extract_feature_params(aqi_payload)
        if aqi_ts:
            raw_aqi = _series_value(aqi_params, "aqi", 0)
            if raw_aqi is not None:
                aqi_value = int(round(raw_aqi))
                aqi_label = _AQI_LABELS.get(aqi_value)
    except GeoSphereError:
        pass

    steps: list[dict[str, Any]] = []
    for idx, ts in enumerate(timestamps[: max(1, hours)]):
        steps.append(
            {
                "timestamp": ts,
                "no2_ug_m3": _series_value(params, "no2surf", idx),
                "o3_ug_m3": _series_value(params, "o3surf", idx),
                "pm10_ug_m3": _series_value(params, "pm10surf", idx),
                "pm25_ug_m3": _series_value(params, "pm25surf", idx),
            }
        )

    current = steps[0] if steps else None
    return {
        "kind": "aqi",
        "source": "chem-v2-1h-3km",
        "reference_time": chem_payload.get("reference_time"),
        "coordinates": {"lat": lat, "lon": lon},
        "aqi": aqi_value,
        "aqi_label": aqi_label,
        "current": current,
        "steps": steps,
    }


def _fmt_num(val: float | None, unit: str = "", default: str = "n/a") -> str:
    if val is None:
        return default
    return f"{val}{unit}"


def format_human(data: dict[str, Any]) -> str:
    """Render structured GeoSphere JSON into concise human-readable text."""
    kind = data.get("kind")
    if kind == "observations":
        label = data.get("station_name") or f"Station {data['station_id']}"
        wind = (
            f"{data['wind_kmh']} km/h ({data['wind_dir'] or '?'})"
            if data.get("wind_kmh") is not None
            else "n/a"
        )
        gust = f", gusts {data['gust_kmh']} km/h" if data.get("gust_kmh") is not None else ""
        pressure = _fmt_num(data.get("pressure_msl_hpa") or data.get("pressure_hpa"), " hPa")
        lines = [
            f"GeoSphere TAWES {label} [{data['station_id']}] @ {data['timestamp']}",
            (
                f"Temp: {_fmt_num(data.get('temperature_c'), ' °C')} "
                f"(dew {_fmt_num(data.get('dew_point_c'), ' °C')}) | "
                f"RH: {_fmt_num(data.get('humidity_pct'), '%')}"
            ),
            f"Wind: {wind}{gust} | Pressure: {pressure}",
            (
                f"Precip (10m): {_fmt_num(data.get('precip_10min_mm'), ' mm')} | "
                f"Snow: {_fmt_num(data.get('snow_depth_cm'), ' cm')}"
            ),
        ]
        return "\n".join(lines)

    if kind == "forecast":
        coords = data["coordinates"]
        lines = [
            (
                f"GeoSphere Forecast ({data['source']}) @ {coords['lat']}, {coords['lon']} "
                f"(ref: {data.get('reference_time') or 'n/a'})"
            ),
        ]
        for step in data.get("steps", [])[:12]:
            sym = f" [{step['symbol']}]" if step.get("symbol") else ""
            wind = f"{step['wind_kmh']} km/h" if step.get("wind_kmh") is not None else "n/a"
            lines.append(
                f"  {step['timestamp']}: {_fmt_num(step.get('temperature_c'), '°C')}, "
                f"precip {_fmt_num(step.get('precip_mm'), ' mm')}, "
                f"wind {wind}, clouds {_fmt_num(step.get('cloud_cover_pct'), '%')}{sym}"
            )
        return "\n".join(lines)

    if kind == "warnings":
        muni = (
            data.get("municipality")
            or f"{data['coordinates']['lat']}, {data['coordinates']['lon']}"
        )
        if data["count"] == 0:
            return f"GeoSphere Warnings ({muni}): none active."
        lines = [f"GeoSphere Warnings ({muni}): {data['count']} active"]
        for w in data["warnings"]:
            lines.append(
                f"  - [{w['severity'].upper()}] {w.get('headline') or 'Weather warning'} "
                f"({w.get('start') or '?'} -> {w.get('end') or '?'})"
            )
        return "\n".join(lines)

    if kind == "aqi":
        coords = data["coordinates"]
        aqi_str = (
            f"{data['aqi']} ({data['aqi_label']})"
            if data.get("aqi") is not None and data.get("aqi_label")
            else (str(data["aqi"]) if data.get("aqi") is not None else "n/a")
        )
        cur = data.get("current") or {}
        return "\n".join(
            [
                f"GeoSphere Air Quality ({data['source']}) @ {coords['lat']}, {coords['lon']}",
                (
                    f"AQI: {aqi_str} | NO2: {_fmt_num(cur.get('no2_ug_m3'), ' µg/m³')} | "
                    f"O3: {_fmt_num(cur.get('o3_ug_m3'), ' µg/m³')}"
                ),
                (
                    f"PM10: {_fmt_num(cur.get('pm10_ug_m3'), ' µg/m³')} | "
                    f"PM2.5: {_fmt_num(cur.get('pm25_ug_m3'), ' µg/m³')}"
                ),
            ]
        )

    if kind == "summary":
        sections = []
        for sub_key in ("observations", "warnings", "aqi", "forecast"):
            sub = data.get(sub_key)
            if isinstance(sub, dict):
                sections.append(format_human(sub))
        return "\n\n".join(sections)

    return json.dumps(data, indent=2, ensure_ascii=False)


def _add_shared_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output structured JSON.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=argparse.SUPPRESS,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )


def _add_location_args(parser: argparse.ArgumentParser) -> None:
    _add_shared_args(parser)
    parser.add_argument(
        "--city",
        help=f"Austrian city preset ({', '.join(sorted(CITY_PRESETS))}).",
    )
    parser.add_argument("--lat", type=float, default=None, help="Latitude (decimal degrees).")
    parser.add_argument("--lon", type=float, default=None, help="Longitude (decimal degrees).")
    parser.add_argument(
        "--station",
        default=None,
        help=f"TAWES station ID (default: {DEFAULT_STATION_ID} Vienna Hohe Warte).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for ``geosphere.py``."""
    parser = argparse.ArgumentParser(
        description="Read-only GeoSphere Austria weather, forecast, warnings & AQI CLI."
    )
    parser.add_argument("--json", action="store_true", help="Output structured JSON.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    obs_p = sub.add_parser("obs", aliases=["current"], help="Current TAWES station observation.")
    _add_location_args(obs_p)

    fc_p = sub.add_parser("forecast", help="Short-range AROME (nwp) or INCA (nowcast) forecast.")
    _add_location_args(fc_p)
    fc_p.add_argument(
        "--model",
        choices=("nwp", "nowcast"),
        default="nwp",
        help="Forecast model: nwp (AROME 1km hourly) or nowcast (INCA 1km 15m).",
    )
    fc_p.add_argument(
        "--hours", type=int, default=12, help="Forecast horizon in hours (default: 12)."
    )

    warn_p = sub.add_parser("warnings", help="Active GeoSphere/ZAMG weather warnings.")
    _add_location_args(warn_p)
    warn_p.add_argument("--lang", choices=("en", "de"), default="en", help="Warning text language.")

    aqi_p = sub.add_parser("aqi", help="Air quality forecast (chem-v2 + AQI).")
    _add_location_args(aqi_p)
    aqi_p.add_argument("--hours", type=int, default=6, help="Hourly horizon (default: 6).")

    sum_p = sub.add_parser("summary", help="Combined observations, warnings, AQI & forecast.")
    _add_location_args(sum_p)
    sum_p.add_argument(
        "--hours", type=int, default=6, help="Forecast hours to include (default: 6)."
    )
    sum_p.add_argument("--lang", choices=("en", "de"), default="en", help="Warning text language.")

    return parser


def run_command(args: argparse.Namespace, *, fetcher: HttpFetcher = fetch_json) -> dict[str, Any]:
    """Execute a parsed ``geosphere.py`` command and return a structured result dict."""
    loc = resolve_location(
        city=getattr(args, "city", None),
        lat=getattr(args, "lat", None),
        lon=getattr(args, "lon", None),
        station_id=getattr(args, "station", None),
    )
    cmd = args.command
    if cmd in ("obs", "current"):
        result = fetch_observations(
            station_id=loc["station_id"], fetcher=fetcher, timeout_s=args.timeout
        )
        if loc["station_name"]:
            result["station_name"] = loc["station_name"]
        return result
    if cmd == "forecast":
        return fetch_forecast(
            lat=loc["lat"],
            lon=loc["lon"],
            model=args.model,
            hours=args.hours,
            fetcher=fetcher,
            timeout_s=args.timeout,
        )
    if cmd == "warnings":
        return fetch_warnings(
            lat=loc["lat"],
            lon=loc["lon"],
            lang=args.lang,
            fetcher=fetcher,
            timeout_s=args.timeout,
        )
    if cmd == "aqi":
        return fetch_aqi(
            lat=loc["lat"],
            lon=loc["lon"],
            hours=args.hours,
            fetcher=fetcher,
            timeout_s=args.timeout,
        )
    if cmd == "summary":
        obs = fetch_observations(
            station_id=loc["station_id"], fetcher=fetcher, timeout_s=args.timeout
        )
        if loc["station_name"]:
            obs["station_name"] = loc["station_name"]
        warnings = fetch_warnings(
            lat=loc["lat"],
            lon=loc["lon"],
            lang=args.lang,
            fetcher=fetcher,
            timeout_s=args.timeout,
        )
        aqi = fetch_aqi(
            lat=loc["lat"],
            lon=loc["lon"],
            hours=args.hours,
            fetcher=fetcher,
            timeout_s=args.timeout,
        )
        forecast = fetch_forecast(
            lat=loc["lat"],
            lon=loc["lon"],
            model="nwp",
            hours=args.hours,
            fetcher=fetcher,
            timeout_s=args.timeout,
        )
        return {
            "kind": "summary",
            "location": loc,
            "observations": obs,
            "warnings": warnings,
            "aqi": aqi,
            "forecast": forecast,
        }
    raise GeoSphereError(f"Unknown command: {cmd}")


def main(argv: list[str] | None = None, *, fetcher: HttpFetcher = fetch_json) -> int:
    """CLI entrypoint for ``geosphere.py``."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_command(args, fetcher=fetcher)
    except GeoSphereError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"geosphere error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(format_human(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
