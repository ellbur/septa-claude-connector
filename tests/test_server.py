"""End-to-end tests through a real MCP client.

Schedule tests need a GTFS file: set SEPTA_GTFS_ZIP to a downloaded gtfs_public.zip
(or google_rail.zip), otherwise the server downloads the current one.
Live-API tests use the mock in mock_septa_api.py.
"""

from __future__ import annotations

import io
import json
import os
import sys
import zipfile
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import anyio
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import mock_septa_api  # noqa: E402

_mock = mock_septa_api.start()
os.environ["SEPTA_API_BASE"] = f"http://127.0.0.1:{_mock.server_port}/api"
os.environ["SEPTA_GTFSRT_BASE"] = f"http://127.0.0.1:{_mock.server_port}/gtfsrt"

from mcp import Client  # noqa: E402

from septa_mcp import bus, geocode, gtfs, metro, realtime, server  # noqa: E402
from septa_mcp.server import parse_clock, parse_date  # noqa: E402

# In case realtime was imported (e.g. by test_live.py) before the env var was set.
realtime.BASE_URL = os.environ["SEPTA_API_BASE"]
realtime.GTFSRT_BASE = os.environ["SEPTA_GTFSRT_BASE"]
geocode.GEOCODER_URL = f"http://127.0.0.1:{_mock.server_port}/nominatim/search"
geocode.MIN_INTERVAL = 0


def _no_fetches_running(seconds: float = 15):
    import time
    end = time.monotonic() + seconds
    while any(lock.locked() for lock in list(realtime._url_locks.values())) and time.monotonic() < end:
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def _fresh_api_cache():
    _no_fetches_running()  # so an earlier test's background fetch can't fill this one's cache
    realtime.clear_cache()
    geocode.clear_cache()
    yield
    _no_fetches_running()


def call(tool: str, args: dict) -> dict:
    async def go():
        async with Client(server.mcp) as c:
            r = await c.call_tool(tool, args)
            assert not r.is_error, r
            if r.structured_content is not None:
                sc = r.structured_content
                return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
            return json.loads(r.content[0].text)

    return anyio.run(go)


def next_weekday(wd: int) -> date:
    feed = server.feeds.get()
    start, end = feed.feed_range()
    d = max(start, date.today())
    while d.weekday() != wd:
        d = date.fromordinal(d.toordinal() + 1)
    assert d <= end
    return d


# -- parsing -------------------------------------------------------------------


def test_parse_date():
    sat = date(2026, 10, 24)  # a Saturday
    assert parse_date("saturday", sat) == sat
    assert parse_date("next saturday", sat) == date(2026, 10, 31)
    assert parse_date("Sun", sat) == date(2026, 10, 25)
    assert parse_date("tomorrow", sat) == date(2026, 10, 25)
    assert parse_date("2026-11-03", sat) == date(2026, 11, 3)
    assert parse_date("11/3", sat) == date(2026, 11, 3)


def test_parse_clock():
    assert parse_clock("7:30 AM").hour == 7
    assert parse_clock("12am").hour == 0
    assert parse_clock("12 pm").hour == 12
    assert parse_clock("19:05").minute == 5
    assert parse_clock("noon").hour == 12


# -- schedule (GTFS) -------------------------------------------------------------


def test_jefferson_to_swarthmore_saturday_morning():
    sat = next_weekday(5)
    r = call("train_schedule", {
        "from_station": "Jefferson", "to_station": "Swarthmore",
        "date": sat.isoformat(), "depart_after": "05:00", "depart_before": "12:00",
    })
    assert r["from"] == "Jefferson Station" and r["to"] == "Swarthmore"
    assert r["weekday"] == "Saturday"
    assert r["window"] == f"{sat:%a %b} {sat.day}, 5:00 AM – 12:00 PM"
    trains = r["trains"]
    # Saturday Media/Wawa service is roughly hourly; these are through-routed trains
    # that a naive GTFS query would miss.
    assert len(trains) >= 4
    # Named by where the train ends up, as platform boards show it, not by line.
    assert all(t["final_stop"] == "Wawa" and "line" not in t for t in trains)
    # depart/arrive name their stations, so "arrive" isn't read as the final stop's time.
    assert all(t["board_at"] == "Jefferson Station" and t["get_off_at"] == "Swarthmore" for t in trains)
    t = trains[0]
    assert t["summary"] == (f"Train {t['train']} (final stop Wawa) leaves Jefferson Station at {t['depart']} "
                            f"and arrives at Swarthmore at {t['arrive']}.")
    assert all(20 <= t["duration_min"] <= 50 for t in trains)


def test_ambiguous_station():
    r = call("train_schedule", {"from_station": "Chestnut Hill", "to_station": "Jefferson"})
    assert "candidates" in r and "Chestnut Hill East" in r["candidates"]


def test_transfer_itinerary():
    mon = next_weekday(0)
    r = call("train_schedule", {
        "from_station": "Cynwyd", "to_station": "Media", "date": mon.isoformat(),
        "depart_after": "06:00", "depart_before": "10:00",
    })
    assert r.get("itineraries"), r
    assert r["itineraries"][0]["transfer_at"] in {
        "Suburban Station", "Gray 30th St Station", "Jefferson Station", "Penn Medicine Station"
    }
    it = r["itineraries"][0]
    assert it["summary"].startswith(f"Leave Cynwyd at {it['depart']}")
    assert f"change at {it['transfer_at']}" in it["summary"] and it["summary"].endswith(f"arrive at Media at {it['arrive']}.")


def test_find_station():
    r = call("find_station", {"query": "30th street"})
    assert r["stations"][0]["name"] == "Gray 30th St Station"


# -- real-time (mocked) ----------------------------------------------------------


def last(path: str) -> dict:
    """The query of the latest mock request to path (the board check may look up trains
    after the board itself)."""
    return next(q for p, q in reversed(mock_septa_api.REQUESTS) if p.startswith(path))


def test_next_trains_live():
    mock_septa_api.REQUESTS.clear()
    r = call("next_trains", {"from_station": "Jefferson", "to_station": "Swarthmore", "count": 2})
    assert r["source"] == "SEPTA real-time API"
    # 5301 left hours ago; the real API still lists such trains and they must be dropped.
    # Trains the timetable had leaving in the last few minutes (real clock) come first.
    r["trains"] = [t for t in r["trains"] if not t.get("likely_departed")]
    assert [t["train"] for t in r["trains"]] == ["5317", "5321"]
    assert r["trains"][0]["status"] == "3 min" and r["trains"][0]["direct"] is True
    assert r["trains"][0]["board_at"] == "Jefferson Station" and r["trains"][0]["get_off_at"] == "Swarthmore"
    assert "arrives at Swarthmore" in r["trains"][0]["summary"] and r["trains"][0]["summary"].endswith("(3 min late).")
    q = last("/api/NextToArrive")
    assert q["req1"] == ["Jefferson Station"] and q["req2"] == ["Swarthmore"]


def test_api_station_name_translation():
    mock_septa_api.REQUESTS.clear()
    call("next_trains", {"from_station": "Temple", "to_station": "Morton"})
    q = last("/api/NextToArrive")
    assert q["req1"] == ["Temple U"] and q["req2"] == ["Morton"]

    r = call("next_trains", {"from_station": "30th Street", "to_station": "Wayne"})
    assert r["source"] == "SEPTA real-time API", r
    q = last("/api/NextToArrive")
    assert q["req1"] == ["30th Street Station"] and q["req2"] == ["Wayne Station"]

    call("station_departures", {"station": "Wayne"})
    q = last("/api/Arrivals")
    assert q["station"] == ["Wayne"]  # Arrivals wants the plain name


def test_api_error_message_surfaces():
    with pytest.raises(realtime.SeptaAPIError, match="'Fort Washington' is not a valid station"):
        realtime._get("/NextToArrive/index.php", {"req1": "Fort Washington", "req2": "Jefferson Station"})


def test_api_responses_cached_briefly(monkeypatch):
    before = len(mock_septa_api.REQUESTS)
    realtime.train_view()
    realtime.train_view()
    assert len(mock_septa_api.REQUESTS) == before + 1
    monkeypatch.setattr(realtime, "CACHE_SECONDS", 0)
    realtime.clear_cache()
    realtime.train_view()
    realtime.train_view()
    assert len(mock_septa_api.REQUESTS) == before + 3


def test_api_rate_limit(monkeypatch):
    monkeypatch.setattr(realtime, "MAX_PER_MINUTE", 2)
    realtime.train_view()
    realtime.rail_alerts()
    realtime.train_view()  # cached, doesn't count
    with pytest.raises(realtime.SeptaAPIError, match=r"limit of 2 requests per minute.*shared by all its users"):
        realtime.train_schedule_live("5305")
    # Tools still answer from the timetable when the live API is throttled.
    r = call("next_trains", {"from_station": "Jefferson", "to_station": "Swarthmore"})
    assert r["source"] == "published schedule (live data unavailable)" and "limit of 2" in r["live_error"], r


def test_station_departures():
    r = call("station_departures", {"station": "Jefferson"})
    assert r["southbound"][0]["train"] == "5317"
    assert r["southbound"][0]["track"] == "4"  # track change wins
    assert r["southbound"][0]["departs"] == "10:38 AM"
    assert "title" not in r  # SEPTA's heading timestamp is UTC; must not leak through


def test_train_status():
    r = call("train_status", {"train_number": "#5317"})
    assert r["position"]["minutes_late"] == 3
    assert r["position"]["next_stop"] == "Jefferson Station"
    assert r["stops"][1]["estimated"] == "10:41 am"
    assert r["stops"][1]["actual"] is None  # SEPTA's "na"


def test_train_status_unknown_train():
    r = call("train_status", {"train_number": "9999"})
    assert r["position"] is None
    assert "No train found" in r["stops_error"]


def test_rail_alerts():
    r = call("service_alerts", {"line": "Media/Wawa Line"})
    assert r["count"] == 1
    assert r["alerts"][0]["advisory"] == (
        "Track Work\nTrack work near Secane this weekend; expect delays of up to 10 minutes."
    )
    assert "last_updated" not in r["alerts"][0]


def test_alerts_by_mode():
    r = call("service_alerts", {"mode": "regional_rail"})
    # The alerts feed files the subway under rr_route_* too.
    assert [a["route_id"] for a in r["alerts"]] == ["rr_route_med", "rr_route_wilm", "WTR"]
    r = call("service_alerts", {"mode": "metro"})
    # The GTFS-realtime T1 alert repeats trolley_route_10's and the M1 one is over.
    assert [(a["route_id"], a["lines"]) for a in r["alerts"]] == [
        ("rr_route_mfo", ["L1"]), ("trolley_route_10", ["T1"]), ("L1", ["L1"]), ("B1", ["B1"])
    ]


def test_alerts_without_filters_summarize_buses():
    r = call("service_alerts", {})
    assert {a["mode"] for a in r["alerts"]} == {"regional_rail", "metro"}  # no app or bus rows
    assert r["bus_routes_with_alerts"] == ["42", "76"]


