# InmetFetcher

A resilient Python client for retrieving historical weather observations from
[INMET](https://tempo.inmet.gov.br/) (Instituto Nacional de Meteorologia, Brazil).

Given a latitude, longitude, date, and time, `InmetFetcher` returns a fully
populated weather record sourced from the closest operating station — falling
back to neighbouring stations on a **per-field basis** whenever the primary
station is missing a particular reading.

## Features

- **Single-call API** — `get_weather(lat, lon, date, time)` returns a complete
  reading with all fields guaranteed non-null.
- **Per-field fallback** — each missing field is independently filled from the
  next-closest station, so a single bad sensor never invalidates the whole row.
- **SQLite-backed cache** — every monthly response from INMET is persisted to
  `inmet_cache.db`. Re-queries are fully offline; empty months are remembered
  too, so no station is ever re-hammered for known-empty data.
- **Mixed station support** — automatic (`Axxxx`) and conventional (`8xxxx`)
  stations are both supported with the appropriate column mappings, including
  CONV-only fields (`INSO`, `NEBU`) sourced via fallback when the nearest
  station is automatic.
- **Provenance** — every returned field carries a `SOURCE` entry naming the
  station, date, time, and INMET column it was sourced from.

## Installation

```bash
conda create -n InmetFetcher python=3.10
conda activate InmetFetcher
pip install -r requirements.txt
```

Requirements: `undetected-chromedriver`, `selenium`, `pandas`. You also need a
local Chrome installation matching the `chrome_version` argument (default 147).

The two station catalogue CSVs must be present in the working directory:

- `CatalogoEstacoesAutomaticas.csv` (https://portal.inmet.gov.br/paginas/catalogoaut)
- `CatalogoEstacoesConvecionais.csv` (https://portal.inmet.gov.br/paginas/catalogoman)

Both are downloadable from the INMET portal.

## Quick start

```python
from InmetFetcher import InmetFetcher

with InmetFetcher(headless=True) as fetcher:
    reading = fetcher.get_weather(
        lat=-23.49638888,
        lon=-46.61999999,
        date_ddmmyyyy="19/03/2020",
        time_hhmm="18:00",
    )

print(reading["TEMP_AT"])   # e.g. "23.4"
print(reading["UMID"])      # e.g. "78"
print(reading["SOURCE"])    # provenance for each field
```

## Output contract

The returned dictionary is guaranteed to have every field below populated as a
string. If the fetcher cannot fill a field after exhausting eligible stations,
it raises `RuntimeError` rather than returning `None`.

| Field        | Meaning                              |
| ------------ | ------------------------------------ |
| `TEMP_AT`    | Instantaneous air temperature (°C)   |
| `UMID`       | Instantaneous relative humidity (%)  |
| `CHUVA`      | Accumulated rainfall (mm)            |
| `PRESS_EST`  | Station pressure (hPa)               |
| `VENT_VEL`   | Wind speed (m/s)                     |
| `VENT_DIR`   | Wind direction (degrees)             |
| `TEMP_MIN`   | Daily minimum temperature (°C)       |
| `TEMP_MAX`   | Daily maximum temperature (°C)       |
| `INSO`       | Insolation, hourly (h)               |
| `NEBU`       | Nebulosity (tenths)                  |
| `SOURCE`     | List of provenance entries           |

Each `SOURCE` entry has the shape:

```json
{
  "fieldName": "TEMP_MIN",
  "station":   "A701",
  "date":      "16/03/2021",
  "time":      "06:00",
  "usedField": "TEM_INS"
}
```

## Examples

### 1. Nearest-station fast path

When the closest station has the full reading, every field cites it directly.

```python
out = fetcher.get_weather(-23.49638888, -46.61999999, "19/03/2020", "18:00")
# Every entry in out["SOURCE"] has station == "83781" and time == "18:00".
```

### 2. Per-field fallback

When the primary station is missing some fields (e.g. `TEMP_MIN` and `INSO`),
they are pulled from the next closest station that has them — the rest stay
sourced from the primary.

```python
out = fetcher.get_weather(-23.49638888, -46.61999999, "16/03/2021", "18:00")
for src in out["SOURCE"]:
    print(f"{src['fieldName']:<10} {src['station']} @ {src['time']}")
```

### 3. AUTO target with CONV-only fields

`INSO` and `NEBU` are not produced by automatic stations. Asking near an AUTO
station transparently walks to the nearest conventional station for those two
fields.

```python
out = fetcher.get_weather(-20.795, -51.713333, "02/07/2002", "20:00")
# INSO and NEBU come from a CONV station; the rest from A704.
```

### 4. Day with no readings at all

If the closest station has no data for the requested day, the fetcher walks
outward until every field is filled — no field is ever fabricated as zero.

```python
out = fetcher.get_weather(-23.49638888, -46.61999999, "07/04/2020", "18:00")
# All SOURCE entries cite stations other than 83781.
```

### 5. Verbose mode

Pass `verbose=True` to see cache hits/misses, network calls, and per-station
fill progress.

```python
fetcher = InmetFetcher(headless=True, verbose=True)
```

## How it works

1. Parse the requested date and time; resolve the month bounds.
2. Rank stations by Haversine distance, filtering out those not yet operating
   on the requested date.
3. For each station in order:
   - If the relevant month is not in the SQLite cache, fetch it from INMET
     (via `undetected-chromedriver` to satisfy the reCAPTCHA-protected API)
     and persist all hourly rows.
   - For every field still missing, pick the row at or nearest to the target
     hour with a non-null value for the appropriate column.
   - For AUTO stations, `TEMP_MIN` / `TEMP_MAX` are computed from the day's
     `TEM_INS` series.
   - For `CHUVA`, a row at the target hour with null rain counts as `"0"` only
     when the row carries other valid data; fully-null placeholder rows are
     ignored and the search continues.
4. Stop once every required field is filled. Raise if any remain.

## Cache

Persistence lives in `inmet_cache.db` (SQLite, WAL mode) next to the script.
Schema:

- `readings_auto` — hourly rows from automatic stations.
- `readings_conv` — three-hourly rows from conventional stations.
- `fetched_months` — `(station, YYYY-MM)` pairs already retrieved (including
  empty responses, so we don't re-fetch known-empty months).

Delete the file to force a clean re-fetch.

## Caveats

- INMET's `HR_MEDICAO` is in **UTC**. Convert client-side if you need local
  time.
- The first call in a fresh process spins up a headless Chrome instance;
  subsequent calls reuse the same driver. Always close the fetcher (or use it
  as a context manager) so the browser exits cleanly.
- INMET occasionally returns HTTP 500 with a JavaScript error body; the client
  surfaces these as `RuntimeError`s. Retrying the same request usually works.

## License

MIT.
