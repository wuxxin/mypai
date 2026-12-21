"""Hermetic offline unit tests for the shared geosphere Austria weather/warnings/AQI skill."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / "skills" / "geosphere"
SKILL_MD = SKILL_DIR / "SKILL.md"
GEOSPHERE_PY = SKILL_DIR / "geosphere.py"


def _load_geosphere() -> Any:
    spec = importlib.util.spec_from_file_location("geosphere_skill", GEOSPHERE_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_tawes_payload() -> dict[str, Any]:
    return {
        "media_type": "application/json",
        "type": "FeatureCollection",
        "version": "v1",
        "timestamps": ["2026-12-21T19:50+00:00"],
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [16.3564, 48.2486]},
                "properties": {
                    "station": "11035",
                    "parameters": {
                        "TL": {"name": "Lufttemperatur", "unit": "°C", "data": [7.4]},
                        "TP": {"name": "Taupunkt", "unit": "°C", "data": [3.6]},
                        "RF": {"name": "Relative Feuchte", "unit": "%", "data": [76.0]},
                        "FF": {"name": "Windgeschwindigkeit", "unit": "m/s", "data": [3.7]},
                        "FFX": {"name": "Windspitze", "unit": "m/s", "data": [6.3]},
                        "DD": {"name": "Windrichtung", "unit": "°", "data": [270.0]},
                        "P": {"name": "Luftdruck", "unit": "hPa", "data": [984.1]},
                        "PRED": {"name": "Reduzierter Luftdruck", "unit": "hPa", "data": [1008.0]},
                        "RR": {"name": "Niederschlag", "unit": "mm", "data": [0.0]},
                        "SO": {"name": "Sonnenschein", "unit": "sec", "data": [0.0]},
                        "SCHNEE": {"name": "Schneehöhe", "unit": "cm", "data": [0.0]},
                    },
                },
            }
        ],
    }


def _sample_nwp_payload() -> dict[str, Any]:
    return {
        "reference_time": "2026-12-21T15:00+00:00",
        "timestamps": ["2026-12-21T20:00+00:00", "2026-12-21T21:00+00:00"],
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [16.3564, 48.2486]},
                "properties": {
                    "parameters": {
                        "2t": {"data": [5.5, 5.1]},
                        "2r": {"data": [82.0, 84.0]},
                        "tp": {"data": [0.0, 0.4]},
                        "10u": {"data": [1.0, 2.0]},
                        "10v": {"data": [0.0, 0.0]},
                        "10fg": {"data": [4.5, 6.0]},
                        "tcc": {"data": [100.0, 75.0]},
                        "msl": {"data": [100820.0, 100900.0]},
                        "sy": {"data": [5.0, 7.0]},
                    }
                },
            }
        ],
    }


def _sample_nowcast_payload() -> dict[str, Any]:
    return {
        "reference_time": "2026-12-21T19:45+00:00",
        "timestamps": ["2026-12-21T20:00+00:00", "2026-12-21T20:15+00:00"],
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [11.3842, 47.26]},
                "properties": {
                    "parameters": {
                        "t2m": {"data": [1.2, 1.0]},
                        "rh2m": {"data": [88.0, 90.0]},
                        "rr": {"data": [0.0, 0.2]},
                        "ff": {"data": [2.5, 3.0]},
                        "fx": {"data": [5.0, 5.5]},
                        "dd": {"data": [180.0, 190.0]},
                    }
                },
            }
        ],
    }


def _sample_warnings_payload(active: bool = True) -> dict[str, Any]:
    warnings: list[dict[str, Any]] = []
    if active:
        warnings.append(
            {
                "properties": {
                    "warnid": 12345,
                    "warntypid": 1,
                    "warnstufeid": 2,
                    "text": "Storm warning (gusts up to 90 km/h)",
                    "meteotext": "Strong westerly winds expected.",
                    "start": "2026-12-21T21:00+01:00",
                    "end": "2026-12-22T06:00+01:00",
                }
            }
        )
    return {
        "type": "Feature",
        "properties": {
            "location": {
                "type": "Municipal",
                "properties": {"gemeindenr": 90101, "name": "Wien-Döbling"},
            },
            "warnings": warnings,
        },
    }


def _sample_chem_payload() -> dict[str, Any]:
    return {
        "reference_time": "2026-12-21T00:00+00:00",
        "timestamps": ["2026-12-21T20:00+00:00"],
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "parameters": {
                        "no2surf": {"data": [26.23]},
                        "o3surf": {"data": [17.87]},
                        "pm10surf": {"data": [17.24]},
                        "pm25surf": {"data": [16.51]},
                    }
                },
            }
        ],
    }


def _sample_aqi_payload() -> dict[str, Any]:
    return {
        "timestamps": ["2026-12-21T00:00+00:00"],
        "features": [{"type": "Feature", "properties": {"parameters": {"aqi": {"data": [3.0]}}}}],
    }


def test_skill_markdown_frontmatter_and_stdlib_only_imports() -> None:
    assert SKILL_MD.is_file()
    md = SKILL_MD.read_text(encoding="utf-8")
    assert md.startswith("---\n")
    _, frontmatter, body = md.split("---", 2)
    meta = yaml.safe_load(frontmatter)
    assert meta["name"] == "geosphere"
    assert "GeoSphere" in meta["description"]
    assert "geosphere.py" in body

    tree = ast.parse(GEOSPHERE_PY.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= set(sys.stdlib_module_names)


def test_location_resolution_presets_coords_and_validation() -> None:
    geo = _load_geosphere()
    vienna = geo.resolve_location()
    assert vienna["city"] == "vienna"
    assert vienna["station_id"] == "11035"

    wien_alias = geo.resolve_location(city="Wien")
    assert wien_alias["station_id"] == "11035"

    graz = geo.resolve_location(city="graz")
    assert graz["station_id"] == "11238"

    custom = geo.resolve_location(lat=47.5, lon=14.5)
    assert custom["lat"] == 47.5
    assert custom["lon"] == 14.5
    assert custom["city"] is None

    with pytest.raises(geo.GeoSphereError):
        geo.resolve_location(lat=48.2)
    with pytest.raises(geo.GeoSphereError):
        geo.resolve_location(lat=95.0, lon=16.0)
    with pytest.raises(geo.GeoSphereError):
        geo.resolve_location(city="atlantis")


def test_fetch_observations_forecast_warnings_and_aqi_mocked() -> None:
    geo = _load_geosphere()

    def fake_fetch(url: str, timeout_s: float) -> dict[str, Any]:
        if "tawes-v1-10min" in url:
            return _sample_tawes_payload()
        if "nwp-v2-1h-1km" in url:
            return _sample_nwp_payload()
        if "nowcast-v1-15min-1km" in url:
            return _sample_nowcast_payload()
        if "getWarningsForCoords" in url:
            return _sample_warnings_payload(active=True)
        if "chem-v2-1h-3km" in url:
            return _sample_chem_payload()
        if "chem_aqi-v1-1d-3km" in url:
            return _sample_aqi_payload()
        raise AssertionError(f"Unexpected URL: {url}")

    obs = geo.fetch_observations(station_id="11035", fetcher=fake_fetch)
    assert obs["temperature_c"] == 7.4
    assert obs["wind_kmh"] == 13.3
    assert obs["wind_dir"] == "W"
    assert obs["pressure_msl_hpa"] == 1008.0

    fc_nwp = geo.fetch_forecast(lat=48.2486, lon=16.3564, model="nwp", hours=2, fetcher=fake_fetch)
    assert fc_nwp["source"] == "nwp-v2-1h-1km"
    assert len(fc_nwp["steps"]) == 2
    assert fc_nwp["steps"][0]["temperature_c"] == 5.5
    assert fc_nwp["steps"][0]["wind_dir"] == "W"
    assert fc_nwp["steps"][0]["pressure_msl_hpa"] == 1008.2
    assert fc_nwp["steps"][0]["symbol"] == "Overcast"

    fc_now = geo.fetch_forecast(
        lat=47.26, lon=11.3842, model="nowcast", hours=1, fetcher=fake_fetch
    )
    assert fc_now["source"] == "nowcast-v1-15min-1km"
    assert fc_now["steps"][0]["wind_dir"] == "S"

    warn = geo.fetch_warnings(lat=48.2486, lon=16.3564, fetcher=fake_fetch)
    assert warn["count"] == 1
    assert warn["municipality"] == "Wien-Döbling"
    assert warn["warnings"][0]["severity"] == "orange"

    aqi = geo.fetch_aqi(lat=48.2486, lon=16.3564, fetcher=fake_fetch)
    assert aqi["aqi"] == 3
    assert aqi["aqi_label"] == "Moderate"
    assert aqi["current"]["no2_ug_m3"] == 26.23


def test_cli_human_json_and_error_handling(capsys: pytest.CaptureFixture[str]) -> None:
    geo = _load_geosphere()

    def fake_fetch(url: str, timeout_s: float) -> dict[str, Any]:
        if "tawes-v1-10min" in url:
            return _sample_tawes_payload()
        if "nwp-v2-1h-1km" in url:
            return _sample_nwp_payload()
        if "getWarningsForCoords" in url:
            return _sample_warnings_payload(active=False)
        if "chem-v2-1h-3km" in url:
            return _sample_chem_payload()
        if "chem_aqi-v1-1d-3km" in url:
            raise geo.GeoSphereError("simulated chem_aqi outage")
        raise AssertionError(f"Unexpected URL: {url}")

    assert geo.main(["summary", "--city", "vienna"], fetcher=fake_fetch) == 0
    human_out = capsys.readouterr().out
    assert "WIEN/HOHE WARTE [11035]" in human_out
    assert "Warnings (Wien-Döbling): none active." in human_out
    assert "NO2: 26.23" in human_out

    # Also confirm --json works after the subcommand
    assert geo.main(["obs", "--city", "vienna", "--json"], fetcher=fake_fetch) == 0
    obs_json = json.loads(capsys.readouterr().out)
    assert obs_json["station_id"] == "11035"
    assert obs_json["temperature_c"] == 7.4

    def broken_fetch(url: str, timeout_s: float) -> dict[str, Any]:
        return {"unexpected": "shape"}

    assert geo.main(["--json", "obs"], fetcher=broken_fetch) == 1
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False
    assert "missing timestamps or features" in err_json["error"]

    assert geo.main(["obs"], fetcher=broken_fetch) == 1
    err_stderr = capsys.readouterr().err
    assert "geosphere error:" in err_stderr