def test_alerts_by_line_across_modes():
    assert [a["route_id"] for a in call("service_alerts", {"line": "MFL"})["alerts"]] == ["rr_route_mfo", "L1"]
    assert [a["route_id"] for a in call("service_alerts", {"line": "Route 10"})["alerts"]] == ["trolley_route_10"]
    (bus,) = call("service_alerts", {"line": "42"})["alerts"]
    assert bus["detour"].startswith("EB via Spruce St")
    assert (bus["detour_from"], bus["detour_starts"]) == ("Spruce & 38th", "10/26/2026 7:41 AM")
    r = call("service_alerts", {"line": "T3"})
    assert r["alerts"] == [] and "Media/Elwyn" in r["lines_with_alerts"]


def test_alerts_from_gtfs_realtime():
    """Alerts only SEPTA's GTFS-realtime feeds carry, in the JSON alerts' shape."""
    (closed,) = [a for a in realtime.alerts() if a["route_id"] == "L1"]
    assert closed["mode"] == "metro" and closed["lines"] == ["L1"]
    assert closed["advisory"].startswith("11th St Station Closed\n11th St and the 11th St concourse is closed")
    assert closed["starts"] and closed["ends"] and "upcoming" not in closed
    (platforms,) = [a for a in realtime.alerts() if a["route_id"] == "B1"]
    assert platforms["upcoming"] is True
    (detour,) = call("service_alerts", {"line": "76"})["alerts"]
    assert (detour["detour"], detour["detour_reason"]) == (
        "SB via Frankford Ave, Right on Girard Ave, Reg Rt", "Motorcycle Toy Run")
    (wtr,) = call("service_alerts", {"line": "West Trenton"})["alerts"]
    assert wtr["advisory"].startswith("West Trenton Station Waiting Room Closed")
    # Single cancelled trips aren't listed.
    assert not any("Trip cancellation" in str(a) for a in realtime.alerts())


def test_alerts_without_gtfs_realtime(monkeypatch):
    monkeypatch.setattr(realtime, "GTFSRT_BASE", realtime.GTFSRT_BASE + "/missing")
    assert [a["route_id"] for a in call("service_alerts", {"line": "MFL"})["alerts"]] == ["rr_route_mfo"]


def test_gtfsrt_round_trip():
    from septa_mcp import gtfsrt

    a = gtfsrt.Alert("9", [(1, 2), (3, None)], ["L1", "B3"], ["283"], ["123"], "construction", "detour",
                     "severe", "https://example.com", "Header", "Text")
    assert gtfsrt.parse_alerts(gtfsrt.encode_alerts([a])) == [a]


def test_metro_trips_include_line_alerts():
    r = call("metro_schedule", {"from_stop": "13th St", "to_stop": "46th St", "line": "L1",
                                "date": next_weekday(1).isoformat(), "depart_after": "10:00"})
    assert r["trips"]
    assert any(a["advisory"].startswith("11th St Station Closed") for a in r["service_alerts"])
    assert not any(a["mode"] != "metro" or "L1" not in a["lines"] for a in r["service_alerts"])
    assert "station_note" not in r

    r = call("metro_departures", {"stop": "13th St", "line": "L1"})
    assert any(a["advisory"].startswith("11th St Station Closed") for a in r["service_alerts"])


def test_closed_station_points_to_its_alert():
    # 11th St is closed: it's not in the schedule, and its name is close to 13th St's.
    r = call("metro_schedule", {"from_stop": "11th St", "to_stop": "46th St", "line": "L1",
                                "date": next_weekday(1).isoformat(), "depart_after": "10:00"})
    assert r["from"] == "13th St"
    assert r["station_note"].startswith("SEPTA has an alert about '11th St' (see service_alerts): it may be closed. 13th St")
    assert any(a["advisory"].startswith("11th St Station Closed") for a in r["service_alerts"])

    r = call("find_metro_stop", {"query": "11th St"})
    assert "No current station is named '11th St'" in r["note"]
    assert [a["route_id"] for a in r["service_alerts"]] == ["L1"]
    assert "service_alerts" not in call("find_metro_stop", {"query": "46th St"})
    # Without a line, the closest name is a trolley stop.
    r = call("metro_departures", {"stop": "11th Street Station"})
    assert r["stop"] == "Girard Av & 11th St"
    assert "alert about '11th Street Station'" in r["station_note"]
    assert "L1" in [a["route_id"] for a in r["service_alerts"]]
    # A name too far from any station's gets the alerts with the error.
    r = call("metro_departures", {"stop": "11th St Station Concourse"})
    assert "error" in r and [a["route_id"] for a in r["service_alerts"]] == ["L1"]


def test_close_name_without_alert_is_flagged():
    r = call("metro_schedule", {"from_stop": "Spring Gardn", "to_stop": "13th St", "line": "L1",
                                "date": next_weekday(1).isoformat(), "depart_after": "10:00"})
    assert r["station_note"].startswith("No current stop is named 'Spring Gardn', so Spring Garden")
    # Aliases and exact names aren't substitutions.
    r = call("metro_schedule", {"from_stop": "City Hall", "to_stop": "46th Street",
                                "date": next_weekday(1).isoformat(), "depart_after": "10:00"})
    assert "station_note" not in r


def test_empty_results_include_line_alerts():
    r = call("next_trains", {"from_station": "Suburban", "to_station": "Wilmington"})
    assert r["trains"] == []
    # Only the line shared by both stations, not every line through Suburban.
    assert [a["route_id"] for a in r["service_alerts"]] == ["rr_route_wilm"]

    r = call("station_departures", {"station": "Wilmington"})
    assert [a["route_id"] for a in r["service_alerts"]] == ["rr_route_wilm"]

    r = call("train_schedule", {
        "from_station": "Suburban", "to_station": "Wilmington",
        "date": next_weekday(2).isoformat(), "depart_after": "02:00", "depart_before": "02:30",
    })
    assert r["trains"] == []
    assert [a["route_id"] for a in r["service_alerts"]] == ["rr_route_wilm"]


def test_whole_day_window_shows_it_runs_into_next_morning():
    day = server.now().date() + timedelta(days=1)  # not today, whose window starts now
    r = call("train_schedule", {"from_station": "Jefferson", "to_station": "Swarthmore", "date": day.isoformat()})
    nxt = day + timedelta(days=1)
    assert r["window"] == f"{day:%a %b} {day.day}, 12:00 AM – {nxt:%a %b} {nxt.day}, 3:30 AM (next day)"


def test_times_after_midnight_marked_next_day():
    sat = next_weekday(5)
    r = call("train_schedule", {
        "from_station": "Jefferson", "to_station": "Swarthmore", "date": sat.isoformat(), "depart_after": "23:00",
    })
    late = [t for t in r["trains"] if t["depart"].endswith("PM")]
    assert late and any(t["arrive"].endswith("AM (next day)") for t in late), r["trains"]


def _cut_off_before(monkeypatch, dest_name: str, day: date | None = None):
    """Pretend trains stop short of dest_name on `day` (default today), as during a
    shuttle-bus replacement."""
    feed = server.feeds.get(day)
    real = feed.direct_rides
    monkeypatch.setattr(feed, "direct_rides", lambda o, d, *a: [] if d.name == dest_name else real(o, d, *a))
    monkeypatch.setattr(feed, "transfer_journeys", lambda *a: [])


def test_partial_service_when_trains_stop_short(monkeypatch):
    day = next_weekday(5)
    _cut_off_before(monkeypatch, "Swarthmore", day)
    r = call("train_schedule", {
        "from_station": "Jefferson", "to_station": "Swarthmore",
        "date": day.isoformat(), "depart_after": "05:00", "depart_before": "12:00",
    })
    assert r["trains"] == []
    # Morton is the stop before Swarthmore on the Media/Wawa Line.
    assert r["partial_service"]["rail_service_ends_at"] == "Morton"
    assert r["partial_service"]["trains"][0]["depart"] == "6:38 AM"
    assert "as far as Morton" in r["note"]


def test_partial_service_live(monkeypatch):
    _cut_off_before(monkeypatch, "Wilmington")
    monkeypatch.setattr(server, "now", lambda: datetime.combine(next_weekday(0), dtime(12, 0), server.TZ))
    r = call("next_trains", {"from_station": "Suburban", "to_station": "Wilmington"})
    assert r["trains"] == []  # the mock has no Wilmington trains
    assert r["partial_service"]["rail_service_ends_at"] == "Claymont Transit Center"
    assert r["partial_service"]["trains"][0]["train"] == "5317"  # from the live API (mock)
    assert "shuttle bus from Claymont Transit Center" in r["note"]


def test_partial_service_reports_rate_limit(monkeypatch):
    _cut_off_before(monkeypatch, "Wilmington")
    monkeypatch.setattr(server, "now", lambda: datetime.combine(next_weekday(0), dtime(12, 0), server.TZ))
    monkeypatch.setattr(realtime, "MAX_PER_MINUTE", 2)  # next_trains + alerts use both
    r = call("next_trains", {"from_station": "Suburban", "to_station": "Wilmington"})
    p = r["partial_service"]
    assert p["source"] == "published schedule" and p["trains"]
    assert "limit of 2 requests per minute" in p["live_error"]


def test_no_partial_service_without_a_through_route():
    r = call("train_schedule", {"from_station": "Cynwyd", "to_station": "Media",
                                "date": next_weekday(0).isoformat(), "depart_after": "02:00", "depart_before": "02:30"})
    assert "partial_service" not in r


def test_nonempty_results_omit_alerts():
    assert "service_alerts" not in call("next_trains", {"from_station": "Jefferson", "to_station": "Swarthmore"})
    assert "service_alerts" not in call("station_departures", {"station": "Jefferson"})


def test_live_api_down_falls_back_to_schedule(monkeypatch):
    monkeypatch.setattr(realtime, "BASE_URL", "http://127.0.0.1:9/api")
    r = call("next_trains", {"from_station": "Jefferson", "to_station": "Swarthmore"})
    assert r["source"].startswith("published schedule")
    assert "live_error" in r


def test_schedule_source_explains_feed_version():
    src = call("train_schedule", {"from_station": "Jefferson", "to_station": "Swarthmore"})["schedule_source"]
    start, end = src["valid_from"], src["valid_until"]
    assert all(start < d <= end for d in src["timetable_changes_included"])
    assert "doesn't mean the data is stale" in src["note"]


def test_todays_timetable_even_before_newest_feed_starts():
    # SEPTA publishes each feed days before it starts; until then today needs the old one.
    today = server.now().date()
    start, end = server.feeds.get(today).feed_range()
    assert start <= today <= end
    r = call("train_schedule", {"from_station": "Jefferson", "to_station": "Swarthmore", "date": "today"})
    assert "warning" not in r, r


def _fake_urlopen(monkeypatch, responses):
    """urlopen returning responses[url prefix] (bytes, or an exception to raise); records URLs."""
    asked = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def urlopen(req, *a, **k):
        url = req.full_url if hasattr(req, "full_url") else req
        asked.append(url)
        for prefix, body in responses.items():
            if url.startswith(prefix):
                if isinstance(body, Exception):
                    raise body
                return Resp(body)
        raise OSError(f"unexpected {url}")

    monkeypatch.setattr(gtfs.urllib.request, "urlopen", urlopen)
    return asked


