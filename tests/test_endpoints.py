"""Endpoint tests (PLAN.md §6.5): SSE framing for stop-row and result fragments."""

import json
import re
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from journey_weather import app as app_module  # noqa: F401  (ensures import)
from journey_weather import labels, pipeline
from journey_weather.app import app
from journey_weather.pipeline import Row, TripResult

DS_HEADER = {"Datastar-Request": "true"}  # real Datastar client always sends this


@pytest.fixture
def client():
    with TestClient(app) as c:  # runs lifespan → opens cache DB
        yield c


def ds(sigs: dict) -> str:
    return "?datastar=" + quote(json.dumps(sigs), safe="")


def events_of(body: str) -> list[dict]:
    """Parse SSE frames; multi-line elements data-lines accumulate."""
    out = []
    for block in body.strip().split("\n\n"):
        typ, kvs, elements = None, {}, []
        for line in block.splitlines():
            if line.startswith("event: "):
                typ = line[7:]
            elif line.startswith("data: "):
                k, _, v = line[6:].partition(" ")
                if k == "elements":
                    elements.append(v)
                else:
                    kvs[k] = v
        if elements:
            kvs["elements"] = "\n".join(elements)
        out.append({"type": typ, **kvs})
    return out


def trip_signals(n: int) -> dict:
    return {
        "trip": {f"s{i}": {"name": f"City{i}", "leave": ""} for i in range(n)},
        "interval": 60,
    }


def test_stop_row_appends_with_selector_and_mode(client):
    evs = events_of(
        client.get("/frag/stop-row" + ds(trip_signals(2)), headers=DS_HEADER).text
    )
    assert len(evs) == 1
    ev = evs[0]
    assert 'id="stop-2"' in ev["elements"] and 'data-bind="trip.s2.name"' in ev["elements"]
    assert 'data-bind="trip.s2.dwell"' in ev["elements"]  # dwell field ships with each row
    assert ev["mode"] == "append" and ev["selector"] == "#stops"


def test_stop_row_disables_at_max(client):
    evs = events_of(
        client.get("/frag/stop-row" + ds(trip_signals(11)), headers=DS_HEADER).text
    )
    assert evs[0]["mode"] == "append"  # 12th row still appended
    assert any("disabled" in ev.get("elements", "") for ev in evs[1:])


def test_result_without_datastar_header_reports_need_two_stops(client):
    body = client.get("/frag/result" + ds({})).text  # no header → signals None
    assert "Need at least 2 stops." in body


def test_result_validation_error_patches_form_errors(client, monkeypatch):
    def boom(cache, signals, *, refresh=False):
        raise pipeline.TripInputError(["Need at least 2 stops."])

    monkeypatch.setattr(pipeline, "plan_trip", boom)
    evs = events_of(
        client.get("/frag/result" + ds({}), headers=DS_HEADER).text
    )
    assert len(evs) == 1
    assert evs[0]["type"] == "datastar-patch-elements"
    assert 'id="form-errors"' in evs[0]["elements"]
    assert "Need at least 2 stops." in evs[0]["elements"]


def test_result_upstream_error_offers_retry(client, monkeypatch):
    from journey_weather.cache import UpstreamError

    def boom(cache, signals, *, refresh=False):
        raise UpstreamError("OSRM", "timeout")

    monkeypatch.setattr(pipeline, "plan_trip", boom)
    body = client.get("/frag/result" + ds({}), headers=DS_HEADER).text
    assert "OSRM is unavailable right now; try again." in body
    assert "Retry" in body


def _mini_result() -> TripResult:
    row0 = Row(
        n=0, kind="stop", place="A, Ax, US", label_id=None, epoch=1,
        local_time="Sat 07:00", local_leave=None, temp_f=70, feels_f=69,
        precip_in=0.0, precip_prob=0, wind_mph=5, gust_mph=9, icon="sun", level="clear",
    )
    row1 = Row(
        n=1, kind="waypoint", place="near 1.00, 2.00", label_id="label-1", epoch=2,
        local_time="Sat 08:00", local_leave=None, temp_f=68, feels_f=67,
        precip_in=0.3, precip_prob=40, wind_mph=45, gust_mph=60, icon="cloud-rain",
        level="warning", leg_mi=50, drive_str="1 h 00 min",
        sentences=["wind: Gusts 60 mph at 08:00 XST near 1.00, 2.00"],
        window=[{"t": "08:00 XST", "temp": 68, "feels": 67, "precip": "0.30", "prob": 40,
                 "wind": 45, "gust": 60, "icon": "cloud-rain", "level": "warning"}],
    )
    return TripResult(
        rows=[row0, row1], map_json='{"pieces":[],"stops":[]}', legend_counts={},
        generated_at=1, oldest_age_s=3600, stale=False, nodata_count=0,
        pending_labels=[(1, 1.0, 2.0)],
    )


