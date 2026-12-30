"""The events of a day: what was special, when, and which clips and photos show it.

events_scan.py lets a local model describe a shot about every two minutes. Everything else
is decided here, from those notes, the GPS track, the hour and gravel.json: find() makes the
list, reserve() picks the clips of it that a film has to have. events.json holds the list; an
event the user removed stays in it as such, so that it does not come back."""
import json
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from gps_index import _bearing, _haversine_m

FILE = "events.json"
FAILED = "! Events of the day:"     # begins the line that says there is no new list
FIRST_NUMBER = 801          # of the clips cut for events, after those of gravel.py

# How much a kind of event matters; within a line the first ones win a tie
WEIGHT = {**dict.fromkeys(("pass", "summit", "viewpoint", "hairpins"), 3),
          **dict.fromkeys(("ferry", "bridge", "tunnel"), 2),
          **dict.fromkeys(("gravel", "water crossing", "animals", "storm", "snow", "sunset", "waterfall",
                           "landmark", "people", "food", "lodging"), 1)}
KINDS = tuple(WEIGHT)
# Circumstances rather than things: part of whatever else happened at that time
_SETTINGS = {"viewpoint", "snow", "sunset", "people", "food", "lodging", "gravel"}
_HIGH = {"pass", "summit"}
_OF_CLIMB = _HIGH | {"viewpoint", "hairpins", "gravel", "snow", "landmark", "people"}      # seen from up there

MOST = 8                    # events on the list
TRIED = 14                  # best ones that get a second look
OF_A_KIND = 2
HIGH = 600.0                # metres of climb, and
MANY_BENDS = 8              # bends in a row: an event in full, less counts for less
UNNAMED = 0.5               # a high point the map has no name for
GAP_SEC = 12 * 60           # the same thing seen again within this time is one event
CONFIRM_SEC = 10 * 60       # as close are the shots that confirm each other
CONFIRM = {"pass": 3, "summit": 3, "hairpins": 2, "sunset": 2, "gravel": 2}   # shots needed without GPS or a measure
RARE = 3                    # of 5: then a single shot is enough for a second look
PASS_TUNNEL_SEC = 10 * 60   # from the top: a tunnel of the pass

DARK, DAYLIGHT = 22.0, 70.0         # mean brightness of a shot, 0-255
TUNNEL_SEC = 15 * 60                # dark, with daylight this close: a tunnel
NIGHT_DEG = -10.0                   # sun this low everywhere in Europe: no daylight
SUNSET_DEG = (-8.0, 6.0)            # height of the sun
MIDDLE = (45.0, 15.0)               # of Europe, where there is no GPS
FAR_NORTH = (62.0, 10.0)

_ERRAND = re.compile(r"petrol|gas(oline)? station|gas pump|fuel|\bwash(ed|ing)?\b|charging|toll (booth|plaza|station|gate)", re.I)
_CHARACTER = re.compile(
    r"church|cathedral|chapel|monaster|mosque|minaret|temple|harbou?r|\bport\b|marina|lighthouse|castle|fortress|"
    r"fortification|ruins?\b|monument|statue|\bsquare\b|plaza|clock tower|bell tower|old town|historic|city wall", re.I)
_FAR_SNOW = re.compile(r"snow[- ]?(capped|covered|topped|dusted|streaked|patched)?( \w+)? (peaks?|mountains?|summits?|ridges?|tops?)", re.I)
_GREAT_BRIDGE = re.compile(r"cable|suspension|pylon|\barch|truss", re.I)

# What a clip has to show, for the second look
SHOWN = {
    "pass": "the top of a mountain pass: its sign, the hut or car park there, or a wide view of mountains from high up",
    "summit": "the top of a mountain: a wide view down from it, or the building or mast that stands on it",
    "viewpoint": "a wide open view over the sea, a lake, a valley or mountains, with nothing large in front of it",
    "hairpins": "a road that turns back on itself by about 180 degrees: the bend being ridden, or a serpentine on the slope",
    "ferry": "a ferry: its deck, ramp or cabin, or the ship itself at a quay",
    "bridge": "a large bridge as a structure: pylons, cables, arches or a long deck over water or a valley. "
              "A road bridge over a motorway, a railing alone or plain road does not count",
    "tunnel": "the inside of a tunnel, or its entrance right ahead",
    "gravel": "an unpaved road of dirt or loose stones under the wheels. Old pale asphalt does not count",
    "water crossing": "riding through water",
    "animals": "live animals near enough to be recognised",
    "storm": "storm clouds, lightning or heavy rain",
    "snow": "snow lying close by, beside the road",
    "sunset": "a colourful evening sky, or the sun at the horizon",
    "waterfall": "a waterfall",
    "landmark": "the building, monument, harbour or square itself, whole or nearly whole, not only a wall or a corner of it",
    "people": "people close by at a stop",
    "food": "a meal or drinks on a table",
    "lodging": "the hotel, house or campsite",
}