GIT_REFS = (
    b"001e# service=git-upload-pack\n0000"
    b"00b3" + b"4" * 40 + b" HEAD\x00multi_ack thin-pack side-band\n"
    b"003f" + b"4" * 40 + b" refs/heads/master\n"
    + b"".join(b"0040" + b"4" * 40 + b" refs/tags/" + t + b"\n"
               for t in (b"v202609061", b"v202609270", b"v202609271", b"v202611010", b"v20261115"))
    + b"0043" + b"4" * 40 + b" refs/tags/v202609271^{}\n0000"
)


def test_release_in_effect_is_newest_started(monkeypatch):
    asked = _fake_urlopen(monkeypatch, {gtfs.RELEASE_REFS: GIT_REFS})
    fm = gtfs.FeedManager()
    assert fm._releases_for(date(2026, 10, 28)) == ["v202609271", "v202609270", "v202609061"]
    assert fm._releases_for(date(2026, 11, 1))[0] == "v202611010"
    assert len(asked) == 1  # the list is cached


def test_release_list_falls_back_to_github_api(monkeypatch):
    releases = [{"tag_name": t} for t in ("v202611010", "v202609271", "v202609270", "v202609061")]
    releases.append({"tag_name": "v202610250", "draft": True})
    _fake_urlopen(monkeypatch, {gtfs.RELEASE_REFS: OSError("git down"), gtfs.RELEASES_API: json.dumps(releases).encode()})
    assert gtfs.FeedManager()._releases_for(date(2026, 10, 28))[0] == "v202609271"


def test_next_trains_use_final_stop_not_line():
    feed = server.feeds.get()
    today = server.now().date()
    active = feed.services_on(today)
    # A through-routed train running today: its live line name is the first segment's.
    t = next(t for t in feed.trips.values() if t.service_id in active and t.trip_id in feed.next_trip
             and t.trip_id not in feed.prev_trip)
    live = {"train": t.train, "line": feed.route_name(t.route_id), "depart": "1:00PM", "arrive": "1:30PM"}
    out = server._with_final_stop(feed, live, "Suburban Station", "Wayne")
    assert list(out)[:7] == ["summary", "train", "final_stop", "board_at", "depart", "get_off_at", "arrive"]
    assert "line" not in out
    last = list(feed._chain_forward(t, active))[-1]
    assert out["final_stop"] == last.headsign
    # Unknown trains keep the line, since there's nothing better to say.
    assert server._with_final_stop(feed, {"train": "0000", "line": "Airport"}, "A", "B")["line"] == "Airport"


def test_next_trains_connection_names_each_legs_stations():
    feed = server.feeds.get()
    live = [{"train": "0000", "line": "Paoli/Thorndale", "depart": "1:00PM", "arrive": "1:10PM", "direct": False,
             "connection": {"at": "Temple U", "train": "0001", "line": "Lansdale/Doylestown",
                            "depart": "1:20PM", "arrive": "2:00PM"}}]
    (t,) = server._with_final_stops(feed, live, "Wayne", "Lansdale")
    assert (t["board_at"], t["get_off_at"]) == ("Wayne", "Temple University")  # API name translated
    c = t["connection"]
    assert (c["board_at"], c["get_off_at"]) == ("Temple University", "Lansdale") and "at" not in c


# -- trains SEPTA's live board drops while they're running late ------------------