def test_result_streams_result_then_label_patches(client, monkeypatch):
    async def fake_plan(cache, signals, *, refresh=False):
        return _mini_result()

    async def fake_label(cache, lat, lon, *, refresh=False):
        assert (lat, lon) == (1.0, 2.0)
        return "Ash Fork"

    monkeypatch.setattr(pipeline, "plan_trip", fake_plan)
    monkeypatch.setattr(labels, "reverse_label", fake_label)
    evs = events_of(
        client.get("/frag/result" + ds({}), headers=DS_HEADER).text
    )
    assert [e["type"] for e in evs] == [
        "datastar-patch-elements", "datastar-patch-signals",
        "datastar-patch-elements", "datastar-patch-elements",
    ]
    assert evs[0]["elements"].strip() == '<div id="form-errors"></div>'
    assert json.loads(evs[1]["signals"]) == {"_routeJson": '{"pieces":[],"stops":[]}'}  # persistent map (§5)
    assert 'id="route-result"' in evs[2]["elements"]
    assert "near 1.00, 2.00" in evs[2]["elements"]  # fallback labels first (§4.8)
    assert "route-map" not in evs[2]["elements"]  # map lives outside the morph region
    assert evs[3]["elements"] == '<span id="label-1">Ash Fork</span>'


def test_map_signal_is_excluded_from_request_echo(client, monkeypatch):
    """Trap: Datastar @get echoes every non-underscore signal in the `datastar`
    query param (bundle default filterSignals exclude=/(^|\\.)_/).  The route
    geometry is ~94 KB for a 334 mi route; echoed, it pushes re-Plan request
    lines past uvicorn's 64 KB h11 cap → silent 400, second Plan "does nothing".
    So the map payload must arrive only via a patch-signals event whose keys
    are all underscore-prefixed."""
    async def fake_plan(cache, signals, *, refresh=False):
        return _mini_result()

    async def fake_label(cache, lat, lon, *, refresh=False):
        return "Ash Fork"

    monkeypatch.setattr(pipeline, "plan_trip", fake_plan)
    monkeypatch.setattr(labels, "reverse_label", fake_label)
    evs = events_of(client.get("/frag/result" + ds({}), headers=DS_HEADER).text)
    patched = [json.loads(e["signals"]) for e in evs if "signals" in e]
    assert any("_routeJson" in p for p in patched)
    for p in patched:
        assert all(k.startswith("_") for k in p)


def test_map_rerenders_when_route_changes(client, monkeypatch):
    """Each Plan with a different route must push that route's geometry into
    `_routeJson` (the signal <route-map data-route> is bound to), and the map
    must stay outside the morphed #route-result region so it is never replaced."""
    routes = iter(
        ['{"pieces":[],"stops":[{"n":0}]}', '{"pieces":[],"stops":[{"n":1}]}']
    )

    async def fake_plan(cache, signals, *, refresh=False):
        r = _mini_result()
        r.map_json = next(routes)
        r.pending_labels = []
        return r

    monkeypatch.setattr(pipeline, "plan_trip", fake_plan)
    sent = []
    for _ in range(2):
        evs = events_of(client.get("/frag/result" + ds({}), headers=DS_HEADER).text)
        patched = [json.loads(e["signals"]) for e in evs if "signals" in e]
        assert len(patched) == 1
        sent.append(patched[0]["_routeJson"])
        assert all("route-map" not in e.get("elements", "") for e in evs)
    assert sent[0] != sent[1]
    assert sent == [
        '{"pieces":[],"stops":[{"n":0}]}',
        '{"pieces":[],"stops":[{"n":1}]}',
    ]
    page = client.get("/").text
    assert 'data-attr:data-route="$_routeJson"' in page


def test_result_escapes_label_html(client, monkeypatch):
    async def fake_plan(cache, signals, *, refresh=False):
        return _mini_result()

    async def fake_label(cache, lat, lon, *, refresh=False):
        return '<img src=x onerror="alert(1)">'

    monkeypatch.setattr(pipeline, "plan_trip", fake_plan)
    monkeypatch.setattr(labels, "reverse_label", fake_label)
    body = client.get("/frag/result" + ds({}), headers=DS_HEADER).text
    tail = body.split('id="label-1"')[-1]
    assert "&lt;img" in tail and "<img" not in tail


def test_index_page_has_form_containers(client):
    body = client.get("/").text
    for needle in ('id="stops"', 'id="form-errors"', 'id="route-result"',
                   '<route-map id="trip-map"', 'data-attr:data-route="$_routeJson"',
                   'data-bind="trip.s0.name"', 'data-bind="trip.s0.dwell"', 'data-bind="interval"', "data-indicator:planning"):
        assert needle in body


