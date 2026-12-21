# journey-weather

Road-trip weather planner: forecast along your route at every stop and waypoint.
Design and rationale: [PLAN.md](PLAN.md).

## Run
```sh
cd /src/journey-weather
uv sync
uv run scripts/vendor.sh   # only needed to refresh static/vendor/ (committed)
uv run uvicorn journey_weather.app:app --reload --host 0.0.0.0 --port 8000
```
Open `http://<this machine's address>:8000` (binds all interfaces).

## Running the tests

```sh
uv sync --locked                 # installs pytest and pytest-asyncio (dev group)
uv run pytest -q                 # whole suite
uv run pytest tests/test_cache.py            # one file
uv run pytest -k severity                    # tests matching a name
uv run pytest tests/test_cache.py::test_name -x   # one test, stop on first failure
```

`uv sync --locked` installs the dependency versions recorded in `uv.lock`.

The suite needs no network access and no running server. All upstream
services (OSRM, geocoding, Nominatim labels, weather) are replaced by
`httpx.MockTransport` clients serving recorded responses from `tests/fixtures/`
or handcrafted ones. Async tests run automatically (`asyncio_mode = "auto"`).

### Overview

| File | Covers |
|------|--------|
| `test_geocode.py` | Geocoding against recorded 5-city fixtures, fallbacks and overrides |
| `test_routing.py` | OSRM routing with a recorded 5-stop fixture; no-route and mismatch cases |
| `test_sampling.py` | Waypoint counts, interpolation, route pieces and rows |
| `test_schedule.py` | Per-leg departures, monotonic arrivals, time-zone handling |
| `test_weather.py` | Forecast URL building, hour indexing, horizon, chunk fallback |
| `test_severity.py` | Severity rule boundaries, null values, window maximum |
| `test_units.py` | Unit conversions |
| `test_labels.py` | Place labels from Nominatim: precedence, throttling, never-fail |
| `test_cache.py` | SQLite cache: freshness, key normalization, retry schedule, stale serving |
| `test_pipeline.py` | Stop dwell time parsing/validation and an end-to-end trip |
| `test_endpoints.py` | SSE framing for stop-row and result fragments |
| `test_faults.py` | Fault injection per upstream; stale badge and no-data rendering |

Shared fixtures in `tests/conftest.py`: `mock_client(routes)` (an
`httpx.AsyncClient` answering by exact URL, 404 otherwise), `cache` (a real
`Cache` over a temporary SQLite DB), and `no_sleep` (skips backoff and
rate-limit sleeps and records the requested durations).