def _dropped_setup(monkeypatch, to_station=None):
    """A weekday morning a few minutes after `late` was due to leave Jefferson. SEPTA's
    board lists none of the scheduled trains; `late` is running 8 minutes behind, `gone`
    has left, though its lateness alone doesn't show it, and the rest aren't running."""
    feed = server.feeds.get()
    day = next_weekday(1)
    jeff = feed.resolve_station("Jefferson")
    start = datetime.combine(day, dtime(9, 0), server.TZ)
    if to_station:
        dest = feed.resolve_station(to_station)
        deps = [{"train": r.train, "depart": r.depart_dt, "arrive": r.arrive_dt}
                for r in feed.direct_rides(jeff, dest, start, start + timedelta(hours=3))]
    else:
        deps = feed.departures(jeff, start, start + timedelta(hours=3))
    gone, late = deps[0], deps[1]
    current = late["depart"] + timedelta(minutes=4)
    assert current - gone["depart"] < timedelta(minutes=server.DROPPED_LOOKBACK_MIN)
    monkeypatch.setattr(server, "now", lambda: current)

    def clock(dt):
        return gtfs.fmt_time(dt).lower()

    positions = [
        {"trainno": late["train"], "late": 8, "currentstop": "Temple U", "nextstop": "Jefferson Station",
         "TRACK": "1", "TRACK_CHANGE": ""},
        # Late enough that only its stop-by-stop actual time shows it left.
        {"trainno": gone["train"], "late": int((current - gone["depart"]).total_seconds() // 60),
         "currentstop": "Somewhere", "nextstop": "Elsewhere"},
    ]
    stops = {
        late["train"]: [
            {"station": "Jefferson Station", "scheduled": clock(late["depart"]),
             "estimated": clock(late["depart"] + timedelta(minutes=8)), "actual": None},
            *([{"station": "Some API Name", "scheduled": clock(late["arrive"]),
                "estimated": clock(late["arrive"] + timedelta(minutes=7)), "actual": None}] if to_station else []),
        ],
        # Named differently from GTFS: found by its scheduled time.
        gone["train"]: [{"station": "Jefferson", "scheduled": clock(gone["depart"]),
                         "estimated": clock(gone["depart"]), "actual": clock(gone["depart"])}],
    }
    monkeypatch.setattr(realtime, "train_view", lambda: positions)
    monkeypatch.setattr(realtime, "train_schedule_live", lambda t: stops.get(t, []))
    monkeypatch.setattr(realtime, "arrivals", lambda *a: {"northbound": [], "southbound": []})
    monkeypatch.setattr(realtime, "next_to_arrive", lambda *a: [])
    return gone, late, current


def test_board_check_finds_late_train_dropped_from_board(monkeypatch):
    gone, late, current = _dropped_setup(monkeypatch)
    r = call("station_departures", {"station": "Jefferson"})
    listed = r["northbound"] + r["southbound"]
    trains = {t["train"]: t for t in listed}
    assert gone["train"] not in trains  # it has an actual departure time
    t = trains[late["train"]]
    assert t in r[server._bucket(late["train"])]
    assert t["on_live_board"] is False and t["status"] == "8 min late"
    assert t["scheduled_depart"] == gtfs.fmt_time(late["depart"])
    assert t["expected_depart"] == gtfs.fmt_time(late["depart"] + timedelta(minutes=8))
    assert t["current_stop"] == "Temple U" and t["track"] == "1"
    assert "hasn't left Jefferson Station yet" in t["summary"]
    assert "don't tell riders they've gone" in r["board_note"]
    # Scheduled trains that aren't running (cancelled, replaced by buses) aren't guessed at.
    assert [x["train"] for x in listed] == [late["train"]]


def test_board_check_respects_direction(monkeypatch):
    gone, late, _ = _dropped_setup(monkeypatch)
    want = "N" if server._bucket(late["train"]) == "northbound" else "S"
    other = "S" if want == "N" else "N"
    r = call("station_departures", {"station": "Jefferson", "direction": other})
    assert late["train"] not in [t["train"] for t in r["northbound"] + r["southbound"]]
    r = call("station_departures", {"station": "Jefferson", "direction": want})
    assert late["train"] in [t["train"] for t in r["northbound"] + r["southbound"]]


def test_next_trains_finds_late_train_dropped_from_board(monkeypatch):
    gone, late, _ = _dropped_setup(monkeypatch, to_station="Temple")
    r = call("next_trains", {"from_station": "Jefferson", "to_station": "Temple"})
    t = r["trains"][0]
    assert t["train"] == late["train"] and t["on_live_board"] is False
    assert t["get_off_at"] == "Temple University"
    assert t["expected_arrive"] == gtfs.fmt_time(late["arrive"] + timedelta(minutes=7))
    assert gone["train"] not in [x["train"] for x in r["trains"]]
    assert "board_note" in r


def test_next_trains_lists_trains_that_just_left(monkeypatch):
    """A train that left a few minutes ago comes first, marked likely_departed, with its
    live lateness; past trains are capped at count and don't use up the upcoming ones."""
    feed = server.feeds.get()
    jeff, temple = feed.resolve_station("Jefferson"), feed.resolve_station("Temple")
    start = datetime.combine(next_weekday(1), dtime(9, 0), server.TZ)
    rides = feed.direct_rides(jeff, temple, start, start + timedelta(hours=3))
    # Two trains a few minutes apart, then the time just after the second one left.
    i = next(i for i in range(1, len(rides))
             if timedelta(0) < rides[i].depart_dt - rides[i - 1].depart_dt <= timedelta(minutes=6))
    earlier, just_left = rides[i - 1], rides[i]
    current = just_left.depart_dt + timedelta(minutes=3)
    monkeypatch.setattr(server, "now", lambda: current)
    upcoming = [{"train": "9999", "line": "X", "depart": "11:59PM", "arrive": "11:59PM", "status": "On Time"}]
    monkeypatch.setattr(realtime, "next_to_arrive", lambda *a: upcoming)
    monkeypatch.setattr(realtime, "train_view", lambda: [
        {"trainno": just_left.train, "late": 2, "currentstop": "Temple U"}])
    monkeypatch.setattr(realtime, "train_schedule_live", lambda t: [
        {"station": "Jefferson Station", "scheduled": "x", "estimated": "x", "actual": "9:00 am"}])

    r = call("next_trains", {"from_station": "Jefferson", "to_station": "Temple", "count": 1})
    assert [t["train"] for t in r["trains"]] == [just_left.train, "9999"]
    t = r["trains"][0]
    assert t["likely_departed"] is True and t["status"] == "2 min late"
    assert t["expected_arrive"] == gtfs.fmt_time(just_left.arrive_dt + timedelta(minutes=2))
    assert "has likely departed" in t["summary"]

    r = call("next_trains", {"from_station": "Jefferson", "to_station": "Temple", "count": 5})
    past = [t["train"] for t in r["trains"] if t.get("likely_departed")]
    assert past[-2:] == [earlier.train, just_left.train] and r["trains"][-1]["train"] == "9999"
    assert all(current - x.depart_dt <= timedelta(minutes=server.RECENT_LOOKBACK_MIN)
               for x in rides if x.train in past)


def test_board_check_skips_trains_on_the_board(monkeypatch):
    _, late, _ = _dropped_setup(monkeypatch)
    lookups = []
    monkeypatch.setattr(realtime, "train_schedule_live", lambda t: lookups.append(t) or [])
    board, _ = server._dropped_trains([{"train": late["train"], "depart": late["depart"], "final_stop": "X"}],
                                      server.feeds.get().resolve_station("Jefferson"), {late["train"]}, None)
    assert board == [] and lookups == []


def test_bucket_and_clock():
    assert server._bucket("3562") == "northbound" and server._bucket("5357") == "southbound"
    ref = datetime(2026, 10, 31, 23, 50, tzinfo=server.TZ)
    assert server._clock_near("12:05 am", ref) == datetime(2026, 11, 1, 0, 5, tzinfo=server.TZ)
    assert server._clock_near("8:30PM", ref).hour == 20
    assert server._clock_near("na", ref) is None


# -- Metro ---------------------------------------------------------------------


def metro_feed():
    return server.feeds.get(next_weekday(2), "metro")


def test_resolve_lines():
    assert metro.resolve_lines("MFL") == ["L1"]
    assert metro.resolve_lines("the El") == ["L1"]
    assert metro.resolve_lines("Broad Street Line") == ["B1", "B2", "B3"]
    assert metro.resolve_lines("route 10") == ["T1"]
    assert metro.resolve_lines("Route 101") == ["D1"]
    assert metro.resolve_lines("t3 trolley") == ["T3"]
    with pytest.raises(ValueError, match="L1 \\(Market-Frankford Line\\)"):
        metro.resolve_lines("Purple Line")


def test_metro_platforms_merge_into_stations():
    feed = metro_feed()
    city_hall = feed.resolve_station("City Hall")
    assert city_hall.name == "15th St/City Hall"
    assert {"L1", "B1", "B2", "T1", "T5"} <= city_hall.routes
    assert len(feed.platforms[city_hall.stop_id]) > 1
    for platform in feed.platforms[city_hall.stop_id]:
        assert feed.resolve_station(platform) is city_hall
    assert feed.resolve_station("69th St").routes >= {"L1", "M1", "D1", "D2"}
    # Platform suffixes don't leak into names, and no-stop rows aren't findable.
    assert not [s.name for s in feed.stops.values() if s.name.endswith(" - B1")]
    with pytest.raises(gtfs.StationNotFound, match="No Metro station or stop"):
        feed.resolve_station("Not a stop")


def test_metro_schedule_direct():
    r = call("metro_schedule", {
        "from_stop": "15th St", "to_stop": "Frankford Transit Center",
        "date": next_weekday(2).isoformat(), "depart_after": "08:00", "depart_before": "09:00",
    })
    assert len(r["trips"]) >= 6  # every few minutes at rush hour
    t = r["trips"][0]
    assert (t["line"], t["toward"], t["board_at"]) == ("L1", "Frankford Transit Center", "15th St/City Hall")
    assert t["summary"].startswith("L1 (Market-Frankford Line) toward Frankford Transit Center leaves 15th St/City Hall")


def test_metro_schedule_line_filter():
    args = {"from_stop": "15th St", "to_stop": "30th St", "date": next_weekday(2).isoformat(),
            "depart_after": "08:00", "depart_before": "09:00"}
    both = {t["line"] for t in call("metro_schedule", args)["trips"]}
    assert "L1" in both and both & {"T1", "T2", "T3", "T4", "T5"}
    assert {t["line"] for t in call("metro_schedule", {**args, "line": "subway-surface trolleys"})["trips"]} <= {
        "T1", "T2", "T3", "T4", "T5"}
    assert call("metro_schedule", {**args, "line": "Purple"})["error"].startswith("No Metro line matches")


def test_metro_schedule_transfer():
    r = call("metro_schedule", {
        "from_stop": "Erie", "to_stop": "2nd St", "date": next_weekday(2).isoformat(),
        "depart_after": "08:00", "depart_before": "09:00",
    })
    assert "trips" not in r and r["itineraries"]
    it = r["itineraries"][0]
    assert it["transfer_at"] in ("15th St/City Hall", "8th-Market")
    assert [leg["line"] for leg in it["legs"]][1] == "L1"
    assert "walk_to" not in it


def test_metro_schedule_walking_transfer():
    # The G1 stops on Girard Av, a block's walk from the L1's Front-Girard station.
    r = call("metro_schedule", {
        "from_stop": "Girard Av & Broad St", "to_stop": "Spring Garden", "date": next_weekday(2).isoformat(),
        "depart_after": "10:00", "depart_before": "11:00",
    })
    walks = [it for it in r["itineraries"] if "walk_to" in it]
    assert walks, r
    assert walks[0]["walk_to"] == "Front-Girard" and walks[0]["walk_min"] >= 2
    assert ", walk to Front-Girard (about" in walks[0]["summary"]


def test_metro_departures_with_live_delays(monkeypatch):
    day = next_weekday(2)
    monkeypatch.setattr(server, "now", lambda: datetime.combine(day, dtime(8, 0), server.TZ))
    feed = server.feeds.get(day, "metro")
    late_trips = {t.trip_id for t in feed.trips.values() if t.route_id == "T3"}

    def transit_view(route, now=None):
        return [{"vehicle": "9050", "trip": tid, "minutes_late": 3, "next_stop_sequence": None}
                for tid in late_trips] if route == "T3" else []

    monkeypatch.setattr(realtime, "transit_view", transit_view)
    r = call("metro_departures", {"stop": "30th St", "count": 40})
    deps = r["departures"]
    t3 = [d for d in deps if d["line"] == "T3"]
    assert t3 and all(d["status"] == "3 min late" and d["expected"] for d in t3)
    assert any(d["line"] == "L1" and d["status"] == "approximate (no live subway data)" for d in deps)
    assert all(d["status"] == "scheduled" for d in deps if d["line"] in ("T1", "T2"))
    assert "warning" not in r


def test_metro_departures_skip_trips_already_past(monkeypatch):
    day = next_weekday(2)
    monkeypatch.setattr(server, "now", lambda: datetime.combine(day, dtime(8, 0), server.TZ))
    monkeypatch.setattr(realtime, "transit_view", lambda route, now=None: [
        {"vehicle": "1", "trip": t.trip_id, "minutes_late": 30, "next_stop_sequence": 10_000}
        for t in server.feeds.get(day, "metro").trips.values() if t.route_id == route
    ])
    r = call("metro_departures", {"stop": "30th St", "line": "T3"})
    assert r["departures"] == []  # every T3 is "30 min late" but past this stop already


def test_metro_vehicles():
    r = call("metro_vehicles", {"line": "Route 10"})
    (t1,) = r["lines"]
    assert t1["line"] == "T1" and len(t1["vehicles"]) == 2  # the stale one is dropped
    v, no_estimate = t1["vehicles"]
    assert (v["status"], v["toward"], v["seats"]) == ("3 min late", "13th St", "MANY_SEATS_AVAILABLE")
    assert v["next_stop"] == "63rd St & Lebanon Av"  # stop_id looked up in the schedule
    assert no_estimate["status"] is None and no_estimate["next_stop"] == "Lancaster Av & 40th St"
    assert "seats" not in no_estimate

    r = call("metro_vehicles", {"line": "BSL"})
    assert [line["line"] for line in r["lines"]] == ["B1", "B2", "B3"]
    assert all("no live positions" in line["note"] for line in r["lines"])
    assert ("/api/TransitView/index.php", {"route": ["B1"]}) not in mock_septa_api.REQUESTS


def test_find_metro_stop():
    r = call("find_metro_stop", {"query": "40th", "line": "T3"})
    assert r["stops"] and all("T3 trolley" in s["lines"] for s in r["stops"])
    r = call("find_metro_stop", {"query": "City Hall"})
    assert r["stops"][0]["name"] == "15th St/City Hall"
    assert r["stops"][0]["lines"][:2] == ["L1 (Market-Frankford Line)", "B1 (Broad Street Line local)"]


def test_metro_tools_without_metro_feed(monkeypatch):
    rail_only = server.feeds._path("", "rail")
    if server.feeds.local_zip:
        pytest.skip("rail zip not cached separately")
    monkeypatch.setattr(server, "feeds", gtfs.FeedManager(local_zip=str(rail_only)))
    r = call("metro_schedule", {"from_stop": "15th St", "to_stop": "2nd St"})
    assert "no Metro (subway and trolley) schedule" in r["error"]
    assert call("train_schedule", {"from_station": "Jefferson", "to_station": "Swarthmore",
                                   "date": next_weekday(5).isoformat()})["trains"]


def test_gtfs_subset_keeps_only_metro_routes():
    def table(*rows):
        return "\n".join(",".join(r) for r in rows) + "\n"

    src = io.BytesIO()
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("routes.txt", table(("route_id", "route_type"), ("T1", "0"), ("42", "3")))
        z.writestr("trips.txt", table(("route_id", "service_id", "trip_id"), ("T1", "s", "t1"), ("42", "s", "b1")))
        z.writestr("stop_times.txt", table(
            ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"),
            ("t1", "08:00:00", "08:00:00", "p1", "1"), ("b1", "08:00:00", "08:00:00", "bus", "1"),
        ))
        z.writestr("stops.txt", table(
            ("stop_id", "stop_name", "parent_station"), ("p1", "A - T1", "st"), ("st", "A", ""), ("bus", "B", ""),
        ))
        z.writestr("calendar.txt", "service_id\n")
    with zipfile.ZipFile(io.BytesIO(gtfs.gtfs_subset(src.getvalue(), gtfs.METRO_ROUTE_TYPES))) as out:
        def ids(name, col):
            return [line.split(",")[col] for line in out.read(name).decode().splitlines()[1:]]
        assert ids("routes.txt", 0) == ["T1"]
        assert ids("trips.txt", 2) == ["t1"]
        assert ids("stop_times.txt", 0) == ["t1"]
        assert ids("stops.txt", 0) == ["p1", "st"]  # the platform's parent station too
        assert "calendar.txt" in out.namelist()


def test_subway_times_come_with_how_often_trains_run():
    # A five-minute window still gets a few L1 trains, each with the gap before it.
    r = call("metro_schedule", {
        "from_stop": "15th St", "to_stop": "Frankford Transit Center", "date": next_weekday(2).isoformat(),
        "depart_after": "08:00", "depart_before": "08:05",
    })
    assert len(r["trips"]) >= metro.SUBWAY_MIN_TIMES
    for t in r["trips"]:
        assert 1 <= t["minutes_after_previous"] <= 15  # including the first, from the train before 8:00
        assert t["summary"].endswith(f"(approximate; {t['minutes_after_previous']} min after the previous train).")
    (freq,) = r["subway_frequency"]
    assert freq["line"] == "L1" and 3 <= freq["every_min"] <= 12
    assert freq["summary"].startswith(f"L1 (Market-Frankford Line) toward Frankford Transit Center runs about every {freq['every_min']} min")
    assert "approximate" in r["subway_note"]


def test_trolley_times_stay_exact():
    r = call("metro_schedule", {
        "from_stop": "15th St", "to_stop": "30th St", "date": next_weekday(2).isoformat(),
        "depart_after": "08:00", "depart_before": "08:10", "line": "T",
    })
    assert r["trips"] and not any("minutes_after_previous" in t or "approximate" in t["summary"] for t in r["trips"])
    assert "subway_frequency" not in r and "subway_note" not in r


def test_subway_transfer_legs_say_how_often_trains_run():
    r = call("metro_schedule", {
        "from_stop": "Erie", "to_stop": "2nd St", "date": next_weekday(2).isoformat(),
        "depart_after": "08:00", "depart_before": "08:30",
    })
    it = r["itineraries"][0]
    assert all(leg["runs_every_min"] > 0 for leg in it["legs"])
    assert f"The L1 (Market-Frankford Line) runs about every {it['legs'][1]['runs_every_min']} min then." in it["summary"]
    assert "subway_note" in r


def test_subway_departures_show_a_few_per_direction(monkeypatch):
    day = next_weekday(2)
    monkeypatch.setattr(server, "now", lambda: datetime.combine(day, dtime(8, 0), server.TZ))
    monkeypatch.setattr(realtime, "transit_view", lambda route, now=None: [])
    r = call("metro_departures", {"stop": "Frankford Transit Center", "count": 2})
    assert "subway_trimmed" not in r
    l1 = [d for d in r["departures"] if d["line"] == "L1"]
    assert len(r["departures"]) >= metro.SUBWAY_MIN_TIMES > 2  # more than the 2 asked for
    assert all(d["toward"] == "69th St Transit Center" for d in l1) and len(l1) >= metro.SUBWAY_MIN_TIMES
    assert all(d["minutes_after_previous"] > 0 for d in l1)
    assert {f["line"] for f in r["subway_frequency"]} == {"L1"}


def test_busy_departure_board_trims_subway_times(monkeypatch):
    day = next_weekday(2)
    monkeypatch.setattr(server, "now", lambda: datetime.combine(day, dtime(8, 0), server.TZ))
    monkeypatch.setattr(realtime, "transit_view", lambda route, now=None: [])
    # Six subway directions (L1, B1, B2, each way) at 15th St/City Hall, plus the trolleys.
    r = call("metro_departures", {"stop": "15th St", "count": 10})
    assert len(r["departures"]) <= server.BOARD_LIMIT
    subway = [d for d in r["departures"] if d["line"] in ("L1", "B1", "B2")]
    directions = {(d["line"], d["toward"]) for d in subway}
    assert {("L1", "69th St Transit Center"), ("L1", "Frankford Transit Center")} <= directions
    assert len(subway) == len(directions)  # cut to one time each...
    assert all(d["minutes_after_previous"] > 0 for d in subway)  # ...with its gap to the one before
    assert "only the next 1 subway train per line" in r["subway_trimmed"]
    assert len(r["subway_frequency"]) == len(directions)

    # Asking for one line shows a few of its times again.
    r = call("metro_departures", {"stop": "15th St", "line": "L1", "count": 10})
    assert "subway_trimmed" not in r and len(r["departures"]) == 10


def test_departure_board_trims_to_two_before_one():
    feed = metro_feed()
    t0 = datetime(2026, 11, 4, 8, 0, tzinfo=server.TZ)
    l1 = next(t for t in feed.trips.values() if t.route_id == "L1")
    t1 = next(t for t in feed.trips.values() if t.route_id == "T1")
    out = [(t0 + timedelta(minutes=m), {}, l1, ("L1", str(d))) for d in range(5) for m in range(0, 30, 6)]
    out += [(t0 + timedelta(minutes=m, seconds=1), {}, t1, ("T1", "0")) for m in range(5)]
    out.sort(key=lambda x: x[0])
    # The first 4 are subway; topping each of 5 directions up to 3 makes 15 > BOARD_LIMIT,
    # and 2 each makes 10.
    shown, per_direction = server._departure_board(feed, out, 4)
    assert per_direction == 2 and len(shown) == 10
    assert all(sum(x[3] == ("L1", str(d)) for x in shown) == 2 for d in range(5))
    # Asked for more than the limit: nothing is cut.
    assert server._departure_board(feed, out, 20)[1] is None


def test_frequency_summary():
    t0 = datetime(2026, 11, 4, 8, 0, tzinfo=server.TZ)
    times = [t0 + timedelta(minutes=m) for m in (0, 5, 12, 18, 24)]
    f = metro.frequency(metro.LINES["B1"], "NRG", times, t0)
    assert (f["every_min"], f["gaps_min"]) == (6, "5-7")
    assert f["summary"] == "B1 (Broad Street Line local) toward NRG runs about every 6 min around 8:00 AM (gaps of 5-7 min)."
    even = metro.frequency(metro.LINES["L1"], "Frankford", [t0, t0 + timedelta(minutes=6)], t0)
    assert even["summary"].endswith("runs about every 6 min around 8:00 AM.")
    assert metro.frequency(metro.LINES["L1"], "Frankford", [t0], t0) is None


# -- Buses ---------------------------------------------------------------------


def bus_feed():
    return server.feeds.get(next_weekday(2), "bus")


def _gtfs_zip(**tables) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, rows in tables.items():
            z.writestr(f"{name}.txt", "\n".join(",".join(r) for r in rows) + "\n")
    return out.getvalue()


def _tiny_bus_gtfs(stop_times=None) -> bytes:
    """Route 1 runs along Broad St, past Walnut (both sides) to Spruce; route T1 is a trolley."""
    return _gtfs_zip(
        routes=[("route_id", "route_short_name", "route_long_name", "route_type"),
                ("1", "1", "Broad", "3"), ("T1", "T1", "Trolley", "0")],
        trips=[("route_id", "service_id", "trip_id", "trip_headsign", "direction_id"),
               ("1", "wk", "a", "Spruce", "0"), ("T1", "wk", "t", "X", "0"), ("1", "wk", "b", "Walnut", "1")],
        stop_times=stop_times or [
            ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type", "drop_off_type"),
            ("a", "08:00:00", "08:00:00", "1", "1", "0", "0"),
            ("a", "08:05:00", "08:05:00", "2", "2", "0", "0"),
            ("a", "08:09:00", "08:09:00", "4", "3", "0", "1"),
            ("t", "08:00:00", "08:00:00", "9", "1", "0", "0"),
            ("b", "09:00:00", "09:00:00", "4", "1", "0", "0"),
            ("b", "09:04:00", "09:04:00", "3", "2", "0", "0"),
        ],
        stops=[("stop_id", "stop_name", "stop_lat", "stop_lon"),
               ("1", "Broad St & Arch St", "39.9550", "-75.1630"),
               ("2", "Broad St & Walnut St", "39.9490", "-75.1640"),
               ("3", "Walnut St & Broad St - FS", "39.9492", "-75.1642"),
               ("4", "Broad St & Spruce St", "39.9470", "-75.1650"),
               ("9", "Trolley Stop", "39.9", "-75.2")],
        calendar=[("service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
                   "start_date", "end_date"), ("wk", "1", "1", "1", "1", "1", "0", "0", "20261101", "20261130")],
    )


def test_bus_build_and_corners():
    feed = bus.BusFeed(bus.build(_tiny_bus_gtfs()))
    assert set(feed.routes) == {"1"} and [t.trip_id for t in feed.trips] == ["a", "b"]  # no trolley
    # Both stops at Broad & Walnut, named either way round, one with a side suffix: one corner.
    corner = feed.resolve_stop("walnut and broad")
    assert corner.name == "Broad St & Walnut St" and len(corner.stops) == 2
    assert feed.resolve_stop("stop 3") is corner and feed.resolve_stop("#2") is corner
    day = date(2026, 11, 4)
    start, end = datetime.combine(day, dtime(0, 0), server.TZ), datetime.combine(day, dtime(23, 0), server.TZ)
    (ride,) = feed.rides(feed.resolve_stop("Broad & Arch"), corner, start, end)
    d = bus.ride_to_dict(feed, ride, day)
    assert (d["depart"], d["arrive"], d["board_stop_id"], d["toward"], d["stops"]) == ("8:00 AM", "8:05 AM", "1", "Spruce", 0)
    assert d["board_stop_where"].startswith("northwest corner (west side of Broad St, just north of Arch St")
    # No getting off where drop-off isn't allowed, and no departures from a trip's last stop.
    assert feed.rides(feed.resolve_stop("Broad & Arch"), feed.resolve_stop("Spruce"), start, end) == []
    assert [feed.trips[ti].trip_id for _, ti, _ in feed.departures(feed.resolve_stop("Spruce"), start, end)] == ["b"]
    assert [feed.trips[ti].trip_id for _, ti, _ in feed.departures(corner, start, end)] == ["a"]  # b ends there


def _grid_bus_gtfs() -> bytes:
    """Route 9 runs west along Pine St, stopping at 13th (near side, no mark), Broad (far
    side, marked) and 15th (midblock); route 8 runs north on Broad past Pine."""
    lon = {"13th": -75.1620, "Broad": -75.1640, "15th": -75.1660, "16th": -75.1680}
    lat = {"Spruce": 39.9475, "Pine": 39.9455, "Lombard": 39.9445}
    st = [("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence")]
    for k, sid in enumerate(["p12", "p13", "pbroad", "p15", "p16"]):
        st.append(("w", f"08:0{k}:00", f"08:0{k}:00", sid, str(k + 1)))
    for k, sid in enumerate(["blombard", "bpine", "bspruce"]):
        st.append(("n", f"09:0{k}:00", f"09:0{k}:00", sid, str(k + 1)))
    north = lat["Pine"] + 0.0001  # buses going west board on the north side
    return _gtfs_zip(
        routes=[("route_id", "route_short_name", "route_long_name", "route_type"), ("9", "9", "Pine", "3"),
                ("8", "8", "Broad", "3")],
        trips=[("route_id", "service_id", "trip_id", "trip_headsign", "direction_id"), ("9", "wk", "w", "West", "0"),
               ("8", "wk", "n", "North", "0")],
        stop_times=st,
        stops=[("stop_id", "stop_name", "stop_lat", "stop_lon"),
               ("p12", "Pine St & 12th St", str(north), "-75.1600"),
               ("p13", "Pine St & 13th St", str(north), str(lon["13th"] + 0.0002)),  # east of 13th
               ("pbroad", "Pine St & Broad St - FS", str(north), str(lon["Broad"] - 0.0002)),  # west of Broad
               ("p15", "Pine St & 15th St - MB", str(north), str(lon["15th"] + 0.0010)),
               ("p16", "Pine St & 16th St", str(north), str(lon["16th"] + 0.0002)),
               ("blombard", "Broad St & Lombard St", str(lat["Lombard"] - 0.0002), str(lon["Broad"] + 0.0001)),
               ("bpine", "Broad St & Pine St", str(lat["Pine"] - 0.0002), str(lon["Broad"] + 0.0001)),
               ("bspruce", "Broad St & Spruce St", str(lat["Spruce"] - 0.0002), str(lon["Broad"] + 0.0001))],
        calendar=[("service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
                   "start_date", "end_date"), ("wk", "1", "1", "1", "1", "1", "0", "0", "20261101", "20261130")],
    )


def test_bus_stop_corners_from_geometry():
    feed = bus.BusFeed(bus.build(_grid_bus_gtfs()))
    where = {feed.stop_rows[i]["stop_id"]: feed.where(i) for i in range(len(feed.stop_rows))}
    # Westbound on Pine: north side; an unmarked stop is before the cross street (east of it).
    assert where["p13"] == ("northeast corner (north side of Pine St, just east of 13th St; near side), "
                            "for westbound buses")
    assert where["pbroad"].startswith("northwest corner (north side of Pine St, just west of Broad St; far side)")
    assert where["p15"] == "north side of Pine St, midblock near 15th St, for westbound buses"
    # Northbound on Broad: east side, south of Pine.
    assert where["bpine"].startswith("southeast corner (east side of Broad St, just south of Pine St")
    assert feed.locate(feed.stop_index["bpine"])["heading"] == "north"
    # Shown wherever a stop is.
    corner = feed.resolve_stop("Broad and Pine")
    assert {s["stop_id"]: s.get("where") for s in server._corner_dict(feed, corner)["stops_here"]} == {
        "pbroad": where["pbroad"], "bpine": where["bpine"]}


def test_bus_build_needs_stop_times_grouped_by_trip():
    header = ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence")
    rows = [header, ("a", "08:00:00", "08:00:00", "1", "1"), ("b", "09:00:00", "09:00:00", "4", "1"),
            ("a", "08:05:00", "08:05:00", "2", "2")]
    with pytest.raises(ValueError, match="together"):
        bus.build(_tiny_bus_gtfs(rows))


def test_bus_stops_by_corner_and_number():
    feed = bus_feed()
    corner = feed.resolve_stop("Broad and Walnut")
    assert feed.resolve_stop("Walnut St & Broad St") is corner
    assert corner.name == "Broad St & Walnut St" and "42" in corner.routes
    market = feed.resolve_stop("stop 10266")
    assert market.name == "15th St & Market St" and {"17", "33"} <= market.routes
    with pytest.raises(gtfs.AmbiguousStation) as e:
        feed.resolve_stop("Main St & 3rd Av")  # in more than one town
    assert len(set(e.value.candidates)) == len(e.value.candidates) > 1
    with pytest.raises(gtfs.StationNotFound, match="No bus stop matches"):
        feed.resolve_stop("Nowhere Blvd & Imaginary Ln")


def test_bus_stop_corner_in_the_real_feed():
    # Route 40 runs west on Lombard and stops before Broad, on the northeast corner.
    feed = bus_feed()
    where = feed.where(feed.stop_index["663"])
    assert where and where.startswith("northeast corner (north side of Lombard St, just east of Broad St")


def test_bus_routes():
    feed = bus_feed()
    assert feed.resolve_routes("42") == ["42"]
    assert feed.resolve_routes("route 42") == ["42"] == feed.resolve_routes("the 42 bus")
    assert feed.resolve_routes("K") == ["K"]
    assert feed.route_label("59") == "Route 59 (trackless trolley)"
    with pytest.raises(ValueError, match="No bus route matches"):
        feed.resolve_routes("999")


def _route_42_stops(feed, day):
    """Two stops a weekday route 42 trip serves in order, by stop number."""
    active = feed.services_on(day)
    ti = next(i for i, t in enumerate(feed.trips) if t.route_id == "42" and t.service_id in active)
    first = feed.trip_first[ti]
    return [feed.stop_rows[feed.st_stop[first + k]]["stop_id"] for k in (3, 15)]


def test_bus_schedule_direct():
    day = next_weekday(2)
    a, b = _route_42_stops(bus_feed(), day)
    r = call("bus_schedule", {"from_stop": f"stop {a}", "to_stop": f"stop {b}", "date": day.isoformat(),
                              "route": "42", "max_results": 50})
    assert r["trips"] and all(t["route"] == "42" for t in r["trips"])
    assert any(t["board_stop_id"] == a for t in r["trips"])
    t = r["trips"][0]
    assert t["summary"].startswith(f"Route 42 toward {t['toward']} leaves {t['board_at']} at {t['depart']}")
    assert t["duration_min"] > 0 and t["stops"] >= 1


def test_bus_schedule_says_whether_other_destinations_have_more():
    day = next_weekday(2)
    a, b = _route_42_stops(bus_feed(), day)
    args = {"from_stop": f"stop {a}", "date": day.isoformat(), "depart_after": "07:00", "depart_before": "09:00"}
    every = call("bus_schedule", {**args, "max_results": 500})
    r = call("bus_schedule", {**args, "to_stop": f"stop {b}", "max_results": 500})
    other = r["other_buses_from_origin"]
    assert len(r["trips"]) + other["count"] == len(every["departures"])
    if other["count"]:
        assert sum(x["buses"] for x in other["by_route"]) == other["count"] and "Leave out to_stop" in other["summary"]
    # At night nothing leaves, so no other destination would find a bus either.
    night = call("bus_schedule", {**args, "to_stop": f"stop {b}", "route": "42",
                                  "depart_after": "02:00", "depart_before": "02:30"})
    if not night["trips"]:
        assert night["other_buses_from_origin"]["count"] == 0
        assert "would show no more times" in night["other_buses_from_origin"]["summary"]


def test_bus_schedule_without_a_direct_bus():
    r = call("bus_schedule", {"from_stop": "Germantown and Chelten", "to_stop": "Broad and Erie",
                              "date": next_weekday(2).isoformat(), "depart_after": "08:00", "depart_before": "09:00"})
    assert r["trips"] == [] and "needs a change" in r["note"]
    assert "K" in r["routes_at_origin"].split(", ") and r["routes_at_destination"]


def test_bus_schedule_without_destination_lists_every_bus():
    r = call("bus_schedule", {"from_stop": "15th and Market", "date": next_weekday(2).isoformat(),
                              "depart_after": "17:00", "depart_before": "18:00", "max_results": 5})
    assert r["from"] == "15th St & Market St" and len(r["departures"]) == 5
    assert all(d["route"] and d["toward"] and d["board_stop_id"] for d in r["departures"])
    assert sum(b["buses"] for b in r["by_route"]) == 5 + r["more_available"]
    # Only the overnight (Owl) routes have no bus at rush hour, and get their next one.
    assert {s["route_label"] for s in r["later_service"]} == {b["route_label"] for b in r["by_route"] if not b["buses"]}
    assert all("OWL" in s["route_label"] for s in r["later_service"])


def _weekday_only_corner(feed, sunday: date, wednesday: date):
    """A corner whose buses all run on weekdays but none on Sundays, and its route."""
    sun, wed = feed.services_on(sunday), feed.services_on(wednesday)
    sunday_stops, weekday_route = set(), {}
    for p, ti in enumerate(feed.st_trip):
        sid = feed.trips[ti].service_id
        if sid in sun:
            sunday_stops.add(feed.st_stop[p])
        elif sid in wed:
            weekday_route.setdefault(feed.st_stop[p], feed.trips[ti].route_id)
    for c in feed.corners:
        if len(c.routes) == 1 and all(s in weekday_route and s not in sunday_stops for s in c.stops):
            return c, weekday_route[c.stops[0]]
    pytest.skip("every bus stop has Sunday service")


def test_route_without_service_today_says_when_it_next_runs(monkeypatch):
    sunday = next_weekday(6)
    corner, route = _weekday_only_corner(server.feeds.get(sunday, "bus"), sunday, sunday + timedelta(days=3))
    monday = (sunday + timedelta(days=1)).isoformat()
    r = call("bus_schedule", {"from_stop": f"stop {corner.stop_id}", "date": sunday.isoformat()})
    feed = server.feeds.get(sunday, "bus")
    assert r["departures"] == [] and r["by_route"] == [{"route_label": feed.route_label(route), "buses": 0}]
    assert "in any direction" in r["note"]
    assert r["later_service"] and all(s["next_bus_date"] == monday for s in r["later_service"])
    assert all("Sun" not in s["runs_here"] and "every day" not in s["runs_here"] for s in r["later_service"])

    monkeypatch.setattr(server, "now", lambda: datetime.combine(sunday, dtime(12, 0), server.TZ))
    r = call("bus_departures", {"stop": f"stop {corner.stop_id}"})
    assert r["departures"] == [] and r["later_service"][0]["next_bus_date"] == monday


def test_bus_departures_with_live_delays(monkeypatch):
    day = next_weekday(2)
    monkeypatch.setattr(server, "now", lambda: datetime.combine(day, dtime(8, 0), server.TZ))
    feed = bus_feed()
    corner = feed.resolve_stop("stop 10266")
    soon = feed.departures(corner, server.now(), server.now() + timedelta(minutes=30))
    late_trip = feed.trips[soon[0][1]]
    monkeypatch.setattr(realtime, "transit_view_all", lambda now=None: {late_trip.route_id: [
        {"vehicle": "3001", "trip": late_trip.trip_id, "minutes_late": 4, "next_stop_sequence": None}]})
    r = call("bus_departures", {"stop": "15th and Market", "count": 8})
    assert r["stop"] == "15th St & Market St"
    live = [d for d in r["departures"] if d.get("vehicle") == "3001"]
    assert live and live[0]["status"] == "4 min late" and live[0]["expected"]
    assert all(d["status"] == "scheduled" for d in r["departures"] if d.get("vehicle") != "3001")
    assert all(d["board_stop_id"] and d["toward"] for d in r["departures"])
    r = call("bus_departures", {"stop": "15th and Market", "route": "17", "count": 3})
    assert [d["route"] for d in r["departures"]] == ["17", "17", "17"]


def test_bus_vehicles():
    r = call("bus_vehicles", {"route": "route 42"})
    (v,) = r["vehicles"]
    assert r["route"] == "Route 42"
    assert (v["status"], v["toward"], v["next_stop"]) == ("6 min late", "Wycombe", "Market St & 15th St")
    assert call("bus_vehicles", {"route": "999"})["error"].startswith("No bus route matches")


def test_transit_view_all():
    by_route = realtime.transit_view_all()
    assert set(by_route) == {"42", "T1"}
    assert len(by_route["T1"]) == 2  # the stale one is dropped here too



def test_stale_vehicle_reports_across_the_fall_back_hour():
    """1:10 AM EST is 20 minutes after 1:50 AM EDT, though the clock reads 40 minutes earlier."""
    now = datetime(2026, 11, 1, 1, 10, fold=1, tzinfo=server.TZ)
    at = lambda h, m, fold: int(datetime(2026, 11, 1, h, m, fold=fold, tzinfo=server.TZ).timestamp())
    vehicles = [{"label": "old", "timestamp": at(1, 50, 0)}, {"label": "new", "timestamp": at(1, 8, 1)}]
    assert [v["vehicle"] for v in realtime._vehicles(vehicles, now)] == ["new"]


# -- A new timetable's first night -------------------------------------------------


def _departures(feed, kind, ws, we) -> set:
    if kind == "bus":
        return {(dt, feed.trips[ti].route_id, feed.stop_rows[feed.st_stop[p]]["stop_id"])
                for c in feed.corners for dt, ti, p in feed.departures(c, ws, we)}
    if kind == "metro":
        return {(dt, t.route_id, s.stop_id) for s in feed.stops.values() for dt, t, _ in feed.departures(s, ws, we)}
    return {(d["depart"], d["train"], s.stop_id) for s in feed.stops.values() for d in feed.departures(s, ws, we)}


@pytest.mark.parametrize("kind", ["rail", "metro", "bus"])
def test_new_feed_keeps_the_late_trips_of_the_night_before(kind):
    """A feed starting Sunday lacks Saturday's trips that run after midnight; add_overnight
    copies them in from the feed before."""
    if server.feeds.local_zip:
        pytest.skip("needs the downloaded feeds")
    blob = server.feeds._path("", kind).read_bytes()
    prev, new = gtfs._parse(kind, blob, "", 0), gtfs._parse(kind, blob, "", 0)
    for table in (new.calendar, new.cal_add, new.cal_remove):
        table.clear()  # a feed that hasn't started: no Saturday, no Sunday
    if kind == "bus":
        new._services.clear()
    sat = next_weekday(5)
    ws = datetime.combine(sat + timedelta(days=1), dtime(0, 0), server.TZ)
    we = ws + timedelta(hours=4)
    assert not _departures(new, kind, ws, we)
    n = new.add_overnight(prev, sat)
    after = _departures(new, kind, ws, we)
    if kind == "rail" and not n:
        pytest.skip("no Saturday train runs past 10 PM in this feed")
    assert n and after and after <= _departures(prev, kind, ws, we)


_real_add_overnight = gtfs.FeedManager._add_overnight


def test_first_day_of_a_feed_adds_the_night_befores_trips(fresh_manager, monkeypatch):
    fm, downloads, data = fresh_manager
    today, end = fm.get().feed_range()
    rail = server.feeds._path("", "rail").read_bytes()
    before = gtfs.RailFeed(_feed_starting(rail, today - timedelta(days=21), end))
    added = []
    monkeypatch.setattr(gtfs.FeedManager, "_add_overnight", _real_add_overnight)
    monkeypatch.setattr(gtfs.FeedManager, "_release_feed", lambda self, day, kind: before)
    monkeypatch.setattr(gtfs.RailFeed, "add_overnight", lambda self, prev, day: added.append((prev, day)) or 0)
    fm._feeds.clear()
    feed = fm.get()
    assert added == [(before, today - timedelta(days=1))]
    assert fm.get() is feed and len(added) == 1  # once
    fm.get(today + timedelta(days=1))
    assert len(added) == 1  # not the feed's first day


# -- Timetable refreshes ---------------------------------------------------------


@pytest.fixture
def fresh_manager(tmp_path, monkeypatch):
    """A FeedManager on an empty cache whose downloads (counted) return today's rail feed."""
    if server.feeds.local_zip:
        pytest.skip("needs the downloaded rail feed")
    rail = server.feeds._path("", "rail").read_bytes()
    downloads = []

    def download(self, urls):
        downloads.append(urls)
        return rail, "https://example.test/gtfs_public.zip"

    monkeypatch.setattr(gtfs.FeedManager, "_download", download)
    monkeypatch.delenv("SEPTA_GTFS_MAX_AGE_HOURS", raising=False)
    start, _ = gtfs.RailFeed(rail).feed_range()
    monkeypatch.setattr(gtfs, "_today", lambda: start)  # no "in effect" feed needed
    # Nor the late trips from the night before it (see test_first_day_of_a_feed_adds_...).
    monkeypatch.setattr(gtfs.FeedManager, "_add_overnight", lambda self, *a: None)
    return gtfs.FeedManager(data_dir=tmp_path), downloads, tmp_path


def _age(path, days):
    t = path.stat().st_mtime - days * 86400
    os.utime(path, (t, t))


def test_timetable_refreshes_weekly(fresh_manager):
    fm, downloads, data = fresh_manager
    assert fm.max_age == 7 * 86400
    fm.get()
    assert len(downloads) == 1
    _age(data / "google_rail.zip", 6)
    fm.get()
    assert len(downloads) == 1  # six days old: still good
    _age(data / "google_rail.zip", 2)
    fm._last_attempt.clear()
    fm.get()
    assert len(downloads) == 2  # eight days old: re-downloaded


def test_refresh_feeds_downloads_now(fresh_manager, monkeypatch):
    fm, downloads, data = fresh_manager
    fm.get()
    fm.refresh()  # fresh cache, but the scheduled job always downloads
    assert len(downloads) == 2
    monkeypatch.setattr(gtfs.FeedManager, "_download", lambda self, urls: (_ for _ in ()).throw(OSError("down")))
    with pytest.raises(OSError):
        fm.refresh()  # the job must fail loudly, not keep the old feed quietly


def test_expired_timetable_refreshes_before_a_week(fresh_manager, monkeypatch):
    fm, downloads, data = fresh_manager
    _, end = fm.get().feed_range()
    monkeypatch.setattr(gtfs, "_today", lambda: end + timedelta(days=1))
    fm._last_attempt.clear()  # it's been more than 15 minutes
    fm.get()
    assert len(downloads) == 2  # a day old, but past the timetable's end
    fm.get()
    assert len(downloads) == 2  # still past it (same feed came back): not again right away


def _feed_starting(rail: bytes, start: date, end: date) -> bytes:
    """rail with its feed_info dates changed: a newer release of the same timetable."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(rail)) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name == "feed_info.txt":
                head, row = data.decode("utf-8-sig").strip().splitlines()[:2]
                cols = head.split(",")
                vals = row.split(",")
                vals[cols.index("feed_start_date")] = start.strftime("%Y%m%d")
                vals[cols.index("feed_end_date")] = end.strftime("%Y%m%d")
                data = (head + "\r\n" + ",".join(vals) + "\r\n").encode()
            zout.writestr(name, data)
    return out.getvalue()


@pytest.mark.parametrize("via", ["service", "job"])
def test_feed_published_early_keeps_todays_timetable(fresh_manager, monkeypatch, via):
    fm, downloads, data = fresh_manager
    today, end = fm.get().feed_range()  # the cached feed is the one in effect
    upcoming = _feed_starting(server.feeds._path("", "rail").read_bytes(), today + timedelta(days=1),
                              end + timedelta(days=21))
    monkeypatch.setattr(gtfs.FeedManager, "_download", lambda self, urls: (upcoming, "https://example.test/new.zip"))

    def no_github(self):
        raise OSError("HTTP Error 403: rate limit exceeded")

    monkeypatch.setattr(gtfs.FeedManager, "_release_tags", no_github)
    if via == "job":
        fm.refresh()  # doesn't need GitHub, so doesn't fail
    else:
        _age(data / "google_rail.zip", 8)
        fm._last_attempt.clear()
        assert fm.get().feed_range()[0] == today
    assert gtfs.feed_range_of((data / "google_rail.zip").read_bytes())[0] == today + timedelta(days=1)
    fm._feeds.clear()  # parsed feeds are reloaded by mtime, and this all took under a second
    s, e = fm.get().feed_range()
    assert s <= today <= e  # today still has its timetable
    assert fm.get(today + timedelta(days=1)).feed_range()[0] == today + timedelta(days=1)
    assert json.loads((data / "source_in_effect.json").read_text())["source"] == "https://example.test/gtfs_public.zip"


_real_release_tags = gtfs.FeedManager._release_tags


@pytest.fixture
def releases(fresh_manager, monkeypatch):
    """fresh_manager whose newest feed starts tomorrow, with GitHub releases (one per 3 weeks
    before it) that downloads return. Today's timetable is only in a release."""
    fm, downloads, data = fresh_manager
    rail = server.feeds._path("", "rail").read_bytes()
    today, end = gtfs.RailFeed(rail).feed_range()
    newest = today + timedelta(days=1)
    starts = [newest - timedelta(days=21 * n) for n in range(1, 6)]
    tags = [f"v{newest:%Y%m%d}0"] + [f"v{d:%Y%m%d}0" for d in starts]
    zips = {tags[0]: _feed_starting(rail, newest, end + timedelta(days=21))}
    for tag, start in zip(tags[1:], starts):
        zips[tag] = _feed_starting(rail, start, start + timedelta(days=20))

    def download(self, urls):
        downloads.append(urls)
        tag = next((t for t in zips if t in urls[0]), tags[0])
        return zips[tag], urls[0]

    monkeypatch.setattr(gtfs.FeedManager, "_download", download)
    monkeypatch.setattr(gtfs.FeedManager, "_release_tags", lambda self: tags)
    return fm, downloads, data, today, starts


def test_fresh_cache_downloads_todays_timetable_when_newest_isnt_in_effect(releases):
    # Newest feed published early and no cached feed it replaced: e.g. a new instance.
    fm, downloads, data, today, starts = releases
    s, e = fm.get().feed_range()
    assert (s, e) == (starts[0], starts[0] + timedelta(days=20)) and s <= today <= e
    assert len(downloads) == 2 and gtfs.RELEASE_ZIP.format(tag=f"v{s:%Y%m%d}0") in downloads[1]
    fm.get()
    assert len(downloads) == 2  # cached
    assert fm.get(today + timedelta(days=1)).feed_range()[0] == today + timedelta(days=1)


def test_past_day_uses_the_release_in_effect_then(releases):
    fm, downloads, data, today, starts = releases
    day = starts[2] + timedelta(days=3)
    assert fm.get(day).feed_range()[0] == starts[2]
    assert (data / f"google_rail_v{starts[2]:%Y%m%d}0.zip").exists()


def test_old_releases_are_pruned(releases):
    fm, downloads, data, today, starts = releases
    for start in reversed(starts):
        fm.get(start)
    kept = sorted(p.name for p in data.glob("google_rail_v*.zip"))
    assert len(kept) == gtfs.MAX_RELEASE_SLOTS
    assert f"google_rail_v{starts[-1]:%Y%m%d}0.zip" not in kept  # least recently used
    assert fm.get(starts[0]).feed_range()[0] == starts[0]


def test_no_release_list_falls_back_to_newest_feed_without_retrying(releases, monkeypatch):
    fm, downloads, data, today, starts = releases
    calls = []
    monkeypatch.setattr(gtfs.FeedManager, "_tags_from_git", lambda self: calls.append(1) or 1 / 0)
    monkeypatch.setattr(gtfs.FeedManager, "_tags_from_api", lambda self: calls.append(1) or 1 / 0)
    monkeypatch.setattr(gtfs.FeedManager, "_release_tags", _real_release_tags)  # unlike the fixture
    assert fm.get().feed_range()[0] == today + timedelta(days=1)  # best it has
    fm.get()
    assert len(calls) == 2  # not again for 15 minutes


def test_refresh_feeds_cli(monkeypatch):
    calls = []
    monkeypatch.setattr(server.feeds, "refresh", lambda: calls.append("refresh"))
    monkeypatch.setattr(sys, "argv", ["septa-mcp", "--refresh-feeds"])
    server.main()  # returns instead of serving
    assert calls == ["refresh"]


# -- Finding stops by place --------------------------------------------------------


def test_find_place():
    r = call("find_place", {"query": "Reading Terminal Market"})
    (p,) = r["places"]
    assert (p["name"], p["kind"], p["lat"]) == ("Reading Terminal Market", "amenity", 39.9533)
    assert "OpenStreetMap" in r["attribution"]
    assert call("find_place", {"query": "Fishtown"})["places"][0]["is_area"] is True


def test_find_place_names_stops_too():
    r = call("find_place", {"query": "Temple University"})
    assert r["places"] == []
    assert {"mode": "regional_rail", "name": "Temple University"}.items() <= r["stops_named_like_it"][0].items()
    r = call("find_place", {"query": "Frankford Transit Center"})
    assert "metro" in {s["mode"] for s in r["stops_named_like_it"]}


def test_find_place_without_a_geocoder(monkeypatch):
    monkeypatch.setattr(geocode, "GEOCODER_URL", "http://127.0.0.1:9/search")
    r = call("find_place", {"query": "Temple University"})
    assert r["places_error"].startswith("Couldn't look up places")
    assert r["stops_named_like_it"]  # names still work


def test_stops_near_a_point():
    r = call("stops_near", {"lat": 39.9524, "lon": -75.1652, "radius_m": 250})  # 15th & Market
    by_mode = {}
    for s in r["stops"]:
        by_mode.setdefault(s["mode"], s)
    assert by_mode["metro"]["name"] == "15th St/City Hall" and by_mode["metro"]["walk_min"] <= 2
    assert by_mode["bus"]["name"] == "15th St & Market St"
    assert [s["distance_m"] for s in r["stops"]] == sorted(s["distance_m"] for s in r["stops"])
    assert r["nearest_regional_rail"]["name"] == "Suburban Station"  # just past 250 m
    route17 = next(b for b in r["bus_routes"] if b["route"] == "17")
    assert route17["nearest_stop"] == "15th St & Market St"
    # The stop_id works in the mode's own tools.
    assert call("bus_departures", {"stop": by_mode["bus"]["stop_id"], "count": 1})["stop"] == "15th St & Market St"


def test_stops_near_a_place():
    r = call("stops_near", {"place": "Reading Terminal Market", "radius_m": 300, "modes": ["regional_rail", "metro"]})
    assert r["place"]["name"] == "Reading Terminal Market"
    assert {s["mode"] for s in r["stops"]} <= {"regional_rail", "metro"}
    assert any(s["name"] == "Jefferson Station" for s in r["stops"])
    assert "bus_routes" not in r
    assert "error" in call("stops_near", {"place": "Atlantis"})
    assert "error" in call("stops_near", {})


def test_stops_on_street():
    r = call("stops_on_street", {"street": "Lancaster Avenue", "limit": 100})
    assert len(r["stretches"]) > 1  # the city's and the Main Line's, at least
    city = next(st for st in r["stretches"] if "T1" in st["lines"])
    crosses = [s["cross_street"] for s in city["stops"]]
    assert "40th St" in crosses and crosses.index("40th St") < crosses.index("34th St")  # in order
    assert city["runs"] in ("northwest to southeast", "southeast to northwest")
    # Near a point: only that stretch, nearby.
    r = call("stops_on_street", {"street": "lancaster", "lat": 39.9622, "lon": -75.2030, "radius_m": 400})
    (st,) = r["stretches"]
    assert "40th St" in [s["cross_street"] for s in st["stops"]]
    assert call("stops_on_street", {"street": "Nonesuch Blvd"})["stretches"] == []
    r = call("stops_on_street", {"street": "Lancaster Av", "limit": 5})
    assert all(len(st["stops"]) <= 5 for st in r["stretches"])
    assert r["stretches"][0]["stops_not_listed"] == r["stretches"][0]["stop_count"] - 5


def test_transit_in_a_town_with_an_outline():
    r = call("transit_in_area", {"place": "Media"})
    assert r["boundary"] == "its outline" and r["other_places"] == ["Media Theatre (amenity)"]
    assert [s["name"] for s in r["regional_rail_stations"]] == ["Media"]
    assert {t["line"] for t in r["trolley_lines"]} == {"D1"}
    assert r["metro_stations"] == [] and r["trolley_stops"]  # Media's trolley stops, by name
    assert r["bus_routes"] and all(b["stops_in_area"] > 0 for b in r["bus_routes"])


def test_transit_in_a_neighborhood_without_one():
    r = call("transit_in_area", {"place": "Fishtown", "modes": ["metro"]})
    assert r["boundary"].startswith("700 m around its center")
    assert "Front-Girard" in [s["name"] for s in r["metro_stations"]]
    assert "bus_routes" not in r and "regional_rail_stations" not in r


def test_point_in_outline():
    square = {"type": "Polygon", "coordinates": [
        [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]],
        [[1, 1], [2, 1], [2, 2], [1, 2], [1, 1]],  # a hole
    ]}
    assert geocode.contains(square, 3, 3) and not geocode.contains(square, 1.5, 1.5)
    assert not geocode.contains(square, 5, 1)
    multi = {"type": "MultiPolygon", "coordinates": [square["coordinates"], [[[10, 10], [11, 10], [11, 11], [10, 10]]]]}
    assert geocode.contains(multi, 10.3, 10.6) and geocode.contains(multi, 3, 3)  # (lat, lon)
    assert not geocode.contains(multi, 10.6, 10.3)


