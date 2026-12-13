"""MCP server exposing SEPTA Regional Rail, Metro and bus schedules and real-time status as tools."""

from __future__ import annotations

import argparse
import logging
import os
import re
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from typing import Literal

import anyio
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from . import bus, geocode, metro, places, realtime
from .gtfs import (
    TZ,
    AmbiguousStation,
    FEED_NAMES,
    FeedManager,
    FeedUnavailable,
    StationNotFound,
    fmt_time,
    fmt_time_on,
    normalize,
    ride_to_dict,
    with_summary,
)

log = logging.getLogger("septa_mcp")

INSTRUCTIONS = """\
SEPTA (Philadelphia) schedules and live status for Regional Rail (commuter trains), the
Metro (the subway: L1 Market-Frankford Line, B1/B2 Broad Street Line, B3 Broad-Ridge Spur;
the trolleys T1-T5, G1, D1, D2; and the M1 Norristown High Speed Line) and buses.

- Regional Rail tools: train_schedule, next_trains, station_departures, train_status,
  find_station. Metro tools: metro_schedule, metro_departures, metro_vehicles,
  find_metro_stop. Bus tools: bus_schedule, bus_departures, bus_vehicles, find_bus_stop.
  service_alerts covers every mode.
- To find stops from what a rider says, combine: find_place (landmarks, addresses,
  neighborhoods, towns -> coordinates, plus stops named like it), stops_near (stops of
  every mode around coordinates or a place, with walking minutes), stops_on_street
  (stops along a street by cross street), transit_in_area (what serves a neighborhood or
  town). Their stop_ids work as stops in each mode's tools. Check that a looked-up place
  is the one the rider meant (other_places), and ask when it's unclear.
- Regional Rail trains are identified by number and final_stop (where the train ends),
  which is how station boards list them. A train's final_stop can be past the rider's stop
  or on another line's branch; that's normal, not a sign of the wrong train. depart and
  arrive are the times at board_at and get_off_at, the rider's own stations, not the
  train's ends.
- SEPTA's live boards often drop a late train once its scheduled time passes, though it
  hasn't come yet. next_trains and station_departures check for this and put such trains
  back with on_live_board: false and their expected time. Don't assume a scheduled train
  has left because a board doesn't list it; when unsure, check train_status.
- Station names are matched loosely ("Jefferson", "30th Street", "Temple"). If a name is
  ambiguous the tool returns the candidates; ask the user or pick from context.
- Shuttle buses that replace trains (see service_alerts) are part of the trip. If an alert
  says buses replace trains between two stations, plan the trip as a train to the end of
  rail service plus the shuttle. When no train reaches the destination, results include
  partial_service: the trains to the closest station on the way that trains still reach.
- Stations can close for months (trains bypass them during construction) and the
  schedule tools only know stops that are open, so plan from the stops the tools return
  (stops_near, find_metro_stop), not from memory. Metro results include service_alerts for the lines and
  stations used (closed stations, shuttle buses, platform changes); pass them on, and use
  service_alerts to check a line before recommending it.
- Metro trips are identified by line and toward (the direction's last stop). Riders often
  use older names, which work as line names too: "MFL"/"the El" = L1, "BSL" = B1-B3,
  "Route 10" = T1, "Route 15" = G1, "Route 101" = D1, "NHSL" = M1.
- Subway (L1, B1-B3) times are approximate: there's no live subway data, and what riders
  can count on is how often trains come, not the minute one leaves. Results always include
  a few subway times with minutes_after_previous, plus subway_frequency. When giving subway
  times, say they're approximate and roughly how often trains run then ("L1 trains every
  6-8 minutes; one is scheduled at 8:04").
- No tool plans a trip mixing Regional Rail and Metro. Plan each part and change at a hub:
  Suburban Station <-> 15th St/City Hall, Gray 30th St Station <-> Drexel Station at
  30th St, Jefferson Station <-> 13th St or 8th-Market (short walks), Fern Rock and
  Norristown Transit Centers.
- Bus stops are corners, named by cross streets in either order, or by the stop number
  on the sign. Results name the intersection (board_at) and the stop there the bus leaves
  from: board_stop_id, the number on its sign, and board_stop_where, which corner it's on
  ("northeast corner (north side of Lombard St, just east of Broad St; near side), for
  westbound buses"). Tell riders the corner when they ask where to wait. It's worked out
  from stop coordinates and the way buses run; if it's missing, say you can't tell.
  bus_schedule only finds buses that go directly; for a trip that needs a change, plan
  the legs separately via a corner both routes serve. Without to_stop, bus_schedule lists
  every bus from a stop that day in every direction; use it to check whether a route runs
  at a stop at all (some routes skip stops or branches on weekends), not a guessed
  destination. When a route has no bus, later_service gives its next one and its days.
All times are America/New_York local time. Not covered: NJ Transit, PATCO and Amtrak.
"""

mcp = MCPServer(
    name="septa",
    title="SEPTA Regional Rail, Metro and bus",
    description="SEPTA Regional Rail, Metro (subway, trolley) and bus schedules (GTFS) and real-time status.",
    instructions=INSTRUCTIONS,
    version="0.1.0",
)

feeds = FeedManager()
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True, idempotent_hint=True)

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(TZ)


def parse_date(s: str | None, today: date | None = None) -> date:
    today = today or now().date()
    if not s or not s.strip():
        return today
    t = s.strip().lower().replace(",", " ")
    t = re.sub(r"\s+", " ", t)
    if t in ("today", "tonight", "now"):
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    m = re.fullmatch(r"(this |next |coming )?(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*", t)
    if m:
        wd = next(i for i, w in enumerate(WEEKDAYS) if w.startswith(m.group(2)[:3]))
        delta = (wd - today.weekday()) % 7
        if m.group(1) == "next " and delta == 0:
            delta = 7
        return today + timedelta(days=delta)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    for fmt in ("%m/%d", "%b %d", "%B %d"):
        try:
            d = datetime.strptime(f"{t} {today.year}", f"{fmt} %Y").date()
            return d if d >= today - timedelta(days=1) else d.replace(year=today.year + 1)
        except ValueError:
            pass
    raise ValueError(f"Couldn't understand date '{s}'. Use YYYY-MM-DD, a weekday name, 'today' or 'tomorrow'.")


def parse_clock(s: str | None) -> dtime | None:
    if s is None or not str(s).strip():
        return None
    t = str(s).strip().lower().replace(".", "")
    if t == "noon":
        return dtime(12, 0)
    if t == "midnight":
        return dtime(0, 0)
    m = re.fullmatch(r"(\d{1,2})(?::?(\d{2}))?\s*(am|pm|a|p)?", t)
    if not m:
        raise ValueError(f"Couldn't understand time '{s}'. Use e.g. '07:30', '7:30 AM' or '19:30'.")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        if h == 12:
            h = 0
        if ap.startswith("p"):
            h += 12
    if h == 24 and mi == 0:
        return dtime(23, 59, 59)
    if not (0 <= h < 24 and 0 <= mi < 60):
        raise ValueError(f"Invalid time '{s}'.")
    return dtime(h, mi)


def _fmt_window(start: datetime, end: datetime) -> str:
    """'Sat Oct 31, 5:00 AM – 12:00 PM', or for one running past midnight
    'Sun Oct 25, 12:00 AM – Mon Oct 26, 3:30 AM (next day)'. A bare "12:00 AM – 3:30 AM"
    reads as just the overnight hours when it means the whole day."""
    def day(dt: datetime) -> str:
        return f"{dt:%a %b} {dt.day}"

    if end.date() == start.date():
        return f"{day(start)}, {fmt_time(start)} – {fmt_time(end)}"
    return f"{day(start)}, {fmt_time(start)} – {day(end)}, {fmt_time(end)} (next day)"


def _station_error(e: Exception) -> dict:
    if isinstance(e, AmbiguousStation):
        return {"error": str(e), "candidates": e.candidates}
    if isinstance(e, StationNotFound):
        return {"error": str(e), "suggestions": e.suggestions}
    return {"error": str(e)}


def _line_parts(name: str) -> set[str]:
    """Words of a slashed line name, for matching across feeds: the alerts feed says
    "Media/Elwyn" where GTFS says "Media/Wawa Line", so they have to match on "media"."""
    return {p for p in (re.sub(r"[^a-z]", "", x) for x in name.lower().replace("line", "").split("/")) if p}


def _alerts_for_lines(alerts: list[dict], line_names: list[str]) -> list[dict]:
    """Alerts for any of the given lines, plus system-wide ("generic") ones."""
    want = [_line_parts(n) for n in line_names]
    return [
        a for a in alerts
        if a["route_id"] == "generic" or any(w & _line_parts(str(a.get("route_name", ""))) for w in want)
    ]


def _station_alerts(*stations) -> dict:
    """Current alerts for the lines serving these stations, to explain an empty result.

    Uses the lines the stations have in common (Suburban→Wilmington: just Wilmington/Newark,
    not all 13 lines through Suburban); with none in common, every line serving either.
    """
    feed = feeds.get()
    route_sets = [s.routes for s in stations]
    routes = set.intersection(*route_sets) or set.union(*route_sets)
    try:
        alerts = realtime.rail_alerts()
    except realtime.SeptaAPIError as e:
        return {"alerts_error": str(e)}
    relevant = _alerts_for_lines(alerts, [feed.route_name(r) for r in routes])
    return {"service_alerts": relevant, **_partial(alerts)} if relevant else _partial(alerts)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def find_station(query: str) -> dict:
    """Look up SEPTA Regional Rail stations by (partial) name.

    Returns matching stations with the lines that serve them. Use this when a station
    name is ambiguous or you're unsure what the user means.
    """
    feed = feeds.get()
    matches = feed.search_stations(query)
    return {
        "query": query,
        "stations": [
            {
                "name": s.name,
                "stop_id": s.stop_id,
                "lines": sorted(feed.route_name(r) for r in s.routes),
                "wheelchair_accessible": s.wheelchair,
            }
            for s in matches
        ],
    }


@mcp.tool(annotations=READ_ONLY)
async def train_schedule(
    from_station: str,
    to_station: str,
    date: str = "today",
    depart_after: str | None = None,
    depart_before: str | None = None,
    max_results: int = 25,
) -> dict:
    """Scheduled Regional Rail trains from one station to another on a given day.

    Use for "what times do trains leave X for Y on <day>" questions, or any future date.
    Reads SEPTA's published GTFS timetable, handles weekday/weekend/holiday service, and
    treats through-routed trains (which change line name in Center City) as one train.

    Args:
        from_station: Boarding station, e.g. "Jefferson", "30th Street", "Swarthmore".
        to_station: Destination station.
        date: "today", "tomorrow", a weekday name ("saturday" = the next Saturday, or
            today if it is Saturday), or YYYY-MM-DD.
        depart_after: Earliest departure, e.g. "05:00" or "7:30 AM". Defaults to now when
            the date is today, otherwise start of day. For "morning" use 05:00–12:00,
            "afternoon" 12:00–17:00, "evening" 17:00–23:59.
        depart_before: Latest departure. Defaults to end of service day.
        max_results: Cap on trains returned.

    Returns direct trains (train number, departure, arrival, line). If there are no direct
    trains, returns one-transfer itineraries instead. Times are scheduled, not live; for
    trips in the next hour or so, also call next_trains for delays.
    """
    return await anyio.to_thread.run_sync(
        lambda: _train_schedule(from_station, to_station, date, depart_after, depart_before, max_results)
    )