def test_datastar_loads_only_behind_the_registration_guard(client):
    """Trap 1 regression: a binding on an unregistered wa-* element silently
    connects to nothing (blank form fields, no error). base.html must assert
    every imported component actually registered and boot Datastar via
    `await import` only after that check — no standalone datastar script tag
    may exist that could bypass the guard."""
    head = client.get("/").text.split("</head>")[0]
    assert re.search(r'<script[^>]*src="[^"]*datastar', head) is None
    guards = re.findall(r'<script type="module">(.*?)</script>', head, re.S)
    assert len(guards) == 1
    guard = guards[0]
    imported = set(re.findall(r"vendor/webawesome/components/([a-z-]+)/", guard))
    required = set(re.findall(r"'wa-([a-z-]+)'", guard))
    assert imported == required
    assert guard.index("if (missing.length) throw") < guard.index(
        "await import('/static/vendor/datastar/datastar.js')"
    )
    # Every wa-* tag any template can render must be in the guarded set, or
    # its data-bind would connect to an undefined custom element.
    tpl_dir = Path(app_module.__file__).parent / "templates"
    used = set()
    for f in tpl_dir.glob("*.html"):
        used.update(re.findall(r"<wa-([a-z-]+)[\s>]", f.read_text()))
    assert used <= required, f"unguarded wa tags in templates: {sorted(used - required)}"


def test_result_summary_shows_counts_not_dict_methods(client, monkeypatch):
    """Regression: `legend_counts.clear` resolved to dict.clear, not the key."""
    async def fake_plan(cache, signals, *, refresh=False):
        r = _mini_result()
        r.legend_counts = {"clear": 8, "warning": 3, "severe": 1}
        return r

    async def fake_label(cache, lat, lon, *, refresh=False):
        return "Ash Fork"

    monkeypatch.setattr(pipeline, "plan_trip", fake_plan)
    monkeypatch.setattr(labels, "reverse_label", fake_label)
    body = client.get("/frag/result" + ds({}), headers=DS_HEADER).text
    assert "<built-in method" not in body
    assert 'summary-clear">8<' in body
    assert 'summary-warning">3<' in body
    assert 'summary-severe">1<' in body


# --- dynamic leg preview (PLAN.md §10) ---------------------------------------


def _preview():
    return pipeline.LegPreview(
        from_place="A, Ax, US", to_place="B, Bx, US", miles=123.4,
        duration_s=7200, coords=[(1.0, 2.0), (3.0, 4.0)],
    )


def test_leg_preview_shows_miles_time_and_path(client, monkeypatch):
    seen = []

    async def fake(cache, prev, cur, *, refresh=False):
        seen.append((prev, cur))
        return _preview()

    monkeypatch.setattr(pipeline, "plan_leg", fake)
    sigs = {"trip": {"s0": {"name": "A"}, "s1": {"name": ""}, "s2": {"name": "B"}}}
    evs = events_of(client.get("/frag/leg-preview?i=2&" + ds(sigs)[1:], headers=DS_HEADER).text)
    assert seen == [("A", "B")]  # skips the blank row
    assert 'id="leg-2"' in evs[0]["elements"]
    assert "123 mi" in evs[0]["elements"] and "2.0 h" in evs[0]["elements"]
    assert evs[1]["type"] == "datastar-patch-signals"
    route = json.loads(json.loads(evs[1]["signals"])["_routeJson"])
    assert route["pieces"][0]["coords"] == [[1.0, 2.0], [3.0, 4.0]]


def test_leg_preview_without_predecessor_clears(client):
    sigs = {"trip": {"s0": {"name": "A"}, "s1": {"name": ""}}}
    for i in (0, 1):
        evs = events_of(client.get(f"/frag/leg-preview?i={i}&" + ds(sigs)[1:], headers=DS_HEADER).text)
        assert len(evs) == 1 and f'id="leg-{i}"' in evs[0]["elements"]
        assert "mi" not in evs[0]["elements"]


def test_leg_preview_errors_render_in_row(client, monkeypatch):
    from journey_weather.cache import UpstreamError

    async def not_found(cache, prev, cur, *, refresh=False):
        raise pipeline.TripInputError(["Couldn't find “B”."])

    async def down(cache, prev, cur, *, refresh=False):
        raise UpstreamError("OSRM", "timeout")

    sigs = {"trip": {"s0": {"name": "A"}, "s1": {"name": "B"}}}
    monkeypatch.setattr(pipeline, "plan_leg", not_found)
    body = client.get("/frag/leg-preview?i=1&" + ds(sigs)[1:], headers=DS_HEADER).text
    assert "Couldn&#39;t find" in body or "Couldn't find" in body or "find “B”" in body
    monkeypatch.setattr(pipeline, "plan_leg", down)
    body = client.get("/frag/leg-preview?i=1&" + ds(sigs)[1:], headers=DS_HEADER).text
    assert "OSRM is unavailable" in body


def test_stop_row_has_leg_preview_hook(client):
    evs = events_of(client.get("/frag/stop-row" + ds(trip_signals(2)), headers=DS_HEADER).text)
    assert "/frag/leg-preview?i=2" in evs[0]["elements"]
    assert 'id="leg-2"' in evs[0]["elements"]


def test_previous_stop_name():
    sigs = {"trip": {"s0": {"name": "A"}, "s1": {"name": " "}, "s2": {"name": "C"}}}
    assert pipeline.previous_stop_name(sigs, 2) == ("A", "C")
    assert pipeline.previous_stop_name(sigs, 1) is None
    assert pipeline.previous_stop_name(sigs, 0) is None