# What passes between two samples: SigLIP2 looks for it in the frames of every clip and the
# model is shown the likeliest ones. Only things of a clear shape can be found this way.
HINTS = {
    "bridge": ("a photo of a large suspension or cable-stayed bridge, seen from the road on it",
               "crossing a big bridge with tall pylons and cables", "a stone arch bridge"),
    "ferry": ("a motorcycle on the deck of a ferry", "a ferry ship at a quay with cars waiting to board"),
    "landmark": ("a church with a bell tower on a town square", "a castle or an old fortress",
                 "a harbour with boats and ships", "a monument or a famous historic building", "a lighthouse"),
    "animals": ("sheep, goats or cows on the road", "a horse or a dog near the road"),
    "water crossing": ("riding a motorcycle through a stream or deep water",),
    "waterfall": ("a large waterfall",),
}
PLAIN = ("a motorcycle ride on an asphalt road", "a road through a forest", "a road through green hills",
         "a mountain road with a rock wall", "a motorway with cars", "a street with ordinary houses",
         "the handlebars of a motorcycle", "a tunnel", "a dirt road", "a parking lot",
         "a road along the sea or a lake", "a motorcyclist seen from behind")
HINT_TEXTS = "event_texts.npz"


# ── the sun ──────────────────────────────────────────────────────────────────