ALERTS_PATH = "/api/Alerts/get_alert_data.php"


def _alerts_requests() -> int:
    return sum(1 for p, _ in mock_septa_api.REQUESTS if p == ALERTS_PATH)


def test_alerts_sent_with_server_error_status(monkeypatch):
    """SEPTA's alerts API has been answering 501 with the full, valid list."""
    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH,
                        lambda q: mock_septa_api.ServerError(501, mock_septa_api.ALERTS))
    r = call("service_alerts", {"line": "Media/Wawa Line"})
    assert r["count"] == 1 and "alerts_note" not in r, r


def test_alerts_without_json_api(monkeypatch):
    """When the JSON alerts API is down, the GTFS-realtime feeds' alerts are still given."""
    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, lambda q: mock_septa_api.ServerError(502))
    r = call("service_alerts", {"line": "MFL"})
    assert [a["route_id"] for a in r["alerts"]] == ["L1"]
    assert "HTTP 502" in r["alerts_note"] and "real-time feeds" in r["alerts_note"]
    # Metro answers still carry the feeds' alerts.
    assert realtime.alerts().note


def test_alerts_with_neither_source(monkeypatch):
    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, lambda q: mock_septa_api.ServerError(502))
    monkeypatch.setattr(realtime, "GTFSRT_BASE", realtime.GTFSRT_BASE + "/missing")
    assert "HTTP 502" in call("service_alerts", {})["error"]