def _train_schedule(
    from_station: str,
    to_station: str,
    date: str = "today",
    depart_after: str | None = None,
    depart_before: str | None = None,
    max_results: int = 25,
    with_alerts: bool = True,
) -> dict:
    try:
        day = parse_date(date)
        after = parse_clock(depart_after)
        before = parse_clock(depart_before)
    except ValueError as e:
        return {"error": str(e)}

    feed = feeds.get(day)
    try:
        origin = feed.resolve_station(from_station)
        dest = feed.resolve_station(to_station)
    except (StationNotFound, AmbiguousStation) as e:
        return _station_error(e)
    if origin.stop_id == dest.stop_id:
        return {"error": "Origin and destination are the same station."}

    ws, we = _window(day, after, before)
    result = _schedule_header(feed, origin, dest, day, ws, we)

    rides = feed.direct_rides(origin, dest, ws, we)
    if rides:
        result["trains"] = [ride_to_dict(feed, r, day) for r in rides[:max_results]]
        if len(rides) > max_results:
            result["more_available"] = len(rides) - max_results
    else:
        journeys = feed.transfer_journeys(origin, dest, ws, we)
        if journeys:
            result["note"] = "No direct trains; these itineraries need one transfer."
            result["itineraries"] = [
                {
                    "summary": (
                        f"Leave {origin.name} at {fmt_time_on(l1.depart_dt, day)} on train {l1.train}, "
                        f"change at {feed.stops[l1.alight.stop_id].name} to train {l2.train} "
                        f"({int((l2.depart_dt - l1.arrive_dt).total_seconds() // 60)} min wait), "
                        f"arrive at {dest.name} at {fmt_time_on(l2.arrive_dt, day)}."
                    ),
                    "depart": fmt_time_on(l1.depart_dt, day),
                    "arrive": fmt_time_on(l2.arrive_dt, day),
                    "duration_min": int((l2.arrive_dt - l1.depart_dt).total_seconds() // 60),
                    "transfer_at": feed.stops[l1.alight.stop_id].name,
                    "transfer_wait_min": int((l2.depart_dt - l1.arrive_dt).total_seconds() // 60),
                    "legs": [ride_to_dict(feed, l1, day), ride_to_dict(feed, l2, day)],
                }
                for l1, l2 in journeys[:max_results]
            ]
        else:
            result["trains"] = []
            result["note"] = "No scheduled service between these stations in this window."
            if with_alerts:
                result.update(_station_alerts(origin, dest))
            partial = _partial_service(feed, origin, dest, ws, we)
            if partial:
                end, rides = partial
                result["partial_service"] = {
                    "rail_service_ends_at": end.name,
                    "trains": [ride_to_dict(feed, r, day) for r in rides[:max_results]],
                }
                result["note"] = _partial_note(dest, end, "service_alerts" in result)

    result["schedule_source"] = feed.summary()
    return result


def _window(day: date, after: dtime | None, before: dtime | None) -> tuple[datetime, datetime]:
    """Departure window on day: from after (default now if day is today, else midnight) to
    before (default the end of the service day, 3:30 the next morning)."""
    current = now()
    if after is None:
        after = current.time().replace(second=0, microsecond=0) if day == current.date() else dtime(0, 0)
    ws = datetime.combine(day, after, TZ)
    we = datetime.combine(day, before, TZ) if before else datetime.combine(day + timedelta(days=1), dtime(3, 30), TZ)
    if we < ws:  # e.g. 22:00 to 01:00
        we += timedelta(days=1)
    return ws, we


def _schedule_header(feed, origin, dest, day: date, ws: datetime, we: datetime) -> dict:
    result: dict = {
        "from": origin.name,
        "to": dest.name,
        "date": day.isoformat(),
        "weekday": WEEKDAYS[day.weekday()].capitalize(),
        "window": _fmt_window(ws, we),
    }
    vs, ve = feed.feed_range()
    if vs and ve and not (vs <= day <= ve):
        result["warning"] = (
            f"{day.isoformat()} is outside the published schedule ({vs.isoformat()} to "
            f"{ve.isoformat()}); SEPTA hasn't released timetables for that date yet, so results "
            "may be empty or inaccurate."
        )
    return result


def _partial_service(feed, origin, dest, ws: datetime, we: datetime):
    """When no train reaches dest, the station closest to dest on the way that trains do
    reach in the window, with those trains: during a shuttle-bus replacement this is where
    riders change to the bus (Claymont, for Wilmington). None if trains reach none of them."""
    for stop in reversed(feed.stops_between(origin, dest)):
        rides = feed.direct_rides(origin, stop, ws, we)
        if rides:
            return stop, rides
    return None


def _partial_note(dest, end, have_alerts: bool) -> str:
    note = (
        f"No trains reach {dest.name} in this window, but trains still run as far as "
        f"{end.name}, the closest station on the way (see partial_service)."
    )
    if have_alerts:
        note += f" Check service_alerts for a shuttle bus from {end.name} to {dest.name}."
    return note


def _with_final_stop(feed, train: dict, board_at: str, get_off_at: str) -> dict:
    """Swap the live API's line name for the train's final stop, looked up by train
    number in the timetable, and name the stations that depart/arrive refer to. The line
    is the one at the boarding station, so a through-routed train to Claymont shows as
    "Chestnut Hill East" at Suburban."""
    train = {k: v for k, v in train.items() if k != "at"}
    head = {"train": train.pop("train", None)}
    today = now().date()
    # After midnight a train may belong to yesterday's service day.
    for day in (today, today - timedelta(days=1)):
        final = feed.train_destination(str(head["train"] or ""), day)
        if final:
            head["final_stop"] = final
            train.pop("line", None)
            break
    else:  # not in the timetable (e.g. an extra train): the line is all there is
        head["line"] = train.pop("line", None)
    head["board_at"] = board_at
    head["depart"] = train.pop("depart", None)
    head["get_off_at"] = get_off_at
    head["arrive"] = train.pop("arrive", None)
    return with_summary({**head, **train})


def _with_final_stops(feed, trains: list[dict], origin: str, dest: str) -> list[dict]:
    out = []
    for t in trains:
        if "connection" in t:
            at = t["connection"].get("at")
            try:  # the live API's name for the station, e.g. "Temple U"
                at = feed.resolve_station(at).name
            except (StationNotFound, AmbiguousStation, AttributeError):
                pass
            t["connection"] = _with_final_stop(feed, t["connection"], at, dest)
            out.append(_with_final_stop(feed, t, origin, at))
        else:
            out.append(_with_final_stop(feed, t, origin, dest))
    return out


@mcp.tool(annotations=READ_ONLY)
async def next_trains(from_station: str, to_station: str, count: int = 5) -> dict:
    """Next trains from one station to another right now, with live delay status. Use for
    "when's the next train" questions.

    Uses SEPTA's real-time NextToArrive API (includes connecting trips when there is
    no direct train). Falls back to the published schedule if the live API is down.
    Late trains SEPTA dropped from its live data but that haven't left yet are included,
    marked on_live_board: false, with expected_depart and expected_arrive.
    """
    feed = feeds.get()
    try:
        origin = feed.resolve_station(from_station)
        dest = feed.resolve_station(to_station)
    except (StationNotFound, AmbiguousStation) as e:
        return _station_error(e)

    base = {"from": origin.name, "to": dest.name, "as_of": fmt_time(now())}
    try:
        trains = await anyio.to_thread.run_sync(realtime.next_to_arrive, origin.name, dest.name, count)
    except realtime.SeptaAPIError as e:
        # The alerts come from the same API that just failed, so don't try for them.
        fallback = _train_schedule(origin.stop_id, dest.stop_id, "today", max_results=count, with_alerts=False)
        result = {
            **base,
            "source": "published schedule (live data unavailable)",
            "live_error": str(e),
            "trains": fallback.get("trains") or fallback.get("itineraries") or [],
            **{k: fallback[k] for k in ("partial_service", "note") if k in fallback},
        }
        recent = await anyio.to_thread.run_sync(_recent_departures, feed, origin, dest,
                                               {str(t.get("train")) for t in result["trains"]}, count, False)
        result["trains"] = recent + result["trains"]
        return result
    trains = _with_final_stops(feed, trains, origin.name, dest.name)
    result = {**base, "source": "SEPTA real-time API", "trains": trains}
    dropped, err = await anyio.to_thread.run_sync(_next_trains_dropped, feed, origin, dest, trains, count)
    if dropped:
        result["trains"] = trains = _merge_dropped(trains, dropped, "depart")
        result["board_note"] = BOARD_NOTE.format(station=origin.name)
    if err:
        result["board_check_error"] = err
    if not trains:
        result.update(await anyio.to_thread.run_sync(_station_alerts, origin, dest))
        result.update(await _live_partial_service(feed, origin, dest, count, "service_alerts" in result))
    shown = {str(t.get("train")) for t in trains}
    recent = await anyio.to_thread.run_sync(_recent_departures, feed, origin, dest, shown, count, True)
    result["trains"] = recent + result["trains"]
    return result


# next_trains also lists trains scheduled to leave in the last few minutes (up to count of
# them, on top of the upcoming ones), so a rider who boarded just before the question, or
# a train that left its first stop just before the check, isn't missed.
RECENT_LOOKBACK_MIN = 10


def _recent_departures(feed, origin, dest, shown: set[str], count: int, live: bool) -> list[dict]:
    """Trains the timetable has leaving origin for dest in the last RECENT_LOOKBACK_MIN
    minutes that aren't already listed, marked likely_departed, with live lateness when
    SEPTA has it."""
    current = now()
    rides = [r for r in feed.direct_rides(origin, dest, current - timedelta(minutes=RECENT_LOOKBACK_MIN), current)
             if str(r.train) not in shown and r.depart_dt < current]
    rides = rides[-count:] if count > 0 else []
    if not rides:
        return []
    positions: dict = {}
    if live:
        try:
            positions = {str(t.get("trainno")): t for t in realtime.train_view()}
        except realtime.SeptaAPIError:
            pass
    out = []
    for r in rides:
        d = ride_to_dict(feed, r, current.date())
        d.pop("summary", None)
        d["likely_departed"] = True
        pos = positions.get(str(r.train))
        try:
            late = int(pos.get("late")) if pos else None
        except (TypeError, ValueError):
            late = None
        s = (f"Train {d['train']} (final stop {d['final_stop']}) was scheduled to leave {d['board_at']} at "
             f"{d['depart']} and has likely departed; scheduled to arrive at {d['get_off_at']} at {d['arrive']}")
        if late is not None:
            d["status"] = realtime.late_status(late)
            d["expected_arrive"] = fmt_time(r.arrive_dt + timedelta(minutes=late))
            s += f", expected about {d['expected_arrive']} ({d['status']})"
            if pos.get("currentstop"):
                d["current_stop"] = pos.get("currentstop")
                s += f". Last at {d['current_stop']}"
        out.append({"summary": s + ".", **d})
    return out


def _next_trains_dropped(feed, origin, dest, trains: list[dict], count: int):
    ws, we = _dropped_window()
    scheduled = [
        {"train": r.train, "depart": r.depart_dt, "arrive": r.arrive_dt,
         "final_stop": feed.destination(r.board_trip, feed.services_on(r.service_date))}
        for r in feed.direct_rides(origin, dest, ws, we)
    ]
    on_board = {str(t.get("train")) for t in trains}
    board_until = _clock_near(trains[-1].get("depart"), now()) if trains and len(trains) >= count else None
    return _dropped_trains(scheduled, origin, on_board, board_until, dest)


async def _live_partial_service(feed, origin, dest, count: int, have_alerts: bool) -> dict:
    """next_trains' version of _partial_service: the timetable finds where rail service
    ends tonight, then the live API gives that station's trains."""
    current = now()
    end_of_service = datetime.combine(current.date() + timedelta(days=1), dtime(3, 30), TZ)
    partial = await anyio.to_thread.run_sync(_partial_service, feed, origin, dest, current, end_of_service)
    if not partial:
        return {}
    end, rides = partial
    out: dict = {"rail_service_ends_at": end.name}
    try:
        live = await anyio.to_thread.run_sync(realtime.next_to_arrive, origin.name, end.name, count)
        out["trains"] = _with_final_stops(feed, live, origin.name, end.name)
    except realtime.SeptaAPIError as e:
        live = []
        out["live_error"] = str(e)
    if not live:
        out["trains"] = [ride_to_dict(feed, r, current.date()) for r in rides[:count]]
        out["source"] = "published schedule"
    return {"partial_service": out, "note": _partial_note(dest, end, have_alerts)}


# SEPTA's live boards (Arrivals, NextToArrive) often drop a train once its scheduled time
# has passed, even when it's running late and hasn't come yet, so riders and the model
# conclude it left. Trains the timetable has leaving in this window that the board leaves
# out are looked up one by one to see whether they really left.
DROPPED_LOOKBACK_MIN = 30
DROPPED_LOOKAHEAD_MIN = 20
MAX_DROPPED_CHECKS = 4  # per-train lookups per answer (each is one live API request)
# A train whose expected departure is longer ago than this has almost surely gone.
DROPPED_GRACE_MIN = 3

BOARD_NOTE = (
    "SEPTA's live board leaves out trains once their scheduled time passes, even when they "
    "are running late and haven't come yet. Trains marked on_live_board: false were checked "
    "individually: they haven't left {station} yet, so don't tell riders they've gone."
)


def _clock_near(text, ref: datetime) -> datetime | None:
    """'8:30 pm', '8:30PM' or '8:30 PM' -> that clock time on the day nearest ref."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*([ap])\.?m\.?\s*", str(text or ""), re.I)
    if not m:
        return None
    h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    dt = ref.replace(hour=h, minute=int(m.group(2)), second=0, microsecond=0)
    if dt - ref > timedelta(hours=12):
        dt -= timedelta(days=1)
    elif ref - dt > timedelta(hours=12):
        dt += timedelta(days=1)
    return dt


def _live_stop(stops: list[dict], station, scheduled: datetime) -> dict | None:
    """station's row in a train's live stop list. SEPTA's per-train schedule uses its own
    station names ("Gray 30th Street"), so fall back to matching the scheduled time."""
    names = {normalize(station.name), normalize(realtime.api_station_name(station.name))}
    for row in stops:
        if normalize(str(row.get("station") or "")) in names:
            return row
    want = scheduled.replace(second=0, microsecond=0)
    for row in stops:
        if _clock_near(row.get("scheduled"), want) == want:
            return row
    return None


def _dropped_window() -> tuple[datetime, datetime]:
    current = now()
    return current - timedelta(minutes=DROPPED_LOOKBACK_MIN), current + timedelta(minutes=DROPPED_LOOKAHEAD_MIN)


def _dropped_trains(scheduled: list[dict], station, on_board: set[str], board_until: datetime | None,
                    dest=None) -> tuple[list[dict], str | None]:
    """Trains in `scheduled` ({train, depart, final_stop, arrive?}: the timetable's trains
    leaving station around now) that aren't on the live board but are running and haven't
    left it yet, per SEPTA's live position and stop-by-stop times. Trains scheduled after board_until (the last
    train on a board that was cut off at its count) are skipped. Returns (trains, error)."""
    current = now()
    missing = [
        s for s in scheduled
        if str(s["train"]) not in on_board and (board_until is None or s["depart"] <= board_until)
    ]
    if not missing:
        return [], None
    try:
        positions = {str(t.get("trainno")): t for t in realtime.train_view()}
    except realtime.SeptaAPIError as e:
        return [], f"Couldn't check scheduled trains missing from the live board: {e}"
    found, checks = [], 0
    for s in missing:
        train, sched = str(s["train"]), s["depart"]
        entry = {"train": train, "final_stop": s["final_stop"], "board_at": station.name,
                 "scheduled_depart": fmt_time(sched)}
        if dest is not None and s.get("arrive"):
            entry["get_off_at"] = dest.name
            entry["scheduled_arrive"] = fmt_time(s["arrive"])
        pos = positions.get(train)
        if pos is None:
            # Not running (finished, not started, or cancelled): nothing says it's coming.
            continue
        try:
            late = int(pos.get("late"))
        except (TypeError, ValueError):
            late = None
        grace = current - timedelta(minutes=DROPPED_GRACE_MIN)
        if late is not None and sched + timedelta(minutes=late) < grace:
            continue  # gone, by its current lateness; no need to look it up
        stops: list[dict] = []
        if checks < MAX_DROPPED_CHECKS:
            checks += 1
            try:
                stops = realtime.train_schedule_live(train)
            except realtime.SeptaAPIError:
                pass
        row = _live_stop(stops, station, sched) if stops else None
        if row and row.get("actual"):
            continue  # it has left
        est = _clock_near(row.get("estimated"), sched) if row else None
        if est is None and late is not None:
            est = sched + timedelta(minutes=late)
        if est is None or est < grace:
            continue
        entry["on_live_board"] = False
        entry["expected_depart"] = fmt_time(est)
        if "scheduled_arrive" in entry:
            arow = _live_stop(stops, dest, s["arrive"]) if stops else None
            aest = _clock_near(arow.get("estimated"), s["arrive"]) if arow else None
            if aest is None and late is not None:
                aest = s["arrive"] + timedelta(minutes=late)
            if aest:
                entry["expected_arrive"] = fmt_time(aest)
        entry["status"] = realtime.late_status(late)
        entry["current_stop"] = pos.get("currentstop")
        entry["next_stop"] = pos.get("nextstop")
        track = (pos.get("TRACK_CHANGE") or pos.get("TRACK") or "").strip()
        if track:
            entry["track"] = track
        summary = (f"Train {train} (final stop {s['final_stop']}) isn't on the live board but hasn't left "
                   f"{station.name} yet: scheduled {entry['scheduled_depart']}, expected {entry['expected_depart']}")
        if entry["status"]:
            summary += f" ({entry['status']})"
        if entry.get("expected_arrive"):
            summary += f", arriving at {dest.name} about {entry['expected_arrive']}"
        if entry["current_stop"]:
            summary += f". Last at {entry['current_stop']}"
        found.append({"summary": summary + ".", **entry})
    return found, None


def _merge_dropped(trains: list[dict], dropped: list[dict], time_key: str) -> list[dict]:
    """dropped trains inserted into a board's trains by expected time."""
    if not dropped:
        return trains
    ref = now()

    def key(t):
        dt = _clock_near(t.get("expected_depart") or t.get("scheduled_depart") or t.get(time_key), ref)
        return dt or datetime.max.replace(tzinfo=TZ)

    return sorted(trains + dropped, key=key)


def _bucket(train) -> str:
    """Which half of a station board a train is on: SEPTA numbers northbound trains even
    and southbound trains odd."""
    digits = re.sub(r"\D", "", str(train))
    return "southbound" if digits and int(digits) % 2 else "northbound"


def _board_dropped(feed, st, board: dict, count: int, direction: str | None):
    ws, we = _dropped_window()
    scheduled = feed.departures(st, ws, we)
    if direction:
        want = "northbound" if direction == "N" else "southbound"
        scheduled = [s for s in scheduled if _bucket(s["train"]) == want]
    on_board = {str(t.get("train")) for b in board.values() for t in b}
    # A full half of the board was cut off at count: its later trains just didn't fit.
    ref = now()
    cutoff = {k: _clock_near(b[-1].get("scheduled"), ref) for k, b in board.items() if len(b) >= count}
    scheduled = [s for s in scheduled
                 if (c := cutoff.get(_bucket(s["train"]))) is None or s["depart"] <= c]
    return _dropped_trains(scheduled, st, on_board, None)


@mcp.tool(annotations=READ_ONLY)
async def station_departures(
    station: str,
    count: int = 10,
    direction: Literal["N", "S"] | None = None,
) -> dict:
    """Live departure board for a Regional Rail station: upcoming trains, final stops,
    delays and track numbers.

    direction: "N" or "S" as SEPTA labels trains at that station (roughly: N = headed
    toward the northern end of the system, S = toward the south/west); omit for both.

    SEPTA's board drops late trains once their scheduled time passes, though they haven't
    come yet. These are checked and included, marked on_live_board: false, with
    scheduled_depart, expected_depart and where the train is now.
    """
    feed = feeds.get()
    try:
        st = feed.resolve_station(station)
    except (StationNotFound, AmbiguousStation) as e:
        return _station_error(e)
    try:
        board = await anyio.to_thread.run_sync(realtime.arrivals, st.name, count, direction)
    except realtime.SeptaAPIError as e:
        return {"station": st.name, "error": str(e)}
    result = {"station": st.name, **board}
    dropped, err = await anyio.to_thread.run_sync(_board_dropped, feed, st, board, count, direction)
    for bucket in ("northbound", "southbound"):
        mine = [t for t in dropped if _bucket(t["train"]) == bucket]
        if mine:
            result[bucket] = board[bucket] = _merge_dropped(board[bucket], mine, "departs")
    if dropped:
        result["board_note"] = BOARD_NOTE.format(station=st.name)
    if err:
        result["board_check_error"] = err
    if not any(board.values()):
        result.update(await anyio.to_thread.run_sync(_station_alerts, st))
    return result


@mcp.tool(annotations=READ_ONLY)
async def train_status(train_number: str) -> dict:
    """Where a specific train is right now and how late it's running, plus its stop-by-stop
    estimated times. train_number is SEPTA's train number, e.g. "5305"."""
    train_number = re.sub(r"\D", "", train_number)
    out: dict = {"train": train_number}
    try:
        out["position"] = await anyio.to_thread.run_sync(realtime.train_position, train_number)
        if out["position"] is None:
            out["position_note"] = "Train isn't currently reporting a position (not running yet, finished, or not in service today)."
    except realtime.SeptaAPIError as e:
        out["position_error"] = str(e)
    try:
        stops = await anyio.to_thread.run_sync(realtime.train_schedule_live, train_number)
        if stops:
            out["stops"] = stops
    except realtime.SeptaAPIError as e:
        out["stops_error"] = str(e)
    if "stops" not in out:
        static = feeds.get().trip_stops(train_number, now().date())
        if static:
            out["stops"] = static
            out["stops_source"] = "published schedule"
    return out


@mcp.tool(annotations=READ_ONLY)
async def service_alerts(
    line: str | None = None,
    mode: Literal["regional_rail", "metro", "bus"] | None = None,
) -> dict:
    """Current SEPTA service alerts, advisories and detours for Regional Rail, the Metro
    (subway and trolleys) and buses, including closed stations, shuttle buses replacing
    trains, platform changes and elevator outages. Alerts with upcoming: true haven't
    started yet (see starts).

    line: a Regional Rail line ("Media/Wawa", "Paoli"), Metro line ("L1", "MFL", "Broad
        Street Line", "T3", "Route 101") or bus route ("42"). Omit for every line.
    mode: only alerts for this mode. Without line or mode, bus alerts (mostly detours,
        often 100+) are summarized as a list of routes rather than listed.
    System-wide alerts are always included.
    """
    try:
        alerts = await anyio.to_thread.run_sync(realtime.alerts)
    except realtime.SeptaAPIError as e:
        return {"error": str(e)}
    partial = _partial(alerts)
    for a in alerts:
        if a["mode"] == "metro":
            a["lines"] = _alert_lines(a)
    if mode:
        alerts = [a for a in alerts if a["mode"] in (mode, "systemwide")]
    if line:
        matched = _match_alerts(alerts, line)
        result: dict = {"line": line, "alerts": matched, "count": len(matched), **partial}
        if not any(a["mode"] != "systemwide" for a in matched):
            result["note"] = f"No current alerts for '{line}'."
            result.update(_lines_with_alerts(alerts))
        return result
    if mode is None:
        shown = [a for a in alerts if a["mode"] != "bus"]
        result = {"alerts": shown, "count": len(shown), **partial}
        if len(shown) < len(alerts):
            result["bus_routes_with_alerts"] = _lines_with_alerts(alerts)["bus_routes_with_alerts"]
            result["note"] = "Bus alerts aren't listed here; pass line='<route>' or mode='bus' for them."
        return result
    return {"alerts": alerts, "count": len(alerts), **partial}


def _lines_with_alerts(alerts: list[dict]) -> dict:
    def names(modes):
        return sorted({str(a["route_name"]) for a in alerts if a["mode"] in modes}, key=lambda n: (len(n), n))

    out = {}
    if rail_metro := names(("regional_rail", "metro")):
        out["lines_with_alerts"] = rail_metro
    if bus := names(("bus",)):
        out["bus_routes_with_alerts"] = bus
    return out


def _match_alerts(alerts: list[dict], line: str) -> list[dict]:
    try:
        metro_lines = set(metro.resolve_lines(line))
    except ValueError:
        metro_lines = set()
    bus_route = re.sub(r"^(?:bus|route|rt)\.?\s+", "", line.strip().lower())
    rail_words = _line_parts(line)
    return [
        a for a in alerts
        if a["mode"] == "systemwide"
        or (a["mode"] == "regional_rail" and rail_words & _line_parts(str(a.get("route_name", ""))))
        or (a["mode"] == "metro" and metro_lines & set(a.get("lines", [])))
        or (a["mode"] == "bus" and str(a.get("route_name", "")).lower() == bus_route)
    ]


# ---------------------------------------------------------------------------
# Metro (subway, trolley, Norristown High Speed Line)
# ---------------------------------------------------------------------------


def _metro_feed(day: date | None = None):
    return feeds.get(day, "metro")


def _line_codes(line: str | None) -> set[str] | None:
    return set(metro.resolve_lines(line)) if line else None


def _metro_alerts(*stations) -> dict:
    """Current alerts for the Metro lines serving these stations (those they share, or
    else all of them), to explain an empty result."""
    route_sets = [s.routes for s in stations]
    lines = set.intersection(*route_sets) or set.union(*route_sets)
    try:
        alerts = realtime.alerts()
    except realtime.SeptaAPIError as e:
        return {"alerts_error": str(e)}
    relevant = [
        {**a, "lines": _alert_lines(a)}
        for a in alerts
        if a["mode"] == "systemwide" or set(_alert_lines(a)) & lines
    ]
    return {"service_alerts": relevant, **_partial(alerts)} if relevant else _partial(alerts)


def _partial(alerts) -> dict:
    """alerts_note, when some of SEPTA's alerts couldn't be read (or are still loading)."""
    return {"alerts_note": alerts.note} if getattr(alerts, "note", None) else {}


def _alert_lines(a: dict) -> list[str]:
    """The Metro lines an alert is about."""
    return a.get("lines") or metro.ALERT_LINES.get(a["route_id"], [])


def _alert_mentions(a: dict, name: str) -> bool:
    """Whether an alert names this station or stop ("11th St" in "11th St Station Closed")."""
    n = normalize(name)
    text = normalize(" ".join(str(a.get(k) or "") for k in ("current", "advisory", "detour")))
    return bool(n) and f" {n} " in f" {text} "


ALERTS_NOTE = (
    "Current SEPTA alerts for these lines and stops: closed stations, shuttle buses, platform "
    "changes. The schedule doesn't reflect them; check them before giving directions."
)


def _metro_trip_alerts(lines: set[str], names: list[str]) -> dict:
    """Alerts a rider on these Metro lines should know before setting out: the lines'
    advisories (closed stations, shuttle buses, platform changes; not the overnight
    buses' detours), plus any Metro alert naming one of these stations."""
    try:
        alerts = realtime.alerts()
    except realtime.SeptaAPIError as e:
        return {"alerts_error": str(e)}
    relevant = [
        {**a, "lines": _alert_lines(a)}
        for a in alerts
        if a["mode"] == "metro" and (
            (set(_alert_lines(a)) & lines and ("advisory" in a or "current" in a))
            or any(_alert_mentions(a, n) for n in names)
        )
    ]
    if not relevant:
        return _partial(alerts)
    return {"service_alerts": relevant, "alerts_note": " ".join(filter(None, [ALERTS_NOTE, alerts.note]))}


def _metro_alerts_about(names: list[str]) -> dict:
    """Metro alerts naming any of these stops, e.g. for a stop that isn't in the schedule
    because it's closed."""
    try:
        alerts = realtime.alerts()
    except realtime.SeptaAPIError:
        return {}
    about = [
        {**a, "lines": _alert_lines(a)}
        for a in alerts
        if a["mode"] == "metro" and any(_alert_mentions(a, n) for n in names)
    ]
    return {"service_alerts": about, **_partial(alerts)} if about else _partial(alerts)


def _not_named(feed, query: str, st) -> bool:
    """Whether a stop was picked for query only because its name is close: "11th St"
    finds 13th St, which is a different station."""
    q = normalize(feed.stop_alias.get(query.strip(), query))
    if query.strip() in feed.stops or query.strip() in feed.stop_alias or q in feed.ALIASES:
        return False
    return not set(q.split()) <= set(normalize(st.name).split())


def _substitution_notes(feed, pairs: list[tuple[str, object]], result: dict) -> None:
    """Add the Metro alerts naming a stop the rider asked for, and say so when that stop
    isn't in the schedule and a similar name was used (a closed station: "11th St" finds
    13th St or the trolley stop at Girard Av & 11th St)."""
    about = _metro_alerts_about([q for q, _ in pairs]).get("service_alerts", [])
    have = result.setdefault("service_alerts", [])
    have += [a for a in about if a not in have]
    if not have:
        del result["service_alerts"]
    notes = []
    for query, st in pairs:
        if normalize(query) == normalize(st.name):
            continue
        if any(_alert_mentions(a, query) for a in about):
            notes.append(f"SEPTA has an alert about '{query}' (see service_alerts): it may be closed. "
                         f"{st.name}, the closest name in the schedule, was used; tell the rider.")
        elif _not_named(feed, query, st):
            notes.append(f"No current stop is named '{query}', so {st.name}, the closest name, was used. "
                         "Check it's the stop the rider meant.")
    if notes:
        result["station_note"] = " ".join(notes)


def _line_labels(feed, routes) -> list[str]:
    order = list(metro.LINES)
    return [feed.line(r).label for r in sorted(routes, key=lambda r: (order.index(r) if r in order else len(order), r))]


@mcp.tool(annotations=READ_ONLY)
async def find_metro_stop(query: str, line: str | None = None) -> dict:
    """Look up SEPTA Metro stations and trolley stops by (partial) name, optionally on one
    line ("L1", "Broad Street Line", "T3", "Route 15"...).

    Returns matching stops with the lines that serve them. Trolley street stops are named
    by intersection, e.g. "Lancaster Av & 40th St". A station that's closed isn't in the
    schedule; service_alerts then has SEPTA's alert about it.
    """
    try:
        codes = _line_codes(line)
        feed = _metro_feed()
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}
    stops = feed.search_stations(query, routes=codes)
    result: dict = {
        "query": query,
        "stops": [
            {
                "name": s.name,
                "stop_id": s.stop_id,
                "lines": _line_labels(feed, s.routes),
                "wheelchair_accessible": s.wheelchair,
            }
            for s in stops
        ],
    }
    about = await anyio.to_thread.run_sync(_metro_alerts_about, [query])
    if about:
        result.update(about)
        if not any(normalize(s.name) == normalize(query) for s in stops):
            result["note"] = (f"No current station is named '{query}'; SEPTA's alerts about it are in "
                              "service_alerts (it may be closed). The stops listed only have similar names.")
    return result