def sun_height(epoch: float, lat: float, lon: float) -> float:
    """Degrees above the horizon, good to about half a degree."""
    day = epoch / 86400 - 10957.5                                   # from 2000-01-01 12:00 UTC
    g = math.radians(357.529 + 0.98560028 * day)
    along = math.radians(280.459 + 0.98564736 * day + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    tilt = math.radians(23.439)
    down = math.asin(math.sin(tilt) * math.sin(along))
    right = math.atan2(math.cos(tilt) * math.sin(along), math.cos(along))
    turn = math.radians((18.697374558 + 24.06570982441908 * day) * 15 + lon) - right
    lat = math.radians(lat)
    return math.degrees(math.asin(math.sin(lat) * math.sin(down) + math.cos(lat) * math.cos(down) * math.cos(turn)))


def evening_sun(epoch: float, where: tuple | None) -> bool:
    """Whether the sun is about to set or has just set."""
    lat, lon = where or MIDDLE
    now, later = sun_height(epoch, lat, lon), sun_height(epoch + 600, lat, lon)
    return later < now and SUNSET_DEG[0] <= now <= SUNSET_DEG[1]


def wrong_hour(light: float, epoch: float) -> bool:
    """Daylight in the picture in the middle of the night: the clock was wrong, or the file was copied."""
    return light > DAYLIGHT and max(sun_height(epoch, *MIDDLE), sun_height(epoch, *FAR_NORTH)) < NIGHT_DEG


# ── the GPS track ────────────────────────────────────────────────────────────

def track_points(index: dict[str, dict]) -> list[dict]:
    points = {p["ts"]: p for g in index.values() for p in g["track"] if p.get("alt", -999) > -50}
    return [points[t] for t in sorted(points)]


def high_points(points: list[dict], prominence: float = 150.0) -> list[dict]:
    """{"at", "from", "to", "alt", "climbed", "lat", "lon"} of every top of the road with as much
    of a way down on both sides; from-to is the time spent close to its height."""
    tops, low, top = [], math.inf, None
    for p in points:
        if top is None:
            low = min(low, p["alt"])
            if p["alt"] - low >= prominence:
                top = p
        elif p["alt"] > top["alt"]:
            top = p
        elif top["alt"] - p["alt"] >= prominence:
            tops.append((top, top["alt"] - low))
            top, low = None, p["alt"]
    found = []
    for top, climbed in tops:
        i = a = b = points.index(top)
        while a and points[a - 1]["alt"] > top["alt"] - 40 and top["ts"] - points[a - 1]["ts"] < 1800:
            a -= 1
        while b < len(points) - 1 and points[b + 1]["alt"] > top["alt"] - 40 and points[b + 1]["ts"] - top["ts"] < 1800:
            b += 1
        found.append({"at": top["ts"], "from": points[a]["ts"], "to": points[b]["ts"], "climbed": climbed, **{k: points[i][k] for k in ("alt", "lat", "lon")}})
    return found


def hairpins(points: list[dict], least: int = 3) -> list[list[float]]:
    """Times of the bends of every serpentine: 140 degrees or more within 120 m of road, at
    least so many of them with no more than 4 minutes between."""
    path = points[:1]
    for p in points[1:]:
        if _haversine_m(path[-1]["lat"], path[-1]["lon"], p["lat"], p["lon"]) >= 12:
            path.append(p)
    legs = [(a["ts"], _haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]), _bearing(a["lat"], a["lon"], b["lat"], b["lon"]))
            for a, b in zip(path, path[1:]) if b["ts"] - a["ts"] < 20]
    turns = [(b[2] - a[2] + 180) % 360 - 180 for a, b in zip(legs, legs[1:])]
    bends, i = [], 0
    while i < len(turns):
        turned, far, j = 0.0, 0.0, i
        while j < len(turns) and far < 120 and abs(turned) < 140:
            turned += turns[j]
            far += legs[j + 1][1]
            j += 1
        if abs(turned) >= 140 and abs(turns[i]) > 8 and legs[j][0] - legs[i][0] < 40:
            bends.append(legs[(i + j) // 2][0])
            i = j + 1
        else:
            i += 1
    groups: list[list[float]] = []
    for t in bends:
        if groups and t - groups[-1][-1] < 240:
            groups[-1].append(t)
        else:
            groups.append([t])
    return [g for g in groups if len(g) >= least]


def name_of(top: dict, places: list[tuple]) -> tuple[str, str]:
    """(kind, name) of a high point: the nearest pass, or else the nearest mountain."""
    near = [(_haversine_m(top["lat"], top["lon"], lat, lon), kind, name) for lat, lon, kind, name in places
            if abs(lat - top["lat"]) < 0.02 and abs(lon - top["lon"]) < 0.04]
    for kind, metres in (("pass", 1200), ("summit", 1200)):
        if there := [n for n in near if n[1] == kind and n[0] <= metres]:
            return kind, min(there)[2]
    return "pass", ""


# ── what each shot is evidence of ────────────────────────────────────────────

def mark(shots: list[dict], gravel_at=lambda s: None, where=lambda t: None) -> None:
    """
    Sets "kinds" of every shot: what it may be evidence of after the model's usual mistakes
    are taken out. shots, in time order: "epoch", "light", "road", "events", "view",
    "description", "unique", "extra" = a phone clip or photo, not one of the even samples.
    gravel_at(shot): whether its road was measured as gravel, None = not measured.
    where(epoch): (lat, lon) or None.
    """
    for s in shots:
        near = [o for o in shots if abs(o["epoch"] - s["epoch"]) < TUNNEL_SEC and not o.get("extra")]
        kinds = (set(s["events"]) | {s["road"]} | {s["view"]}) & {*KINDS, "town"}
        if wrong_hour(s["light"], s["epoch"]) or _ERRAND.search(s["description"]):
            s["kinds"] = set()
            continue
        if s["light"] < DARK and not s.get("extra") and any(o["light"] > DAYLIGHT for o in near):
            kinds = {"tunnel"}
        if "town" in kinds and _CHARACTER.search(s["description"]):
            kinds.add("landmark")
        kinds.discard("town")
        if "snow" in kinds and "snow" not in _FAR_SNOW.sub("", s["description"]).lower():
            kinds.discard("snow")
        if s["road"] not in ("parking", "none"):        # others at the lights or on the road are no company
            kinds.discard("people")
        if "bridge" not in s["description"].lower():    # a causeway, a railing, a quay
            kinds.discard("bridge")
        motorway = s["road"] == "motorway" or sum(o["road"] == "motorway" for o in near) > len(near) / 2
        if motorway:
            kinds.discard("tunnel")
            if not _GREAT_BRIDGE.search(s["description"]):
                kinds.discard("bridge")
        if "sunset" in kinds and not evening_sun(s["epoch"], where(s["epoch"])):
            kinds.discard("sunset")
        measured = gravel_at(s)
        s["measured"] = measured is not None
        if measured is False or (measured is None and s.get("extra")):
            kinds.discard("gravel")
        s["kinds"] = kinds


# ── the list ─────────────────────────────────────────────────────────────────

def find(shots: list[dict], climb: dict | None = None, points: list[dict] = (), places: list[tuple] = ()) -> list[dict]:
    """
    Events, the most important first: {"kinds", "from", "to", "shots", "score", "known_by"},
    with "name" and "alt" of a high point, "climb" for the gravel road up to a summit.
    shots: after mark(). climb: {"start", "end"} of that ride. points: track_points().
    """
    even = [s for s in shots if not s.get("extra")] or shots
    if not even:
        return []
    # By how often it happened; by how much of the day it took only where that is all there is to count
    often = lambda k, runs: sum(k in s["kinds"] for s in even) if k in _SETTINGS else runs
    events: list[dict] = []

    def inside(a: float, b: float, room: float = 0.0) -> list[dict]:
        return [s for s in shots if a - room <= s["epoch"] <= b + room]

    def known(kind: str, a: float, b: float, by: str, share: float, **more) -> None:
        own = inside(a, b, 60)
        for s in own:
            s["kinds"] = s["kinds"] - _HIGH - {"viewpoint", "gravel" if "climb" in more else ""}
        events.append({"kinds": [kind], "from": a, "to": b, "shots": own, "known_by": [by],
                       "score": WEIGHT[kind] * share, **more})

    if climb:
        for s in shots:         # on the way there and back; a phone's clock is minutes off as well
            if climb["start"] - GAP_SEC <= s["epoch"] <= climb["end"] + GAP_SEC:
                s["kinds"] -= _OF_CLIMB
        known("summit", climb["start"], climb["end"], "gravel", 1.0, climb=True)
        events[-1]["kinds"] = ["gravel", "summit"]
    covered = lambda t: bool(points) and points[0]["ts"] <= t <= points[-1]["ts"]
    for s in shots:
        if covered(s["epoch"]):         # height is known: the model has no say in it
            s["kinds"] = s["kinds"] - {"hairpins"} - (_HIGH if s["view"] != "mountains" else {"pass"})
    for top in high_points(list(points)):
        if climb and climb["start"] <= top["at"] <= climb["end"]:
            events[0] |= {"alt": round(top["alt"]), "name": name_of(top, places)[1]}
            events[0]["known_by"].append("gps")
            continue
        kind, name = name_of(top, places)
        known(kind, top["from"], top["to"], "gps", min(1.0, top["climbed"] / HIGH) * (1.0 if name else UNNAMED),
              alt=round(top["alt"]), name=name, top=top["at"])
    for bends in hairpins(list(points)):
        known("hairpins", bends[0], bends[-1], "gps", min(1.0, len(bends) / MANY_BENDS), bends=len(bends))
    for e in events:
        alike = sum(o["kinds"][0] == e["kinds"][0] for o in events)
        e["score"] *= math.log((len(even) + 1) / min(alike, len(even)))

    # The bends of a pass and its top are one event, named after what matters more
    joined: list[dict] = []
    for e in sorted(events, key=lambda e: -e["score"]):
        for o in joined:
            if not {"climb"} & (o.keys() | e.keys()) and e["from"] <= o["to"] + GAP_SEC and e["to"] >= o["from"] - GAP_SEC and "hairpins" in e["kinds"] + o["kinds"]:
                o |= {"from": min(o["from"], e["from"]), "to": max(o["to"], e["to"]), "kinds": list(dict.fromkeys(o["kinds"] + e["kinds"])),
                      "shots": o["shots"] + [s for s in e["shots"] if not any(s is x for x in o["shots"])]}
                o |= {k: e[k] for k in ("alt", "name") if k in e and k not in o}
                break
        else:
            joined.append(e)
    events = joined
    high = [e for e in events if _HIGH & set(e["kinds"])]

    groups = []
    for kind in KINDS:
        runs: list[list[dict]] = []
        for s in (s for s in shots if kind in s["kinds"]):
            if runs and s["epoch"] - runs[-1][-1]["epoch"] <= GAP_SEC:
                runs[-1].append(s)
            else:
                runs.append([s])
        rare = math.log((len(even) + 1) / max(often(kind, len(runs)), 1))
        for run in runs:
            if _confirmed(kind, run):
                sure = min(1.0, 0.7 + 0.1 * len(run)) * (0.5 + max(s["unique"] for s in run) / 10)
                groups.append({"kinds": [kind], "from": run[0]["epoch"], "to": run[-1]["epoch"], "shots": run,
                               "known_by": ["picture"] + ["hour"] * (kind == "sunset"), "score": WEIGHT[kind] * rare * sure})
    tops = high + [g for g in groups if g["kinds"][0] == "pass"]
    groups = [g for g in groups if g["kinds"] != ["tunnel"] or any(
        g["from"] <= t["to"] + PASS_TUNNEL_SEC and g["to"] >= t["from"] - PASS_TUNNEL_SEC for t in tops)]
    for g in sorted(groups, key=lambda g: -g["score"]):
        kind = g["kinds"][0]
        for e in events:
            both = sum(any(s is x for x in e["shots"]) for s in g["shots"])
            beside = g["from"] <= e["to"] + 60 and g["to"] >= e["from"] - 60
            if beside and (2 * both >= len(g["shots"]) or kind in _SETTINGS or (both and e["kinds"][0] in _SETTINGS)):
                e["kinds"] += [kind] if kind not in e["kinds"] else []
                break
        else:
            events.append(g)
    seen, out = Counter(), []
    for e in sorted(events, key=lambda e: -e["score"]):
        seen[e["kinds"][0]] += 1
        if seen[e["kinds"][0]] <= OF_A_KIND + (e["known_by"][0] == "gps"):
            out.append(e)
    return out[:TRIED]


def _confirmed(kind: str, run: list[dict]) -> bool:
    need = CONFIRM.get(kind, 0)
    if kind == "gravel" and any(s.get("measured") for s in run):
        need = 0
    if need:
        t = [s["epoch"] for s in run]
        return any(b - a <= CONFIRM_SEC for a, b in zip(t, t[need - 1:]))
    return len(run) > 1 or run[0]["unique"] >= RARE + (kind == "people") or run[0]["light"] < DARK


def text_of(event: dict) -> str:
    """The sentence of the shot that says most about it."""
    kind = event["kinds"][0]
    told = [s for s in event["shots"] if kind in s["events"] or kind in (s["road"], s["view"])] or event["shots"]
    return max(told, key=lambda s: s["unique"])["description"] if told else ""


def same_event(a: dict, b: dict) -> bool:
    return bool(set(a["kinds"]) & set(b["kinds"])) and a["from"] <= b["to"] + 60 and b["from"] <= a["to"] + 60


# ── events.json ──────────────────────────────────────────────────────────────

def read(auto_dir: Path) -> dict:
    try:
        data = json.loads((Path(auto_dir) / FILE).read_text())
        return data if isinstance(data.get("events"), list) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def write(auto_dir: Path, data: dict) -> None:
    out = Path(auto_dir) / FILE
    part = out.with_suffix(".tmp")
    part.write_text(json.dumps(data, indent=1))
    part.replace(out)


def set_removed(auto_dir: Path, event_id: str, removed: bool) -> bool:
    data = read(auto_dir)
    event = next((e for e in data.get("events", ()) if e["id"] == event_id), None)
    if event is None:
        return False
    event["removed"] = removed
    write(auto_dir, data)
    return True


# ── the film ─────────────────────────────────────────────────────────────────

SHOTS_OF_BEST = 2           # of each of the MOST_IMPORTANT, one of every other
MOST_IMPORTANT = 2
FILM_SHARE = 1 / 3          # of the film for events, at most
APART_SEC = 15.0            # two shots of one event are different moments


WHY = {                     # an event is not in the film; the keys are translated in Studio
    "unseen": "no clip or photo shows it clearly",
    "photo": "there was no room for its photo",
    "gone": "the clips that show it are banned, too dark or gone",
    "climb": "its clips belong to the gravel climb",
    "place": "the film already has enough shots of this place",
    "room": "no room, more important events come first",
    "story": "the gravel climb could not be told with the clips there are",
    "plan": "left out of the plan",
}


def for_film(auto_dir: Path) -> list[dict]:
    """The events a film has to show, the most important first."""
    return [e for e in read(auto_dir).get("events", ()) if not e.get("removed")]


def link(events: list[dict], clips: list[dict], starts: dict[str, float]) -> None:
    """Sets "shown_by" of every event: {scene: {"shows", "moment"}} of the clips that hold a
    moment where it was seen, moment in seconds of the clip. By place in the recording, since a
    new scan may give a clip another number. starts: {scene: start in its recording}."""
    for e in events:
        e["shown_by"] = {}
        for seen in e["clips"]:
            source, at = seen["at"]
            for c in clips:
                start = starts.get(c["scene"])
                if c["source"] == source and c["way_360"] == seen["view"] and start is not None and start <= at <= start + c["duration"]:
                    known = e["shown_by"].get(c["scene"])
                    if known is None or seen["shows"] > known["shows"] or c["scene"] == seen["scene"]:
                        e["shown_by"][c["scene"]] = {"shows": seen["shows"], "moment": at - start}


def reserve(events: list[dict], clips: list[dict], there: set[str], slots: int, room: dict[str, int],
            value, full) -> tuple[dict[str, float], dict[str, str]]:
    """
    ({scene: moment}, {event id: key of WHY}): the clips a film has to have so that
    every event is seen. events: after link(). clips: that may still be chosen. there: scenes
    and photo paths the film has already. slots: shots events may take, those already there
    included. room: {role: slots a camera has}. value(clip): how good it is; full(clip,
    chosen): whether the film already has enough of its place.
    """
    chosen: list[dict] = []
    moments, why, left, room = {}, {}, slots, dict(room)
    important = [e["id"] for e in events if not e.get("climb")][:MOST_IMPORTANT]
    shots = {e["id"]: sum(x in there for x in [*e["shown_by"], *(p["path"] for p in e["photos"])]) for e in events}
    left -= sum(n for n in shots.values())
    for turn in range(SHOTS_OF_BEST):               # one for everybody first
        for e in events:
            if e.get("climb") or shots[e["id"]] > turn or (turn and e["id"] not in important):
                continue
            mine = sorted((c for c in clips if c["scene"] in e["shown_by"] and c["scene"] not in moments),
                          key=lambda c: (-e["shown_by"][c["scene"]]["shows"], -value(c), c["scene"]))
            if turn:            # only another clear view of it is worth a second shot
                mine = [c for c in mine if e["shown_by"][c["scene"]]["shows"] == 3 and not any(
                    c["time"] is None or o["time"] is None or abs(c["time"] - o["time"]) < APART_SEC for o in chosen if o["scene"] in e["shown_by"])]
            free = [c for c in mine if not full(c, chosen)]
            fits = [c for c in free if room.get(c["role"], 0) > 0]
            if left > 0 and fits:
                c = fits[0]
                chosen.append(c)
                moments[c["scene"]] = e["shown_by"][c["scene"]]["moment"]
                room[c["role"]] -= 1
                left -= 1
                shots[e["id"]] += 1
            elif not turn:
                why[e["id"]] = ("unseen" if not e["clips"] and not e["photos"] else "photo" if not e["clips"] else
                                "gone" if not e["shown_by"] else "climb" if not mine else "place" if not free else "room")
    return moments, why


def is_cut(scene: str) -> bool:
    """Whether a clip was cut for an event."""
    number = scene.rpartition("-clip-")[2]
    return number.isdigit() and int(number) >= FIRST_NUMBER


def label(event: dict) -> str:
    hm = lambda t: datetime.fromtimestamp(t).strftime("%H:%M")
    name = f" {event['name']}" if event.get("name") else ""
    height = f" ({event['alt']} m)" if event.get("alt") else ""
    return f"{hm(event['from'])}-{hm(event['to'])} {' + '.join(event['kinds'][:3])}{name}{height}"
