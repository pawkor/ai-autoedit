"""The gravel road up to a summit: where it is in the day, what to cut there and which
shots tell it as a story.

clip_scan.py (phase "gravel") compares a picture every STEP_SEC of the camera that looks at
the road with the texts below. find() makes the ride up out of it: a stretch of gravel with a
long stop in it, and gravel on both sides of the stop. That stop is the summit. gravel.json
keeps the measures and the answer; insta360_scan.py cuts its clips by it, music_driven.py
closes the film with it."""
import configparser
import csv
import json
from pathlib import Path

import numpy as np

STEP_SEC = 10.0
TEXTS = {
    "gravel": ("a gravel road", "a dirt road", "an unpaved mountain track", "a dusty road with loose stones",
               "riding a motorcycle on a gravel road", "a rocky dirt trail without asphalt"),
    "paved": ("an asphalt road", "a paved road", "a road with painted lane markings",
              "riding a motorcycle on a paved road", "a cracked old asphalt road", "a tarmac mountain road",
              "a parking lot", "a city street"),
    "riding": ("riding a motorcycle, view over the handlebars at the road ahead",
               "first person view of a moving motorcycle on a road",
               "motorcycle handlebars, windshield and mirrors with the road ahead"),
    "off": ("a parked motorcycle seen by a person standing next to it", "hands holding a phone",
            "a person standing next to a motorcycle", "a view of the landscape without a motorcycle",
            "a person walking", "looking down at the ground", "people talking at a parking place",
            "hands holding gloves"),
}

GRAVEL = 4.2                # by how much it looks more like gravel than like asphalt, 0.01 of similarity
STANDS = -3.0               # as much less like riding than on that day as a rule
SMOOTH = 7                  # samples, median
PAVED_GAP_SEC = 60.0        # as long on asphalt does not end the stretch
STOP_SEC = 180.0            # shorter ones are for a photo or the way
RIDE_SEC = 90.0             # on gravel, before and after the summit
STRETCH_MAX_SEC = 2400.0    # of riding; longer is a day on gravel, not a story
DAY_MAX_SEC = 3600.0        # of riding on gravel in the whole day

FILE = "gravel.json"
PART_MOMENTS = {"start": 3, "climb": 3, "arrival": 1, "summit": 2}      # clips of each camera, see parts()
PART_GAP_SEC = 15.0         # between the middles of them
ARRIVAL_SEC = 30.0          # the first of the stop
START_SHARE = 0.4           # of the ride up is its start,
START_MAX_SEC = 180.0       # but not more
FIRST_NUMBER = 501          # of the clips cut for the story, after any that the scans make

SHOTS = (4, 6)              # of the story, fewest and most
SUMMIT_SHOTS = 2            # at most
SHOTS_APART_SEC = 5.0       # from the end of one to the start of the next
SHOT_MORE = 0.03            # of quality is what one more shot is worth
SUMMIT_SEEN_SEC = 60.0      # from this far away
FILM_SHARE = 0.4            # of the film at most
STARRED = 100.0             # worth more than any quality


def measures(pictures: np.ndarray, texts: dict[str, np.ndarray]) -> tuple[list[float], list[float]]:
    """(how much more like gravel than asphalt, how much more like riding than standing about)
    of normalised embeddings, in 0.01 of similarity."""
    like = {name: pictures @ rows.T for name, rows in texts.items()}
    gravel = like["gravel"].mean(1) - like["paved"].mean(1)
    riding = like["riding"].max(1) - like["off"].max(1)
    return ([round(float(v) * 100, 2) for v in x] for x in (gravel, riding))