@mcp.tool(annotations=READ_ONLY)
async def metro_schedule(
    from_stop: str,
    to_stop: str,
    date: str = "today",
    depart_after: str | None = None,
    depart_before: str | None = None,
    line: str | None = None,
    max_results: int = 20,
) -> dict:
    """Scheduled SEPTA Metro trips from one station or stop to another on a given day:
    the subway (L1 Market-Frankford Line; B1/B2 Broad Street Line, B3 Broad-Ridge Spur),
    trolleys (T1–T5, G1, D1, D2) and the M1 Norristown High Speed Line.

    Args:
        from_stop: Station or trolley stop, e.g. "15th St", "Frankford Transit Center",
            "Lancaster Av & 40th St".
        to_stop: Destination station or stop.
        date: "today", "tomorrow", a weekday name, or YYYY-MM-DD.
        depart_after / depart_before: Departure window, e.g. "07:00" or "7:30 AM". Defaults
            to now (or start of day) through the end of the service day.
        line: Only this line, e.g. "L1", "MFL", "Broad Street Line", "T3" or "Route 101".
            Also picks the right stop when a name is shared by several lines.
        max_results: Cap on trips returned.

    Trips are identified by line and toward (the direction's last stop). Without a direct
    trip it returns one-transfer itineraries, including short walks between nearby stations
    (walk_to). Doesn't combine Metro with Regional Rail. For the next departures with live
    delays, use metro_departures.

    Subway (L1, B1-B3) times are approximate. Each subway line gets at least three times,
    even past depart_before, with minutes_after_previous, and subway_frequency says how
    often trains run; tell the rider both rather than one exact time.

    The times are the published schedule. service_alerts lists current SEPTA alerts for
    the lines and stations used (closed stations, shuttle buses, platform changes): pass
    them on. station_note says when a stop the rider named isn't in the schedule.
    """
    return await anyio.to_thread.run_sync(
        lambda: _metro_schedule(from_stop, to_stop, date, depart_after, depart_before, line, max_results)
    )