def test_alerts_note_when_feeds_missing(monkeypatch):
    monkeypatch.setattr(realtime, "GTFSRT_BASE", realtime.GTFSRT_BASE + "/missing")
    assert "real-time alert feeds couldn't be read" in call("service_alerts", {"line": "MFL"})["alerts_note"]


def test_json_alerts_cached_long_feeds_briefly(monkeypatch):
    monkeypatch.setattr(realtime, "GTFSRT_ALERTS_CACHE_SECONDS", 0)
    mock_septa_api.REQUESTS.clear()
    realtime.alerts()
    realtime.alerts()
    paths = [p for p, _ in mock_septa_api.REQUESTS]
    assert paths.count(ALERTS_PATH) == 1
    assert paths.count("/gtfsrt" + realtime.GTFSRT_ALERT_PATHS[0]) == 2


def _wait_for(cond, seconds: float = 5):
    import time
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def test_stale_alerts_served_while_refreshing(monkeypatch):
    """Past ALERTS_CACHE_SECONDS, the old alerts are answered at once and refreshed behind."""
    import threading

    monkeypatch.setattr(realtime, "ALERTS_CACHE_SECONDS", 0)
    mock_septa_api.REQUESTS.clear()
    assert any(a["route_id"] == "rr_route_med" for a in realtime.alerts())
    assert _alerts_requests() == 1

    release = threading.Event()

    def slow(q):
        release.wait(5)
        return mock_septa_api.ServerError(502)

    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, slow)
    # The API is now slow and then failing, but answers come at once from the old copy.
    for _ in range(3):
        r = realtime.alerts()
        assert any(a["route_id"] == "rr_route_med" for a in r) and r.note is None
    _wait_for(lambda: _alerts_requests() == 2)  # one background refresh, not three
    release.set()
    # The failed refresh leaves the old copy, and the next call tries again.
    _wait_for(lambda: not any(lock.locked() for lock in realtime._url_locks.values()))
    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, lambda q: [])
    assert any(a["route_id"] == "rr_route_med" for a in realtime.alerts())
    _wait_for(lambda: _alerts_requests() == 3)
    _wait_for(lambda: not any(a["route_id"] == "rr_route_med" for a in realtime.alerts()))