def _median(values: np.ndarray, n: int) -> np.ndarray:
    padded = np.pad(values, n // 2, "edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(padded, n), 1)


def _runs(flags) -> list[tuple[int, int]]:
    """[first, last] of every run of True."""
    edges = np.flatnonzero(np.diff(np.r_[False, flags, False].astype(int)))
    return [(int(a), int(b) - 1) for a, b in zip(edges[::2], edges[1::2])]


def stands_in(riding: list[float]) -> np.ndarray:
    """bool per sample: off the bike or waiting on it, by the pictures. Someone who sits and
    looks ahead passes for riding; the sensors of a 360 camera know better."""
    r = np.asarray(riding, float)
    return r - np.median(r) < STANDS if len(r) else np.zeros(0, bool)


def standing(work_dir: Path, times: list[float], epochs: dict[str, float]) -> dict[int, bool]:
    """{index of a time: whether the bike stands}, where the sensors of a 360 camera tell."""
    import bike_view
    from cameras import CAMERA_360
    from insta360_scan import discover
    folder, known = work_dir / CAMERA_360, {}
    for pair in discover(folder) if folder.is_dir() else ():
        begun = epochs.get(pair["stem"])
        if pair["lrv"] is None or begun is None or (readings := bike_view.sensors(pair["lrv"])) is None:
            continue
        lasts = len(readings) / bike_view.SENSOR_HZ
        for i, t in enumerate(times):
            if STEP_SEC / 2 <= t - begun <= lasts - STEP_SEC:
                known[i] = not bike_view.moving(readings, t - begun - STEP_SEC / 2, t - begun + STEP_SEC / 2)
    return known


def find(times: list[float], gravel: list[float], stands) -> dict:
    """
    {"from", "start", "stop", "go", "end"}: when the gravel begins, the ride up starts, the
    bike stops at the summit, goes on, and the gravel ends; or {"why": there is none}.
    times: of the samples, any clock, in order; stands: bool of each.
    """
    if len(times) < SMOOTH:
        return {"why": "too little to look at"}
    t = np.asarray(times, float)
    on_gravel = _median(np.asarray(gravel, float), SMOOTH) >= GRAVEL
    stands = _median(np.asarray(stands, float), 3) > 0.5
    lasts = np.minimum(np.diff(t, append=t[-1] + STEP_SEC), STEP_SEC)      # not while the camera was off
    rides = on_gravel & ~stands
    ridden = lambda a, b: float(lasts[a:b][rides[a:b]].sum())
    total = ridden(0, len(t))
    if total < 2 * RIDE_SEC:
        return {"why": f"no gravel road in the day ({total / 60:.0f} min that look like one)"}
    if total > DAY_MAX_SEC:
        return {"why": f"gravel for much of the day ({total / 60:.0f} min)"}

    stretches: list[list[int]] = []
    paved = np.cumsum(np.where(on_gravel | stands, 0.0, lasts))
    for first, last in _runs(rides):
        if stretches and paved[first] - paved[stretches[-1][1]] <= PAVED_GAP_SEC:
            stretches[-1][1] = last
        else:
            stretches.append([first, last])
    best, longest_stop = None, 0.0
    for first, last in stretches:
        if ridden(first, last + 1) > STRETCH_MAX_SEC:
            continue
        start = first
        for a, b in _runs(stands[first:last + 1]):
            a, b = a + first, b + first
            stop = t[b + 1] - t[a]
            if stop < STOP_SEC:
                continue
            if ridden(start, a) < RIDE_SEC:
                start = b + 1                      # a stop before the ride up
            elif ridden(b + 1, last + 1) >= RIDE_SEC and stop > longest_stop:
                longest_stop = stop
                best = {"from": t[first], "start": t[start], "stop": t[a], "go": t[b + 1], "end": t[last] + lasts[last]}
    if best:
        return {k: float(v) for k, v in best.items()}
    return {"why": f"{total / 60:.0f} min of gravel in the day, but no long stop with gravel before and after it"}


# ── gravel.json ──────────────────────────────────────────────────────────────

def clock(work_dir: Path, ffprobe: str = "ffprobe", log=lambda line: None) -> dict[str, float]:
    """gps_index.recording_times() with the cameras and offsets of the project."""
    from gps_index import recording_times
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        cp.read(work_dir / "config.ini")
    except configparser.Error as err:
        log(f"  ! config.ini cannot be read, the clocks of the cameras are used as they are: {err}")
    offsets = {}
    for cam, value in cp.items("cam_offsets") if cp.has_section("cam_offsets") else ():
        try:
            offsets[cam] = float(value)
        except ValueError:
            pass
    try:
        with open(work_dir / "_autoframe" / "camera_sources.csv") as f:
            cameras = {r["source"]: r["camera"] for r in csv.DictReader(f)}
    except (OSError, KeyError):
        cameras = {}
    return recording_times(work_dir, cameras, offsets, ffprobe, log=log)


def read(auto_dir: Path) -> dict:
    try:
        return json.loads((auto_dir / FILE).read_text())
    except (OSError, ValueError):
        return {}


def anchored(ride: dict, epochs: dict[str, float], files: dict[str, list[float]]) -> dict:
    """The moments of a ride as [recording, second in it], so that they hold when a clock is
    corrected. files: {recording: times of its samples}."""
    def place(at: float) -> list:
        name = min(files, key=lambda n: min(abs(epochs[n] + t - at) for t in files[n]))
        return [name, round(at - epochs[name], 1)]
    return {k: place(v) for k, v in ride.items()}


def ride_of(saved: dict, epochs: dict[str, float]) -> dict:
    """find() as it was kept in gravel.json, in the clock of the recordings."""
    ride = saved.get("ride") or {"why": "not looked for yet, run Analyze"}
    if "why" in ride:
        return ride
    if any(name not in epochs for name, _ in ride.values()):
        return {"why": "its recordings are gone, run Analyze"}
    return {k: epochs[name] + at for k, (name, at) in ride.items()}


# ── clips of its own ─────────────────────────────────────────────────────────

def parts(ride: dict) -> dict[str, tuple[float, float]]:
    """From when to when each part of the ride up lasts."""
    climb = ride["start"] + min(START_SHARE * (ride["stop"] - ride["start"]), START_MAX_SEC)
    return {"start": (ride["start"], climb), "climb": (climb, ride["stop"]),
            "arrival": (ride["stop"], ride["stop"] + ARRIVAL_SEC), "summit": (ride["stop"] + ARRIVAL_SEC, ride["go"])}


def more_moments(ride: dict, scored: list[tuple[float, float]], have: list[float], dur: float) -> list[float]:
    """The best moments that give every part of the ride its PART_MOMENTS of a camera.
    scored: (time, score) of its pictures, have: the middles of its clips."""
    taken, new = list(have), []
    for part, (first, last) in parts(ride).items():
        there = sum(first <= t <= last for t in have)
        for t, _ in sorted(scored, key=lambda s: -s[1]):
            if there >= PART_MOMENTS[part]:
                break
            if first + dur / 2 <= t <= last - dur / 2 and all(abs(t - x) >= max(PART_GAP_SEC, dur) for x in taken):
                taken.append(t)
                new.append(t)
                there += 1
    return sorted(new)


def is_extra(scene: str) -> bool:
    """Whether a clip was cut only for the story."""
    number = scene.rpartition("-clip-")[2]
    return number.isdigit() and int(number) >= FIRST_NUMBER


# ── the story ────────────────────────────────────────────────────────────────

def climb_of(ride: dict, clips: list[dict]) -> list[dict]:
    """The clips of the way up and of the summit."""
    return [c for c in clips if c["time"] is not None and c["end"] > ride["start"] and c["time"] < ride["go"]]


def shows_summit(ride: dict, shot: dict) -> bool:
    """Whether a clip or photo is from the summit or from right before or after it, where it is in sight."""
    begun = shot["time"]
    return begun is not None and ride["stop"] - SUMMIT_SEEN_SEC < (shot.get("end") or begun) and begun < ride["go"] + SUMMIT_SEEN_SEC


def leaves(ride: dict, shot: dict) -> bool:
    """Whether a clip or photo is from somewhere else than the gravel road."""
    begun = shot["time"]
    return begun is None or (shot.get("end") or begun) <= ride["from"] or begun >= ride["end"]


def one_moment(a: dict, b: dict) -> bool:
    return a["time"] is not None and a["time"] < b["end"] + PART_GAP_SEC and b["time"] < a["end"] + PART_GAP_SEC


def tell(ride: dict, clips: list[dict], durations: list[float], letters: list[str | None],
         window, starred: set[str] = frozenset()) -> list[dict]:
    """
    [{"clip", "clip_ss", "quality"}]: one shot per duration in the order of the ride: the
    start of the gravel first, then the climb, one or two shots of the summit last; [] when
    the clips are not enough. clips: "time", "duration", "role", "static"; letters: the camera
    each shot has to come from, None = any; window(clip, duration) = (quality, start in it).
    """
    where, n = parts(ride), len(durations)
    options: list[list[dict]] = []
    for i, (dur, letter) in enumerate(zip(durations, letters)):
        found = []
        for c in clips:
            if (letter and c["role"] != letter) or c["duration"] < dur - 0.02:
                continue
            quality, ss = window(c, dur)
            a, b = c["time"] + ss, c["time"] + ss + dur
            part = "summit" if a >= ride["stop"] else "climb" if a >= where["climb"][0] else "start"
            if a < ride["start"] or b > ride["go"]:
                continue
            # The scan of a 360 camera made sure that the bike rides, however little the view changes
            if c["static"] and not c.get("way_360") and part != "summit" and c["scene"] not in starred:
                continue
            allowed = ({"summit"} if i == n - 1 else {"start"} if i == 0 else {"climb"} if i == n - 1 - SUMMIT_SHOTS else
                       {"climb", "summit"} if i == n - SUMMIT_SHOTS else {"start", "climb"})
            if part in allowed:
                found.append({"a": a, "b": b, "worth": quality + STARRED * (c["scene"] in starred),
                              "clip": c, "clip_ss": ss, "quality": quality})
        options.append(found)
    # Best way to end with each option, going through the ride: (worth, the one before)
    best = [[(o["worth"], -1) for o in options[0]]]
    for before, now in zip(options, options[1:]):
        best.append([max(((best[-1][k][0] + o["worth"], k) for k, p in enumerate(before)
                          if np.isfinite(best[-1][k][0]) and p["b"] + SHOTS_APART_SEC <= o["a"] and p["clip"] is not o["clip"]),
                         default=(-np.inf, -1)) for o in now])
    k = max(range(len(best[-1])), key=lambda k: best[-1][k][0], default=None)
    if k is None or not np.isfinite(best[-1][k][0]):
        return []
    shots = []
    for row, came in zip(options[::-1], best[::-1]):
        shots.append({key: row[k][key] for key in ("clip", "clip_ss", "quality")})
        k = came[k][1]
    return shots[::-1]