def _metro_schedule(from_stop, to_stop, date, depart_after, depart_before, line, max_results) -> dict:
    try:
        day = parse_date(date)
        after = parse_clock(depart_after)
        before = parse_clock(depart_before)
        codes = _line_codes(line)
        feed = _metro_feed(day)
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}
    try:
        origin = feed.resolve_station(from_stop, codes)
        dest = feed.resolve_station(to_stop, codes)
    except (StationNotFound, AmbiguousStation) as e:
        return {**_station_error(e), **_metro_alerts_about([from_stop, to_stop])}
    if origin.stop_id == dest.stop_id:
        return {"error": "Origin and destination are the same stop."}

    ws, we = _window(day, after, before)
    result = _schedule_header(feed, origin, dest, day, ws, we)
    # Subway results also use the trains just before the window (for the gap to the first
    # one) and after it (to show at least a few).
    nearby = feed.direct_rides(origin, dest, ws - metro.HEADWAY_SPAN, we + timedelta(hours=2))
    if codes:
        on_line = [r for r in nearby if r.board_trip.route_id in codes]
        if not on_line and any(ws <= r.depart_dt <= we for r in nearby):
            result["note"] = f"No {line} trips between these stops in this window; these are on other lines."
        nearby = on_line or nearby
    rides = [r for r in nearby if ws <= r.depart_dt <= we]
    shown = _with_subway_minimum(feed, rides[:max_results], nearby, ws)
    journeys = []
    if shown:
        result["trips"] = [_metro_trip(feed, r, nearby, day) for r in shown]
        more = len(rides) - sum(1 for r in shown if ws <= r.depart_dt <= we)
        if more > 0:
            result["more_available"] = more
        result.update(_subway_frequency(feed, shown, nearby))
    else:
        journeys = feed.transfer_journeys(origin, dest, ws, we)
        if journeys:
            result["note"] = "No direct trips; these itineraries need one transfer."
            result["itineraries"] = [_metro_itinerary(feed, l1, l2, day) for l1, l2 in journeys[:max_results]]
            if any(feed.line(leg.board_trip.route_id).approximate for j in journeys[:max_results] for leg in j):
                result["subway_note"] = metro.SUBWAY_NOTE
        else:
            result["trips"] = []
            result["note"] = "No scheduled service between these stops in this window."
            result.update(_metro_alerts(origin, dest))
    if "service_alerts" not in result and "alerts_error" not in result:
        used = {r.board_trip.route_id for r in shown} or {
            leg.board_trip.route_id for j in journeys[:max_results] for leg in j
        }
        result.update(_metro_trip_alerts(used, [from_stop, to_stop, origin.name, dest.name]))
    _substitution_notes(feed, [(from_stop, origin), (to_stop, dest)], result)
    result["schedule_source"] = feed.summary()
    return result


