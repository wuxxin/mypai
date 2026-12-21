---
name: geosphere
description: Read-only Austria weather observations, short-range forecasts (AROME/INCA), active GeoSphere/ZAMG weather warnings, and air quality (chem-v2/AQI) via GeoSphere Austria public REST APIs. Use when checking Austrian weather, Vienna or regional forecasts, severe weather alerts, or air quality without API keys or external dependencies.
---

# GeoSphere Austria Weather, Warnings & AQI (`geosphere`)

Read-only skill querying GeoSphere Austria's public Data Hub (`dataset.api.hub.geosphere.at/v1`) and official warning feed (`warnungen.zamg.at/wsapp/api`).

## Contract

- **Zero external dependencies:** Pure Python stdlib (`geosphere.py`).
- **Zero secrets / zero daemons:** Read-only public endpoints; no API keys or background services required.
- **Austria coverage:** Supports Austrian city presets (`vienna`, `graz`, `linz`, `salzburg`, `innsbruck`, `klagenfurt`, `bregenz`), arbitrary `--lat`/`--lon` coordinates, and TAWES station IDs (default `11035` *Wien/Hohe Warte*).

## Usage

Locate this skill's directory (`SKILL_DIR` = directory containing this `SKILL.md`) and run `geosphere.py`:

```bash
# Combined Vienna snapshot (observations + warnings + AQI + forecast)
python3 "$SKILL_DIR/geosphere.py" summary --city vienna

# Current 10-minute TAWES station observation (defaults to Vienna Hohe Warte 11035)
python3 "$SKILL_DIR/geosphere.py" obs
python3 "$SKILL_DIR/geosphere.py" obs --station 11320 --json

# Short-range AROME NWP (1km hourly) or INCA nowcast (1km 15-min) forecast
python3 "$SKILL_DIR/geosphere.py" forecast --city graz --model nwp --hours 12
python3 "$SKILL_DIR/geosphere.py" forecast --lat 47.2600 --lon 11.3842 --model nowcast --hours 3

# Active GeoSphere/ZAMG weather warnings
python3 "$SKILL_DIR/geosphere.py" warnings --city innsbruck --lang en

# Air quality (chem-v2 NO2/O3/PM10/PM2.5 + daily AQI)
python3 "$SKILL_DIR/geosphere.py" aqi --city vienna --json
```

## Subcommands & Flags

- **`obs` (`current`)**: Latest 10-minute `tawes-v1-10min` station reading (temperature, dew point, humidity, wind/gusts, pressure, precipitation, snow depth).
- **`forecast`**: `nwp-v2-1h-1km` (AROME, `--model nwp`, default) or `nowcast-v1-15min-1km` (INCA, `--model nowcast`).
- **`warnings`**: Active municipal warnings for coordinates via `getWarningsForCoords` (`--lang en|de`).
- **`aqi`**: Surface pollutant forecast (`chem-v2-1h-3km`) plus daily AQI (`chem_aqi-v1-1d-3km`).
- **`summary`**: Combined snapshot across all four endpoints.
- **`--json`**: Emit structured JSON for programmatic consumption (accepted before or after the subcommand).