def test_alerts_too_stale_are_dropped(monkeypatch):
    monkeypatch.setattr(realtime, "ALERTS_CACHE_SECONDS", 0)
    monkeypatch.setattr(realtime, "ALERTS_MAX_STALE_SECONDS", 0)
    realtime.alerts()
    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, lambda q: mock_septa_api.ServerError(502))
    r = realtime.alerts()
    assert not any(a["route_id"] == "rr_route_med" for a in r) and "HTTP 502" in r.note


def _slow_alerts(monkeypatch, then=None):
    """Makes the JSON alerts API hang until the returned event is set, then answer `then`
    (default: the usual alerts)."""
    import threading

    release = threading.Event()

    def slow(q):
        release.wait(10)
        return mock_septa_api.ALERTS if then is None else then

    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, slow)
    monkeypatch.setattr(realtime, "ALERTS_WAIT_SECONDS", 0.2)
    return release


def _idle():
    _wait_for(lambda: not any(lock.locked() for lock in realtime._url_locks.values()))


def test_cold_alerts_answer_at_once_then_fill_in(monkeypatch):
    """With nothing cached and a slow alerts API, the real-time feeds' alerts come back
    at once with a note to ask again; by then the full list is cached."""
    import time

    release = _slow_alerts(monkeypatch)
    mock_septa_api.REQUESTS.clear()
    t = time.monotonic()
    r = call("service_alerts", {"line": "MFL"})
    assert time.monotonic() - t < 3
    assert [a["route_id"] for a in r["alerts"]] == ["L1"]
    assert "still loading" in r["alerts_note"] and "again in about 20 seconds" in r["alerts_note"]
    release.set()
    _idle()
    r = call("service_alerts", {"line": "MFL"})
    assert [a["route_id"] for a in r["alerts"]] == ["rr_route_mfo", "L1"] and "alerts_note" not in r
    assert _alerts_requests() == 1  # the second call used the first one's fetch