def _with_subway_minimum(feed, shown: list, nearby: list, ws: datetime) -> list:
    """shown, plus the next trains on each subway line in nearby until it has
    SUBWAY_MIN_TIMES, even past the end of the window."""
    out = list(shown)
    have = {id(r) for r in out}
    for code in {r.board_trip.route_id for r in nearby if feed.line(r.board_trip.route_id).approximate}:
        missing = metro.SUBWAY_MIN_TIMES - sum(1 for r in out if r.board_trip.route_id == code)
        later = [r for r in nearby if r.board_trip.route_id == code and r.depart_dt >= ws and id(r) not in have]
        out += later[:max(0, missing)]
    return sorted(out, key=lambda r: (r.depart_dt, r.arrive_dt))


def _metro_trip(feed, r, nearby: list, day: date) -> dict:
    d = metro.ride_to_dict(feed, r, day)
    if feed.line(r.board_trip.route_id).approximate:
        before = [p for p in nearby if p.board_trip.route_id == r.board_trip.route_id and p.depart_dt < r.depart_dt]
        metro.mark_approximate(d, metro.gap_minutes(before[-1].depart_dt, r.depart_dt) if before else None)
    return d


def _subway_frequency(feed, shown: list, nearby: list) -> dict:
    """subway_frequency for each subway line in shown, around its first train there, from
    the trains in nearby (all of which reach the rider's stop)."""
    freqs = []
    for code in dict.fromkeys(r.board_trip.route_id for r in shown):
        line_ = feed.line(code)
        if not line_.approximate:
            continue
        first = next(r for r in shown if r.board_trip.route_id == code)
        times = [
            r.depart_dt for r in nearby
            if r.board_trip.route_id == code and abs(r.depart_dt - first.depart_dt) <= metro.HEADWAY_SPAN
        ]
        f = metro.frequency(line_, feed.toward(first.board_trip), times, first.depart_dt)
        if f:
            freqs.append(f)
    if not any(feed.line(r.board_trip.route_id).approximate for r in shown):
        return {}
    return {"subway_frequency": freqs, "subway_note": metro.SUBWAY_NOTE}


def _metro_itinerary(feed, l1, l2, day: date) -> dict:
    a, b = metro.ride_to_dict(feed, l1, day), metro.ride_to_dict(feed, l2, day)
    wait = int((l2.depart_dt - l1.arrive_dt).total_seconds() // 60)
    walk = dict(feed.walk_links.get(l1.alight.stop_id, [])).get(l2.board.stop_id)
    change = f"change at {a['get_off_at']}"
    if walk is not None:
        change += f", walk to {b['board_at']} (about {walk} min),"
    how_often = ""
    for ride, leg in ((l1, a), (l2, b)):
        if feed.line(ride.board_trip.route_id).approximate:
            f = feed.frequency(feed.stops[ride.board.stop_id], ride.board_trip, ride.depart_dt)
            metro.mark_approximate(leg, None)
            if f:
                leg["runs_every_min"] = f["every_min"]
                how_often += f" The {leg['line_label']} runs about every {f['every_min']} min then."
    out = {
        "summary": (
            f"Take the {a['line_label']} toward {a['toward']} from {a['board_at']} at {a['depart']}, "
            f"{change} and take the {b['line_label']} toward {b['toward']} at {b['depart']} "
            f"({wait} min after arriving), arrive at {b['get_off_at']} at {b['arrive']}.{how_often}"
        ),
        "depart": a["depart"],
        "arrive": b["arrive"],
        "duration_min": int((l2.arrive_dt - l1.depart_dt).total_seconds() // 60),
        "transfer_at": a["get_off_at"],
        "transfer_wait_min": wait,
    }
    if walk is not None:
        out["walk_to"] = b["board_at"]
        out["walk_min"] = walk
    out["legs"] = [a, b]
    return out


@mcp.tool(annotations=READ_ONLY)
async def metro_departures(stop: str, line: str | None = None, count: int = 10) -> dict:
    """Next departures from a SEPTA Metro station or trolley stop, with live delays where
    SEPTA reports them.

    line: only this line ("L1", "T3", "Route 15"...); also picks the right stop when a
    name is shared. Trolleys and the M1 report live delays (status, expected). The subway
    lines (L1, B1-B3) don't, and their times are approximate: each subway direction gets at
    least three times with minutes_after_previous, and subway_frequency says how often
    trains run; tell the rider both rather than one exact time. At a busy stop the subway
    times are cut to one or two per direction (subway_trimmed); pass line for more.
    service_alerts lists current alerts for these lines and this stop (closed stations,
    shuttle buses, platform changes): pass them on.
    """
    try:
        codes = _line_codes(line)
        feed = _metro_feed()
        st = feed.resolve_station(stop, codes)
    except (StationNotFound, AmbiguousStation) as e:  # before ValueError: they're ValueErrors
        return {**_station_error(e), **await anyio.to_thread.run_sync(_metro_alerts_about, [stop])}
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}

    current = now()
    # From a while back: a trip that was due 20 minutes ago may be running 25 late.
    deps = feed.departures(st, current - timedelta(minutes=45), current + timedelta(hours=6))
    if codes:
        deps = [d for d in deps if d[1].route_id in codes]
    result: dict = {"stop": st.name, "lines": _line_labels(feed, st.routes & codes if codes else st.routes),
                    "as_of": fmt_time(current)}

    live_lines = sorted({t.route_id for _, t, _ in deps if feed.line(t.route_id).live})
    vehicles: dict[str, dict] = {}
    for code in live_lines:
        try:
            for v in await anyio.to_thread.run_sync(realtime.transit_view, code):
                if v["trip"]:
                    vehicles[str(v["trip"])] = v
        except realtime.SeptaAPIError as e:
            result["live_error"] = str(e)
            break

    out = []
    previous: dict[tuple[str, str], datetime] = {}  # (line, direction) -> last departure
    for sched, trip, i in deps:
        key = (trip.route_id, trip.direction_id)
        before, previous[key] = previous.get(key), sched
        v = vehicles.get(trip.trip_id)
        if v and _already_passed(v, trip.times[i].seq):
            continue
        late = v["minutes_late"] if v else None
        expected = sched + timedelta(minutes=late) if late is not None else sched
        if expected < current - timedelta(minutes=1):
            continue
        line_ = feed.line(trip.route_id)
        d = {"line": line_.code, "line_label": line_.label, "toward": feed.toward(trip), "scheduled": fmt_time(sched)}
        if v:
            d["status"] = realtime.late_status(late) or "running, no delay estimate"
            if late:
                d["expected"] = fmt_time(expected)
            d["vehicle"] = v["vehicle"]
        elif line_.approximate:
            d["status"] = "approximate (no live subway data)"
        else:
            d["status"] = "scheduled"
        summary = f"{line_.label} toward {d['toward']} leaves at {d['scheduled']}"
        if "expected" in d:
            summary += f", expected {d['expected']}"
        if line_.approximate:
            d = metro.mark_approximate({"summary": f"{summary}.", **d}, metro.gap_minutes(before, sched) if before else None)
        else:
            d = {"summary": f"{summary} ({d['status']}).", **d}
        out.append((expected, d, trip, key))
    out.sort(key=lambda x: x[0])
    shown, per_direction = _departure_board(feed, out, count)
    result["departures"] = [d for _, d, _, _ in shown]
    if per_direction:
        result["subway_trimmed"] = (
            f"Busy stop: only the next {per_direction} subway train{'s' if per_direction > 1 else ''} per line "
            "and direction are listed. minutes_after_previous is still the gap to the train before, "
            "which may not be listed. For more subway times, call again with line (e.g. \"L1\")."
        )
    freqs = []
    for key in dict.fromkeys(k for _, _, t, k in shown if feed.line(t.route_id).approximate):
        expected, _, trip, _ = next(x for x in shown if x[3] == key)
        if f := feed.frequency(st, trip, expected):
            freqs.append(f)
    if any(feed.line(t.route_id).approximate for _, _, t, _ in shown):
        result["subway_frequency"] = freqs
        result["subway_note"] = metro.SUBWAY_NOTE
    if not result["departures"]:
        result["note"] = "No departures from this stop in the next six hours."
        result.update(await anyio.to_thread.run_sync(_metro_alerts, st))
    else:
        lines = {t.route_id for _, _, t, _ in shown}
        result.update(await anyio.to_thread.run_sync(_metro_trip_alerts, lines, [stop, st.name]))
    await anyio.to_thread.run_sync(_substitution_notes, feed, [(stop, st)], result)
    vs, ve = feed.feed_range()
    if vs and ve and not (vs <= current.date() <= ve):
        result["warning"] = f"Today is outside the published Metro schedule ({vs.isoformat()} to {ve.isoformat()})."
    return result


# A departure board longer than this (or than the count asked for, if more) gets fewer
# subway times per line and direction.
BOARD_LIMIT = 12


def _departure_board(feed, out: list, count: int) -> tuple[list, int | None]:
    """The departures to list from out (sorted (expected, entry, trip, (line, direction))
    tuples), and how many subway times per direction it was cut to (None if not cut).

    Normally that's the first count, plus later subway trains until each subway line and
    direction has SUBWAY_MIN_TIMES, to show how often they come. At a busy stop that can
    triple the board (15th St/City Hall has six subway directions), so past BOARD_LIMIT
    subway directions are cut to 2 times each, then to 1: a time and its gap to the train
    before still say how often trains come.
    """
    def is_subway(x) -> bool:
        return feed.line(x[2].route_id).approximate

    directions = list(dict.fromkeys(x[3] for x in out if is_subway(x)))
    shown = out[:count]
    for key in directions:
        missing = metro.SUBWAY_MIN_TIMES - sum(1 for x in shown if x[3] == key)
        if missing > 0:
            shown += [x for x in out[count:] if x[3] == key][:missing]
    limit = max(count, BOARD_LIMIT)
    per_direction = None
    for n in (2, 1):
        if len(shown) <= limit:
            break
        others = [x for x in out[:count] if not is_subway(x)]
        shown = others + [x for key in directions for x in [y for y in out if y[3] == key][:n]]
        per_direction = n
    return sorted(shown, key=lambda x: x[0]), per_direction


def _already_passed(vehicle: dict, stop_sequence: int) -> bool:
    try:
        return int(vehicle.get("next_stop_sequence")) > stop_sequence
    except (TypeError, ValueError):
        return False


@mcp.tool(annotations=READ_ONLY)
async def metro_vehicles(line: str) -> dict:
    """Where the trolleys or Norristown High Speed Line cars on a line are right now: next
    stop, direction, and how late. line: e.g. "T1", "Route 15", "D", "M1". The subway
    lines (L1, B1-B3) don't report positions."""
    try:
        codes = metro.resolve_lines(line)
    except ValueError as e:
        return {"error": str(e)}
    try:
        feed = _metro_feed()
    except RuntimeError:  # FeedUnavailable, or the download failed
        feed = None  # vehicles still make sense without stop names
    out: dict = {"as_of": fmt_time(now()), "lines": []}
    for code in codes:
        info = metro.line_info(code)
        entry: dict = {"line": code, "line_label": info.label}
        if not info.live:
            entry["note"] = "SEPTA's public API has no live positions for the subway."
            out["lines"].append(entry)
            continue
        try:
            vehicles = await anyio.to_thread.run_sync(realtime.transit_view, code)
        except realtime.SeptaAPIError as e:
            entry["error"] = str(e)
            out["lines"].append(entry)
            continue
        entry["vehicles"] = [_vehicle(feed, v) for v in vehicles]
        out["lines"].append(entry)
    return out


def _vehicle(feed, v: dict) -> dict:
    next_stop = v["next_stop"]
    if not next_stop and feed and v["next_stop_id"]:
        sid = feed.stop_alias.get(str(v["next_stop_id"]), str(v["next_stop_id"]))
        next_stop = feed.stops[sid].name if sid in feed.stops else None
    d = {
        "vehicle": v["vehicle"],
        "direction": v["direction"],
        "toward": v["destination"],
        "next_stop": next_stop,
        "status": realtime.late_status(v["minutes_late"]),
        "minutes_late": v["minutes_late"],
        "reported_at": v["reported_at"],
        "lat": v["lat"],
        "lon": v["lon"],
    }
    if v["seats"]:
        d["seats"] = v["seats"]
    return d


# ---------------------------------------------------------------------------
# Buses
# ---------------------------------------------------------------------------


def _bus_feed(day: date | None = None):
    return feeds.get(day, "bus")


def _bus_routes(feed, route: str | None) -> set[str] | None:
    return set(feed.resolve_routes(route)) if route else None


def _bus_alerts(feed, routes: set[str]) -> dict:
    """Current alerts (mostly detours) for these bus routes, to explain an empty result."""
    names = {(feed.routes.get(r, {}).get("route_short_name") or r).lower() for r in routes}
    try:
        alerts = realtime.alerts()
    except realtime.SeptaAPIError as e:
        return {"alerts_error": str(e)}
    relevant = [
        a for a in alerts
        if a["mode"] == "systemwide" or (a["mode"] == "bus" and str(a.get("route_name", "")).lower() in names)
    ]
    return {"service_alerts": relevant, **_partial(alerts)} if relevant else _partial(alerts)


def _corner_dict(feed, corner) -> dict:
    stops = []
    for i in corner.stops:
        row = feed.stop_rows[i]
        s = {"stop_id": row["stop_id"], "name": row["stop_name"], "routes": feed.routes_label(row.get("routes", "").split())}
        where = feed.where(i)
        if where:
            s["where"] = where
        stops.append(s)
    return {
        "name": corner.name,
        "stop_id": corner.stop_id,
        "routes": feed.routes_label(corner.routes),
        "wheelchair_accessible": corner.wheelchair,
        "stops_here": stops,
    }


@mcp.tool(annotations=READ_ONLY)
def find_bus_stop(query: str, route: str | None = None) -> dict:
    """Look up SEPTA bus stops, optionally on one route ("42", "K").

    query: cross streets in either order ("Broad and Walnut", "Walnut St & Broad St"), one
    street ("Chelten Av"), or the stop number on the sign ("stop 10266"). Each result is an
    intersection, with the routes stopping there; stops_here lists its stops, each with the
    corner it's on and which way its buses go (where).
    """
    try:
        feed = _bus_feed()
        routes = _bus_routes(feed, route)
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}
    return {"query": query, "stops": [_corner_dict(feed, c) for c in feed.search_stops(query, routes)]}


@mcp.tool(annotations=READ_ONLY)
async def bus_schedule(
    from_stop: str,
    to_stop: str | None = None,
    date: str = "today",
    depart_after: str | None = None,
    depart_before: str | None = None,
    route: str | None = None,
    max_results: int = 20,
) -> dict:
    """Scheduled SEPTA buses (and trackless trolleys) from one stop to another on a given
    day, on routes that go directly between them; or, without to_stop, every bus leaving
    from_stop that day, in every direction.

    Args:
        from_stop / to_stop: Cross streets in either order ("Broad and Olney"), or the stop
            number on the sign ("stop 10266"). Leave out to_stop to list every bus from
            from_stop (with route and toward), plus by_route: how many buses each route
            and direction runs from the stop in the window, 0 for a route that doesn't.
        date: "today", "tomorrow", a weekday name, or YYYY-MM-DD.
        depart_after / depart_before: Departure window, e.g. "07:00" or "7:30 AM". Defaults
            to now (or start of day) through the end of the service day.
        route: Only this route, e.g. "42" or "K". Also picks the right stop when a name is
            ambiguous.
        max_results: Cap on trips returned.

    board_at is the intersection; board_stop is the stop there the bus leaves from,
    board_stop_where which corner it's on, and board_stop_id the number on its sign. Doesn't plan trips
    that change buses: without a direct bus it lists the routes at each end.
    other_buses_from_origin counts the buses leaving from_stop in the window that don't go
    to to_stop, by route and direction; count 0 means no other destination would show
    more times. When a route
    runs no bus in the window, later_service gives its next scheduled bus from the stop
    (or next_trip, to to_stop) within a week, and the days it runs there. For the next
    buses with live delays, use bus_departures.
    """
    return await anyio.to_thread.run_sync(
        lambda: _bus_schedule(from_stop, to_stop, date, depart_after, depart_before, route, max_results)
    )


def _bus_schedule(from_stop, to_stop, date, depart_after, depart_before, route, max_results) -> dict:
    try:
        day = parse_date(date)
        after = parse_clock(depart_after)
        before = parse_clock(depart_before)
        feed = _bus_feed(day)
        routes = _bus_routes(feed, route)
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}
    try:
        origin = feed.resolve_stop(from_stop, routes)
        dest = feed.resolve_stop(to_stop, routes) if to_stop else None
    except (StationNotFound, AmbiguousStation) as e:
        return _station_error(e)
    ws, we = _window(day, after, before)
    if dest is None:
        return _bus_stop_schedule(feed, origin, day, ws, we, routes, max_results)
    if origin.stop_id == dest.stop_id:
        return {"error": "Origin and destination are the same stop."}

    result = _schedule_header(feed, origin, dest, day, ws, we)
    rides = feed.rides(origin, dest, ws, we, routes)
    result["trips"] = [bus.ride_to_dict(feed, r, day) for r in rides[:max_results]]
    if len(rides) > max_results:
        result["more_available"] = len(rides) - max_results
    result["other_buses_from_origin"] = _other_buses(feed, origin, dest, rides, ws, we, routes)
    if not rides:
        shared = origin.routes & dest.routes
        if shared:
            result["note"] = (
                f"Routes {feed.routes_label(shared)} serve both stops, but no bus goes from "
                f"{origin.name} to {dest.name} in this window. later_service lists every "
                f"bus route's next bus from {origin.name}, whatever its destination."
            )
            nxt = _next_bus_ride(origin, dest, shared, we)
            if nxt:
                result["next_trip"] = nxt
            result["later_service"] = _bus_service_ahead(feed, origin, shared, we)
            result.update(_bus_alerts(feed, shared))
        else:
            result["note"] = (
                "No bus route goes directly between these stops; the trip needs a change, which "
                "this tool doesn't plan. Consider a corner both routes serve, or the Metro."
            )
            result["routes_at_origin"] = feed.routes_label(origin.routes)
            result["routes_at_destination"] = feed.routes_label(dest.routes)
    result["schedule_source"] = feed.summary()
    return result


_DAY_ABBR = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_AHEAD_DAYS = 7


def _days_label(days: set[int]) -> str:
    """Weekdays (0 = Monday) as riders say them: "every day", "weekdays (Mon-Fri)", "Sat, Sun"."""
    if not days:
        return "no days"
    if len(days) == 7:
        return "every day"
    named = {frozenset(range(5)): "weekdays (Mon-Fri)", frozenset({5, 6}): "weekends (Sat, Sun)",
             frozenset(range(6)): "Mon-Sat"}
    return named.get(frozenset(days)) or ", ".join(_DAY_ABBR[d] for d in sorted(days))


def _fmt_when(dt: datetime) -> str:
    return f"{_DAY_ABBR[dt.weekday()]} {dt.strftime('%b')} {dt.day}, {fmt_time(dt)}"


def _same_corner(feed, corner):
    """corner (from another day's feed) in feed, by its stop numbers; None if it's gone."""
    i = feed.stop_index.get(corner.stop_id)
    return feed.corners[feed.corner_of[i]] if i is not None else None


def _days_ahead(start: datetime):
    """(day, its feed, window start, window end) for each calendar day from start's through
    _AHEAD_DAYS days on, each from start (on the first) or midnight to the next midnight."""
    for k in range(_AHEAD_DAYS + 1):
        d = start.date() + timedelta(days=k)
        try:
            f = _bus_feed(d)
        except (FeedUnavailable, RuntimeError):
            return
        ds = datetime.combine(d, dtime(0, 0), TZ)
        yield d, f, max(start, ds), ds + timedelta(days=1)


def _bus_service_ahead(feed, corner, routes: set[str], after: datetime) -> list[dict]:
    """For each of these routes at corner, in each direction: its next scheduled bus from
    the corner after `after` (looking a week ahead) and the days of the next week it runs
    there; routes with no bus there all week are listed as such."""
    found: dict[tuple[str, str], dict] = {}
    for d, f, ws, we in _days_ahead(after):
        c = _same_corner(f, corner)
        if c is None:
            continue
        for dt, ti, p in f.departures(c, ws, we, routes):
            if dt.date() != d:
                continue
            trip = f.trips[ti]
            key = (trip.route_id, f.toward(ti))
            e = found.get(key)
            if e is None:
                e = found[key] = {
                    "route": f.routes.get(trip.route_id, {}).get("route_short_name") or trip.route_id,
                    "route_label": f.route_label(trip.route_id),
                    "toward": key[1],
                    "next_bus": _fmt_when(dt),
                    "next_bus_date": d.isoformat(),
                    "board_stop_id": f.stop_rows[f.st_stop[p]]["stop_id"],
                    "_days": set(),
                }
            if d > after.date():  # whole days only
                e["_days"].add(d.weekday())
    first, last = after.date() + timedelta(days=1), after.date() + timedelta(days=_AHEAD_DAYS)
    span = f"{first.strftime('%b')} {first.day}-{last.strftime('%b') + ' ' if last.month != first.month else ''}{last.day}"
    out = []
    for e in sorted(found.values(), key=lambda e: (bus._route_order(e["route"]), e["next_bus_date"])):
        e["runs_here"] = f"{_days_label(e.pop('_days'))}, judging by {span}"
        out.append({"summary": f"{e['route_label']} toward {e['toward']}: next bus {e['next_bus']}; "
                               f"runs here {e['runs_here']}.", **e})
    served = {k[0] for k in found}
    for r in sorted(routes - served, key=lambda r: bus._route_order(feed.routes.get(r, {}).get("route_short_name") or r)):
        if r in corner.routes:
            label = feed.route_label(r)
            out.append({"summary": f"{label}: no scheduled bus from this stop in the next {_AHEAD_DAYS} days.",
                        "route_label": label, "next_bus": None})
    return out