def test_cold_alerts_failure_reported_on_next_call(monkeypatch):
    release = _slow_alerts(monkeypatch, then=mock_septa_api.ServerError(502))
    assert "still loading" in realtime.alerts().note
    release.set()
    _idle()
    monkeypatch.setitem(mock_septa_api.ROUTES, ALERTS_PATH, lambda q: mock_septa_api.ServerError(502))
    assert "HTTP 502" in realtime.alerts().note


def test_cold_alerts_with_no_feeds(monkeypatch):
    release = _slow_alerts(monkeypatch)
    monkeypatch.setattr(realtime, "GTFSRT_BASE", realtime.GTFSRT_BASE + "/missing")
    r = call("service_alerts", {})
    assert "still loading" in r["error"] and "Try again in about 20 seconds" in r["error"]
    release.set()
    _idle()


def test_metro_answers_carry_loading_note(monkeypatch):
    release = _slow_alerts(monkeypatch)
    r = call("metro_schedule", {"from_stop": "13th St", "to_stop": "46th St", "line": "L1",
                                "date": next_weekday(1).isoformat(), "depart_after": "10:00"})
    assert "still loading" in r["alerts_note"]
    release.set()
    _idle()


def test_alerts_warmed_at_startup(monkeypatch):
    realtime.warm_alerts()
    _idle()
    assert _alerts_requests() >= 1
    before = _alerts_requests()
    assert realtime.alerts().note is None
    assert _alerts_requests() == before