def _next_bus_ride(origin, dest, routes: set[str], after: datetime) -> dict | None:
    """The first direct bus from origin to dest after `after`, looking a week ahead."""
    for d, f, ws, we in _days_ahead(after):
        o, t = _same_corner(f, origin), _same_corner(f, dest)
        if o is None or t is None:
            continue
        rides = f.rides(o, t, ws, we, routes)
        if rides:
            r = bus.ride_to_dict(f, rides[0])
            r["date"] = rides[0].depart_dt.date().isoformat()
            r["weekday"] = WEEKDAYS[rides[0].depart_dt.weekday()].capitalize()
            r["summary"] = f"{r['weekday']} {r['date']}: {r['summary']}"
            return r
    return None


def _other_buses(feed, origin, dest, rides, ws: datetime, we: datetime, routes) -> dict:
    """The buses leaving origin in the window that don't go to dest, by route and direction,
    so the agent knows whether another destination (or none) would find more."""
    taken = {(r.trip, r.board) for r in rides}
    counts: dict[tuple[str, str], int] = {}
    for _, ti, p in feed.departures(origin, ws, we, routes):
        if (ti, p) not in taken:
            key = (feed.trips[ti].route_id, feed.toward(ti))
            counts[key] = counts.get(key, 0) + 1
    scope = (", ".join(feed.route_label(r) for r in sorted(routes)) + " ") if routes else ""
    total = sum(counts.values())
    if not total:
        if rides:
            text = f"Every {scope}bus leaving {origin.name} in this window is listed in trips"
        else:
            text = f"No {scope}bus leaves {origin.name} in this window, in any direction"
        return {"count": 0, "summary": text + ": a different destination, or none, would show no more times."}
    by_route = [
        {"route_label": feed.route_label(r), "toward": toward, "buses": n}
        for (r, toward), n in sorted(counts.items(), key=lambda kv: (
            bus._route_order(feed.routes.get(kv[0][0], {}).get("route_short_name") or kv[0][0]), kv[0][1]))
    ]
    listed = "; ".join(f"{b['route_label']} toward {b['toward']}: {b['buses']}" for b in by_route)
    return {"count": total, "by_route": by_route, "summary": (
        f"{total} other {scope}buses leave {origin.name} in this window but don't reach {dest.name} "
        f"({listed}). Leave out to_stop to list them."
    )}


def _bus_departure_dict(feed, ti: int, p: int, sched: datetime, query_date: date | None = None) -> dict:
    trip = feed.trips[ti]
    stop_index = feed.st_stop[p]
    d = {
        "route": feed.routes.get(trip.route_id, {}).get("route_short_name") or trip.route_id,
        "route_label": feed.route_label(trip.route_id),
        "toward": feed.toward(ti),
        "board_stop": feed.stop_name(stop_index),
        "board_stop_id": feed.stop_rows[stop_index]["stop_id"],
        "scheduled": fmt_time_on(sched, query_date),
    }
    where = feed.where(stop_index)
    if where:
        d["board_stop_where"] = where
    return d


def _bus_stop_schedule(feed, corner, day: date, ws: datetime, we: datetime, routes, max_results: int) -> dict:
    """bus_schedule without a destination: every bus leaving corner in the window."""
    result: dict = {
        "from": corner.name,
        "routes": feed.routes_label(corner.routes & routes if routes else corner.routes),
        "date": day.isoformat(),
        "weekday": WEEKDAYS[day.weekday()].capitalize(),
        "window": _fmt_window(ws, we),
    }
    vs, ve = feed.feed_range()
    if vs and ve and not (vs <= day <= ve):
        result["warning"] = (
            f"{day.isoformat()} is outside the published schedule ({vs.isoformat()} to "
            f"{ve.isoformat()}); results may be empty or inaccurate."
        )
    deps = feed.departures(corner, ws, we, routes)
    by_route: dict[tuple[str, str], list[datetime]] = {}
    out = []
    for sched, ti, p in deps:
        d = _bus_departure_dict(feed, ti, p, sched, day)
        by_route.setdefault((feed.trips[ti].route_id, d["toward"]), []).append(sched)
        out.append({"summary": f"{d['route_label']} toward {d['toward']} leaves at {d['scheduled']}.", **d})
    result["departures"] = out[:max_results]
    if len(out) > max_results:
        result["more_available"] = len(out) - max_results
    wanted = corner.routes & routes if routes else corner.routes
    summary = []
    for (r, toward), times in sorted(by_route.items(), key=lambda kv: (bus._route_order(feed.routes.get(kv[0][0], {}).get("route_short_name") or kv[0][0]), kv[0][1])):
        summary.append({"route_label": feed.route_label(r), "toward": toward, "buses": len(times),
                        "first": fmt_time_on(times[0], day), "last": fmt_time_on(times[-1], day)})
    idle = wanted - {r for r, _ in by_route}
    for r in sorted(idle, key=lambda r: bus._route_order(feed.routes.get(r, {}).get("route_short_name") or r)):
        summary.append({"route_label": feed.route_label(r), "buses": 0})
    result["by_route"] = summary
    if idle:
        names = ", ".join(feed.route_label(r) for r in sorted(idle))
        result["note"] = (
            f"No {names} buses leave {corner.name} in this window, in any direction: this lists "
            "every scheduled bus from the stop, whatever its destination. later_service gives "
            "each route's next bus here and the days it runs here."
        )
        result["later_service"] = _bus_service_ahead(feed, corner, idle, we)
        result.update(_bus_alerts(feed, idle))
    result["schedule_source"] = feed.summary()
    return result


@mcp.tool(annotations=READ_ONLY)
async def bus_departures(stop: str, route: str | None = None, count: int = 10) -> dict:
    """Next buses from a SEPTA bus stop (a corner), with live delays.

    stop: cross streets in either order, or the stop number on the sign. route: only this
    route ("42", "K"); also picks the right stop when a name is ambiguous. Each departure
    names the stop it leaves from (board_stop, and board_stop_where: which corner) and its
    direction (toward). status is live where SEPTA has the bus ("3 min late"), else "scheduled".
    """
    try:
        feed = _bus_feed()
        routes = _bus_routes(feed, route)
        corner = feed.resolve_stop(stop, routes)
    except (StationNotFound, AmbiguousStation) as e:  # before ValueError: they're ValueErrors
        return _station_error(e)
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}

    current = now()
    # From a while back: a bus that was due 20 minutes ago may be running 25 late.
    deps = feed.departures(corner, current - timedelta(minutes=45), current + timedelta(hours=6), routes)
    result: dict = {
        "stop": corner.name,
        "routes": feed.routes_label(corner.routes & routes if routes else corner.routes),
        "as_of": fmt_time(current),
    }
    vehicles: dict[str, dict] = {}
    if deps:
        try:
            for vs in (await anyio.to_thread.run_sync(realtime.transit_view_all)).values():
                vehicles.update({str(v["trip"]): v for v in vs if v["trip"]})
        except realtime.SeptaAPIError as e:
            result["live_error"] = str(e)

    out = []
    for sched, ti, p in deps:
        trip = feed.trips[ti]
        v = vehicles.get(trip.trip_id)
        if v and _already_passed(v, feed.st_seq[p]):
            continue
        late = v["minutes_late"] if v else None
        expected = sched + timedelta(minutes=late) if late is not None else sched
        if expected < current - timedelta(minutes=1):
            continue
        d = _bus_departure_dict(feed, ti, p, sched)
        if v:
            d["status"] = realtime.late_status(late) or "running, no delay estimate"
            if late:
                d["expected"] = fmt_time(expected)
            d["vehicle"] = v["vehicle"]
        else:
            d["status"] = "scheduled"
        summary = f"{d['route_label']} toward {d['toward']} leaves at {d['scheduled']}"
        if "expected" in d:
            summary += f", expected {d['expected']}"
        out.append((expected, {"summary": f"{summary} ({d['status']}).", **d}))
        if len(out) >= count * 3:  # enough to sort by expected time
            break
    out.sort(key=lambda x: x[0])
    result["departures"] = [d for _, d in out[:count]]
    if not result["departures"]:
        wanted = corner.routes & routes if routes else corner.routes
        result["note"] = (
            "No buses from this stop in the next six hours. later_service gives each route's "
            "next scheduled bus here and the days it runs here."
        )
        result["later_service"] = await anyio.to_thread.run_sync(
            _bus_service_ahead, feed, corner, wanted, current + timedelta(hours=6)
        )
        result.update(await anyio.to_thread.run_sync(_bus_alerts, feed, routes or corner.routes))
    vs, ve = feed.feed_range()
    if vs and ve and not (vs <= current.date() <= ve):
        result["warning"] = f"Today is outside the published bus schedule ({vs.isoformat()} to {ve.isoformat()})."
    return result


@mcp.tool(annotations=READ_ONLY)
async def bus_vehicles(route: str) -> dict:
    """Where the buses on a SEPTA route are right now: next stop, direction, and how late.
    route: e.g. "42", "K", "59"."""
    try:
        feed = _bus_feed()
        (route_id,) = feed.resolve_routes(route)
    except (ValueError, FeedUnavailable) as e:
        return {"error": str(e)}
    try:
        vehicles = await anyio.to_thread.run_sync(realtime.transit_view, route_id)
    except realtime.SeptaAPIError as e:
        return {"route": route_id, "error": str(e)}
    out = []
    for v in vehicles:
        d = _vehicle(None, v)
        if not d["next_stop"] and v["next_stop_id"]:
            i = feed.stop_index.get(str(v["next_stop_id"]))
            d["next_stop"] = feed.stop_name(i) if i is not None else None
        out.append(d)
    return {"route": feed.route_label(route_id), "as_of": fmt_time(now()), "vehicles": out}


# ---------------------------------------------------------------------------
# Finding stops by place: landmarks, addresses, streets, coordinates, areas
# ---------------------------------------------------------------------------

Mode = Literal["regional_rail", "metro", "bus"]
_index_cache: tuple[tuple, places.StopIndex] | None = None
_STOP_ID_NOTE = (
    "A stop's stop_id works as the stop in its mode's tools: train_schedule/next_trains/"
    "station_departures for regional_rail, metro_schedule/metro_departures for metro, "
    "bus_schedule/bus_departures for bus."
)


def _stop_index() -> places.StopIndex:
    """All modes' stops in one index, rebuilt when a feed is replaced."""
    global _index_cache
    current = []
    for kind in ("rail", "metro", "bus"):
        try:
            current.append(feeds.get(kind=kind))
        except FeedUnavailable:
            current.append(None)
    key = tuple(id(f) for f in current)
    if _index_cache is None or _index_cache[0] != key:
        _index_cache = (key, places.StopIndex(*current))
    return _index_cache[1]


async def _geocode(query: str, outline: bool = False) -> list:
    return await anyio.to_thread.run_sync(lambda: geocode.search(query, outline=outline))


async def _anchor(place: str | None, lat: float | None, lon: float | None, result: dict) -> tuple[float, float] | None:
    """The point to search around: lat/lon, or the best match for place (recorded in
    result, with the other matches). Raises GeocoderError or ValueError."""
    if lat is not None and lon is not None:
        return lat, lon
    if not place:
        return None
    found = await _geocode(place)
    if not found:
        raise ValueError(
            f"No place in SEPTA's region matches '{place}'. Try a more specific name, an address, "
            "or coordinates."
        )
    result["place"] = found[0].to_dict()
    if len(found) > 1:
        result["other_places"] = [p.to_dict()["name"] + f" ({p.kind})" for p in found[1:]]
    result["attribution"] = geocode.ATTRIBUTION
    return found[0].lat, found[0].lon


@mcp.tool(annotations=READ_ONLY)
async def find_place(query: str) -> dict:
    """Find a landmark, address, neighborhood or town in SEPTA's region: "Reading Terminal
    Market", "1500 Market St", "Fishtown", "Media", "Penn Presbyterian". Returns matches
    with coordinates (is_area for neighborhoods and towns), plus any SEPTA stops named like
    the query (Temple University station for "Temple").

    Then find the stops that serve it with stops_near (lat/lon), stops_on_street, or
    transit_in_area for a neighborhood or town.
    """
    index = await anyio.to_thread.run_sync(_stop_index)
    result: dict = {"query": query}
    try:
        found = await _geocode(query)
        result["places"] = [p.to_dict() for p in found]
        if found:
            result["attribution"] = geocode.ATTRIBUTION
    except geocode.GeocoderError as e:
        result["places_error"] = f"{e} Stops can still be found by name, street or coordinates."
    named = index.named(query)
    if named:
        result["stops_named_like_it"] = [s.to_dict() for s in named]
        result["note"] = _STOP_ID_NOTE
    if not result.get("places") and not named:
        result["note"] = "Nothing found. Try a more specific name, an address, a street, or coordinates."
    return result


@mcp.tool(annotations=READ_ONLY)
async def stops_near(
    lat: float | None = None,
    lon: float | None = None,
    place: str | None = None,
    radius_m: int = 400,
    modes: list[Mode] | None = None,
    limit: int = 12,
) -> dict:
    """Stops within walking distance of a point, every mode, nearest first, with walking
    minutes.

    Give lat/lon, or place (a landmark or address, looked up as in find_place; check the
    place it matched). radius_m: how far to look (default 400 m, about a 6-minute walk).
    modes: only these ("regional_rail", "metro", "bus").

    Also lists each bus route nearby with its closest stop, and the nearest Regional Rail
    station and Metro station even when they're beyond radius_m.
    """
    result: dict = {}
    try:
        point = await _anchor(place, lat, lon, result)
    except (geocode.GeocoderError, ValueError) as e:
        return {"error": str(e)}
    if point is None:
        return {"error": "Give lat and lon, or a place."}
    lat, lon = point
    radius = max(50, min(radius_m, 3000))
    index = await anyio.to_thread.run_sync(_stop_index)
    near = index.near(lat, lon, radius, modes)
    result.update({"lat": lat, "lon": lon, "radius_m": radius})
    result["stops"] = [s.to_dict(m) for m, s in near[:limit]]
    if len(near) > limit:
        result["more_nearby"] = len(near) - limit
    routes: dict[str, dict] = {}
    for m, s in near:
        if s.mode == "bus":
            for r in s.lines:
                routes.setdefault(r, {"route": r, "nearest_stop": s.name, "stop_id": s.stop_id,
                                      "distance_m": round(m), "walk_min": places.walk_minutes(m)})
    if routes:
        result["bus_routes"] = list(routes.values())
    for mode in ("regional_rail", "metro"):
        if (not modes or mode in modes) and not any(s.mode == mode for _, s in near):
            hit = index.nearest(lat, lon, mode)
            if hit and hit[0] <= 15_000:
                result[f"nearest_{mode}"] = hit[1].to_dict(hit[0])
    result["note"] = _STOP_ID_NOTE
    return result


@mcp.tool(annotations=READ_ONLY)
async def stops_on_street(
    street: str,
    place: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_m: int = 1500,
    modes: list[Mode] | None = None,
    limit: int = 40,
) -> dict:
    """Bus and trolley stops along a street, in order, by cross street: "Lancaster Av",
    "Germantown Avenue", "Main St".

    The same street name often exists in several towns, or a street has gaps; each such
    stretch is listed separately, longest first. To pick one, give place (a landmark,
    address or town) or lat/lon, and only stops within radius_m of it are listed.
    """
    result: dict = {"street": street}
    try:
        point = await _anchor(place, lat, lon, result)
    except (geocode.GeocoderError, ValueError) as e:
        return {"error": str(e)}
    index = await anyio.to_thread.run_sync(_stop_index)
    matched, stretches = index.on_street(street, modes)
    if point:
        plat, plon = point
        stretches = [[s for s in st if places.meters(plat, plon, s.lat, s.lon) <= radius_m] for st in stretches]
        stretches = [st for st in stretches if st]
        stretches.sort(key=lambda st: min(places.meters(plat, plon, s.lat, s.lon) for s in st))
    if not stretches:
        result["stretches"] = []
        result["note"] = (
            f"No stops on '{street}'{' near there' if point else ''}. Stop names abbreviate street "
            "types (St, Av, Rd, Blvd, Pk); a station name can be found with find_place instead."
        )
        return result
    core = places.street_core(matched)

    def cross(s: places.Located) -> str:
        others = [v for k, v in s.streets.items() if k != matched and places.street_core(k) != core]
        return " & ".join(sorted(others)) or s.name

    out = []
    for st in stretches[:5]:
        lines = sorted({line for s in st for line in s.lines}, key=lambda r: (len(r), r))
        entry = {
            "from": cross(st[0]),
            "to": cross(st[-1]),
            "runs": places.direction(st),
            "stop_count": len(st),
            "lines": lines,
            "stops": [{"cross_street": cross(s), **s.to_dict()} for s in st[:limit]],
        }
        if len(st) > limit:
            entry["stops_not_listed"] = len(st) - limit
        out.append(entry)
    result["stretches"] = out
    if len(stretches) > 5:
        result["other_stretches"] = len(stretches) - 5
    result["note"] = _STOP_ID_NOTE
    return result


@mcp.tool(annotations=READ_ONLY)
async def transit_in_area(place: str, modes: list[Mode] | None = None) -> dict:
    """What serves a neighborhood or town ("Fishtown", "Manayunk", "Media", "Ardmore"):
    the Regional Rail and Metro stations in it, and each bus route with how many of its
    stops are there. Uses the area's outline when the map has one; otherwise its bounding
    box, or a radius around its center (said in boundary).
    """
    try:
        found = await _geocode(place, outline=True)
    except geocode.GeocoderError as e:
        return {"error": str(e)}
    if not found:
        return {"error": f"No place in SEPTA's region matches '{place}'."}
    p = next((x for x in found if x.is_area), found[0])
    result: dict = {"place": p.to_dict()}
    others = [x for x in found if x is not p]
    if others:
        result["other_places"] = [x.to_dict()["name"] + f" ({x.kind})" for x in others]
    result["attribution"] = geocode.ATTRIBUTION

    if p.geometry:
        result["boundary"] = "its outline"
        geometry = p.geometry
        s_, n_, w_, e_ = p.bbox or (-90, 90, -180, 180)

        def test(lat, lon):
            return s_ <= lat <= n_ and w_ <= lon <= e_ and geocode.contains(geometry, lat, lon)
    elif p.bbox and places.meters(p.bbox[0], p.bbox[2], p.bbox[1], p.bbox[3]) >= 300:
        result["boundary"] = "its bounding box"
        s_, n_, w_, e_ = p.bbox

        def test(lat, lon):
            return s_ <= lat <= n_ and w_ <= lon <= e_
    else:
        radius = _AREA_RADIUS.get(p.kind, 800)
        result["boundary"] = f"{radius} m around its center (the map has no outline for it)"

        def test(lat, lon):
            return places.meters(p.lat, p.lon, lat, lon) <= radius

    index = await anyio.to_thread.run_sync(_stop_index)
    inside = index.inside(test, modes)
    # A station named for the place but just over its line (Media station is outside Media
    # borough) is still what a rider means by it.
    named = [s for s in index.named(p.name, [m for m in ("regional_rail", "metro") if not modes or m in modes])
             if s not in inside and places.meters(p.lat, p.lon, s.lat, s.lon) <= 2000]
    rail = [s.to_dict() for s in inside if s.mode == "regional_rail"]
    rail += [{**s.to_dict(), "just_outside": True} for s in named if s.mode == "regional_rail"]
    metro_stops = [s for s in inside if s.mode == "metro"]
    bus_counts: dict[str, int] = defaultdict(int)
    for s in inside:
        if s.mode == "bus":
            for r in s.lines:
                bus_counts[r] += 1
    if not modes or "regional_rail" in modes:
        result["regional_rail_stations"] = rail
    if not modes or "metro" in modes:
        # Subway and NHSL stations by name; trolley stops, counted by line, unless few.
        def trolley_only(s):
            return all(metro.line_info(line).mode == "trolley" for line in s.lines)

        result["metro_stations"] = [s.to_dict() for s in metro_stops if not trolley_only(s)]
        result["metro_stations"] += [{**s.to_dict(), "just_outside": True} for s in named
                                     if s.mode == "metro" and not trolley_only(s)]
        trolley_stops = [s for s in metro_stops if trolley_only(s)]
        trolley: dict[str, int] = defaultdict(int)
        for s in trolley_stops:
            for line in s.lines:
                trolley[line] += 1
        if trolley:
            result["trolley_lines"] = [{"line": k, "stops_in_area": v} for k, v in sorted(trolley.items())]
            if len(trolley_stops) <= 12:
                result["trolley_stops"] = [s.to_dict() for s in trolley_stops]
    if not modes or "bus" in modes:
        result["bus_routes"] = [
            {"route": r, "stops_in_area": n} for r, n in sorted(bus_counts.items(), key=lambda x: (-x[1], len(x[0]), x[0]))
        ]
    if named:
        result["just_outside"] = "Stations marked just_outside are named for it but are just beyond its boundary."
    if not inside:
        result["note"] = "No stops inside. Try stops_near with its coordinates and a bigger radius."
    else:
        result["note"] = "For particular stops, use stops_near or stops_on_street. " + _STOP_ID_NOTE
    return result


# Radius for an area the map gives only as a point, by kind.
_AREA_RADIUS = {"neighbourhood": 700, "quarter": 700, "suburb": 1200, "city_district": 1500,
                "hamlet": 1000, "village": 1500, "town": 2000}


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    p = argparse.ArgumentParser(description="SEPTA Regional Rail, Metro and bus MCP server")
    p.add_argument("--transport", choices=["stdio", "http"], default=os.environ.get("MCP_TRANSPORT", "stdio"))
    p.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    p.add_argument(
        "--refresh-feeds",
        action="store_true",
        help="Download SEPTA's newest timetables into the cache and exit (for a scheduled job)",
    )
    args = p.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

    if args.refresh_feeds:
        feeds.refresh()
        for kind in FEED_NAMES:
            try:
                log.info("SEPTA %s schedule: %s", kind, feeds.get(kind=kind).summary()["feed_version"])
            except FeedUnavailable as e:
                log.warning("%s", e)
        return

    # SEPTA's alerts API takes ~15 s to answer, so start on it while the timetables load.
    realtime.warm_alerts()
    # Load (and if needed download) the timetable up front so the first question is fast.
    log.info("Loaded SEPTA rail schedule: %s", feeds.get().summary())
    for kind in ("metro", "bus"):
        try:
            log.info("Loaded SEPTA %s schedule: %s", kind, feeds.get(kind=kind).summary()["feed_version"])
        except FeedUnavailable as e:
            log.warning("%s The %s tools will report it.", e, kind)

    if args.transport == "stdio":
        anyio.run(mcp.run_stdio_async)
    else:
        anyio.run(
            lambda: mcp.run_streamable_http_async(
                host=args.host, port=args.port, streamable_http_path="/mcp", stateless_http=True
            )
        )


if __name__ == "__main__":
    main()
