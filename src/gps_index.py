#!/usr/bin/env python3
"""
gps_index.py — Extract GPS track from Insta360 (and compatible) MP4 files,
compute speed and turn rate per second, annotate scene_scores.csv.

Adds columns to scene_scores.csv (only when GPS data found):
  gps_speed_avg  — average speed (km/h) during the clip
  gps_speed_max  — peak speed (km/h) during the clip
  gps_turn_max   — peak turn rate (deg/s) — proxy for corner intensity

Pipeline integration:
  Called automatically after clip_score.py if GPS data is present.
  If exiftool is missing or no GPS tracks found, CSV is left unchanged.
"""
from __future__ import annotations

import bisect
import csv
import json
import math
import re
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


# Below this the receiver reports noise, not riding (it can appear to spin at
# 180 deg/s while parked).
MOVING_MIN_KMH = 5.0

# Allowed jitter between a camera's clock error and its median.
_CLOCK_SLACK_S = 60.0


# ── Geometry helpers ──────────────────────────────────────────────────────────

def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two WGS-84 points."""
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing (degrees, 0-360) from point 1 to point 2."""
    lat1, lat2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return math.degrees(math.atan2(x, y)) % 360


def _bearing_diff(b1: float, b2: float) -> float:
    """Absolute angular difference between two bearings, in [0, 180]."""
    d = abs(b1 - b2)
    return d if d <= 180 else 360 - d


# ── DMS parser ────────────────────────────────────────────────────────────────

_DMS_RE = re.compile(r'(\d+)\s+deg\s+(\d+)\'\s+([\d.]+)"?\s*([NSEW])', re.I)

def _parse_dms(s: str) -> float:
    """'54 deg 30\' 10.30" N' → 54.502861"""
    m = _DMS_RE.match(s.strip())
    if not m:
        return float("nan")
    d, mn, sec, hemi = int(m[1]), int(m[2]), float(m[3]), m[4].upper()
    val = d + mn / 60 + sec / 3600
    return -val if hemi in ("S", "W") else val


# ── GPS extraction from MP4 ───────────────────────────────────────────────────

_TS_FMTS = (
    "%Y:%m:%d %H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%SZ",
)

def _parse_ts(s: str) -> float | None:
    from media_probe import parse_creation_time
    return parse_creation_time(s)


def extract_gps_track(mp4_path: Path, exiftool: str = "exiftool") -> list[dict] | None:
    """
    Extract GPS track from a single MP4 using exiftool -ee.
    Returns list of dicts: {ts, lat, lon, alt, speed_kmh, turn_deg_s}
    sorted by ts. Deduplicates by second (Insta360 stores ~10 entries/s at 60fps).
    Returns [] if the file has no GPS, None if it could not be read (timeout,
    exiftool error). Raises FileNotFoundError when exiftool is not installed.
    """
    try:
        r = subprocess.run(
            [exiftool, "-ee", "-gpsdatetime", "-gpslatitude", "-gpslongitude",
             "-gpsaltitude", str(mp4_path)],
            capture_output=True, text=True, timeout=180,
        )
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None

    # Collect GPS fields as parallel lists — handles both interleaved (Insta360)
    # and grouped (Ace Pro 2: all timestamps first, then all lats, etc.) output.
    ts_list:  list[str]   = []
    lat_list: list[float] = []
    lon_list: list[float] = []
    alt_list: list[float] = []

    for line in r.stdout.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()

        if key == "GPS Date/Time":
            ts_list.append(val)
        elif key == "GPS Latitude":
            lat = _parse_dms(val)
            if not math.isnan(lat):
                lat_list.append(lat)
        elif key == "GPS Longitude":
            lon = _parse_dms(val)
            if not math.isnan(lon):
                lon_list.append(lon)
        elif key == "GPS Altitude":
            try:
                alt_list.append(float(val.split()[0]))
            except (ValueError, IndexError):
                alt_list.append(0.0)

    # Zip by position (truncate to shortest list), deduplicate by second
    n = min(len(ts_list), len(lat_list), len(lon_list))
    if n == 0:
        return []

    samples: dict[str, dict] = {}
    for i in range(n):
        ts_str = ts_list[i]
        samples[ts_str] = {
            "lat": lat_list[i],
            "lon": lon_list[i],
            "alt": alt_list[i] if i < len(alt_list) else 0.0,
        }

    # Build sorted list of valid points
    track: list[dict] = []
    for ts_str, d in samples.items():
        if "lat" not in d or "lon" not in d:
            continue
        ts = _parse_ts(ts_str)
        if ts is None:
            continue
        track.append({"ts": ts, "lat": d["lat"], "lon": d["lon"],
                       "alt": d.get("alt", 0.0)})

    track.sort(key=lambda x: x["ts"])

    # Compute speed (km/h), turn rate (deg/s), altitude change rate (m/s)
    for i, pt in enumerate(track):
        if i == 0:
            pt["speed_kmh"]    = 0.0
            pt["turn_deg_s"]   = 0.0
            pt["alt_change_ms"] = 0.0
            continue
        prev = track[i - 1]
        dt = pt["ts"] - prev["ts"]
        if dt <= 0:
            pt["speed_kmh"]    = 0.0
            pt["turn_deg_s"]   = 0.0
            pt["alt_change_ms"] = 0.0
            continue
        dist_m = _haversine_m(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
        pt["speed_kmh"]    = (dist_m / dt) * 3.6
        pt["alt_change_ms"] = abs(pt["alt"] - prev["alt"]) / dt
        if i >= 2:
            b_prev = _bearing(track[i - 2]["lat"], track[i - 2]["lon"],
                               prev["lat"], prev["lon"])
            b_cur  = _bearing(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            pt["turn_deg_s"] = _bearing_diff(b_cur, b_prev) / dt
        else:
            pt["turn_deg_s"] = 0.0

    return track


def gps_excitement_series(
    track: list[dict],
    frame_offsets: list[float],
    altitude_threshold_m: float = 400.0,
    start: float | None = None,
) -> list[float]:
    """
    Compute GPS excitement for each frame (given as offsets in seconds from video start).
    Excitement = turn_rate + alt_change + altitude_bonus, normalized to 0-1;
    0 for samples slower than MOVING_MIN_KMH.
    start: when the recording began, in satellite time (see recording_starts);
    default = first sample.
    Returns [0.0]*len(frame_offsets) when no GPS data.
    """
    if not track or not frame_offsets:
        return [0.0] * len(frame_offsets)

    if start is None:
        start = track[0]["ts"]

    # Raw excitement per GPS point
    moving = [pt.get("speed_kmh", 0.0) >= MOVING_MIN_KMH for pt in track]
    ts_excite: list[tuple[float, float]] = []
    for pt, is_moving in zip(track, moving):
        if not is_moving:
            ts_excite.append((pt["ts"], 0.0))
            continue
        turn = pt.get("turn_deg_s",    0.0)
        ac   = pt.get("alt_change_ms", 0.0)
        alt  = pt.get("alt",           0.0)
        base = turn * 2.0 + ac * 4.0
        if alt > altitude_threshold_m:
            base *= 1.0 + min((alt - altitude_threshold_m) / 700.0, 0.6)
        ts_excite.append((pt["ts"], base))

    # Smooth ±3s window (must not leak riding excitement into a stop)
    smoothed: list[tuple[float, float]] = []
    n = len(ts_excite)
    for i, (ts, _) in enumerate(ts_excite):
        window = [ts_excite[j][1] for j in range(max(0, i - 3), min(n, i + 4))]
        smoothed.append((ts, sum(window) / len(window) if moving[i] else 0.0))

    # Normalize to 0-1 (99th percentile)
    vals = sorted(v for _, v in smoothed)
    p99  = vals[max(0, int(0.99 * len(vals)) - 1)] if vals else 1.0
    if p99 < 0.001:
        p99 = 1.0
    ts_arr = [t for t, _ in smoothed]
    ex_arr = [min(v / p99, 1.0) for _, v in smoothed]

    # Nearest GPS lookup per frame offset
    result: list[float] = []
    for offset in frame_offsets:
        abs_ts = start + offset
        if abs_ts < ts_arr[0]:
            result.append(0.0)
            continue
        lo, hi, best = 0, len(ts_arr) - 1, 0
        while lo <= hi:
            mid = (lo + hi) // 2
            best = mid
            if ts_arr[mid] < abs_ts:
                lo = mid + 1
            else:
                hi = mid - 1
        candidates = [i for i in (best - 1, best, best + 1) if 0 <= i < len(ts_arr)]
        closest = min(candidates, key=lambda i: abs(ts_arr[i] - abs_ts))
        result.append(ex_arr[closest] if abs(ts_arr[closest] - abs_ts) <= 30 else 0.0)

    return result


# ── Recording start on the GPS time axis ──────────────────────────────────────

def _probe_times(path: Path, ffprobe: str) -> dict | None:
    """{"created": epoch or None, "duration": seconds}, None if unreadable."""
    from media_probe import TIME_TAGS, epoch_from_tags
    try:
        r = subprocess.run(
            [ffprobe, "-v", "quiet", "-show_entries",
             f"format=duration:{TIME_TAGS}", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        fmt = json.loads(r.stdout)["format"]
        return {"created": epoch_from_tags(fmt.get("tags", {})),
                "duration": float(fmt["duration"])}
    except (subprocess.SubprocessError, OSError, ValueError, KeyError):
        return None


def recording_starts(files: dict[str, dict], log=print) -> dict[str, float]:
    """
    When each recording began, in satellite time: {rel_path: epoch}. Files whose
    track cannot belong to them are left out.
    files: {rel_path: {track, created, duration}}, tracks not empty.

    The camera clock may be years off, but by the same amount for the whole
    camera (= directory), so the median of track[0] - creation_time gives the
    clock error and exposes a late fix. A camera may also store one track in
    several files; only the earliest recording keeps it.
    """
    cameras: dict[str, list[str]] = {}
    for rel in sorted(files, key=lambda r: (files[r].get("created") is None,
                                            files[r].get("created") or 0.0, r)):
        cameras.setdefault(str(Path(rel).parent), []).append(rel)

    starts: dict[str, float] = {}
    for rels in cameras.values():
        owner: dict[float, str] = {}
        for rel in rels:
            first = files[rel]["track"][0]["ts"]
            if first in owner:
                log(f"  GPS: {Path(rel).name} skipped: same track as {Path(owner[first]).name}")
            else:
                owner[first] = rel
        clock_err = {rel: first - files[rel]["created"] for first, rel in owner.items()
                     if files[rel].get("created") is not None and files[rel].get("duration")}
        median = statistics.median_low(clock_err.values()) if clock_err else 0.0
        for first, rel in owner.items():
            if rel not in clock_err:
                starts[rel] = first
                continue
            dev = clock_err[rel] - median
            if dev < -_CLOCK_SLACK_S:
                log(f"  GPS: {Path(rel).name} skipped: track starts {-dev:.0f}s "
                    f"before the recording")
            elif dev > files[rel]["duration"]:
                log(f"  GPS: {Path(rel).name} skipped: track starts {dev:.0f}s after the "
                    f"recording began, but it is only {files[rel]['duration']:.0f}s long")
            else:
                starts[rel] = files[rel]["created"] + median
                if dev > _CLOCK_SLACK_S:
                    log(f"  GPS: {Path(rel).name} corrected by {dev:.0f}s: late GPS fix")
    return starts


# ── Index builder ─────────────────────────────────────────────────────────────

_VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".mts", ".m2ts"}

_CACHE_FORMAT = 2


def _load_cache(path: Path) -> dict:
    """{"files": {rel_path: entry}}, or {"legacy": {stem: track}} for the old
    format, which listed only files with GPS."""
    try:
        data = json.loads(path.read_text())
        if data.get("format") == _CACHE_FORMAT:
            return data
        # Tracks older than the alt_change_ms field have to be read again.
        return {"legacy": {stem: t for stem, t in data.items()
                           if t and "alt_change_ms" in t[-1]}}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def build_gps_index(
    work_dir: Path,
    exiftool: str = "exiftool",
    rebuild: bool = False,
    log=print,
    ffprobe: str = "ffprobe",
    read_new: bool = True,
) -> dict[str, dict]:
    """
    Usable GPS of the source MP4 files in work_dir:
    {source_stem: {"start": recording start in satellite time, "track": [points]}}.
    _autoframe/gps_index.json remembers every checked file (size, mtime, track;
    an empty track = no GPS), so only new and changed files are read. Files
    exiftool failed on are not remembered and get retried next time.
    read_new=False: use only what is remembered and leave the cache alone.
    """
    auto_dir   = work_dir / "_autoframe"
    cache_path = auto_dir / "gps_index.json"

    mp4_files = [
        f for f in sorted(work_dir.rglob("*"))
        if f.suffix.lower() in _VIDEO_EXT
        and "_autoframe" not in f.parts
        and f.is_file()
        and not f.name.lower().endswith(".lrv")
        and not f.stem.endswith("_preview")
        and not any(seg in f.stem for seg in ("-md_v", "-v0", "-v1", "-v2", "-v3", "-v4", "-v5"))
    ]

    cache = {} if rebuild else _load_cache(cache_path)
    known = cache.get("files", {})
    legacy = cache.get("legacy", {})
    files: dict[str, dict] = {}
    todo: list[tuple[str, Path, dict]] = []
    for f in mp4_files:
        rel = str(f.relative_to(work_dir))
        st = f.stat()
        sig = {"size": st.st_size, "mtime": st.st_mtime_ns}
        entry = known.get(rel)
        if entry and all(entry.get(k) == v for k, v in sig.items()):
            files[rel] = entry
        elif f.stem in legacy:
            files[rel] = {**sig, "track": legacy[f.stem]}
        else:
            todo.append((rel, f, sig))

    if todo and not read_new:
        log(f"  GPS index: {len(todo)} file(s) not checked yet — run Analyze")
        todo = []
    if todo:
        log(f"  GPS index: reading {len(todo)} new or changed file(s), "
            f"{len(files)} already checked")
    failed = 0
    for n, (rel, f, sig) in enumerate(todo, 1):
        try:
            track = extract_gps_track(f, exiftool=exiftool)
        except FileNotFoundError:
            failed = len(todo) - n + 1
            log(f"  GPS index: {exiftool} not found")
            break
        if track is None:
            failed += 1
            log(f"    [{n}/{len(todo)}] ! {f.name}: exiftool failed")
            continue
        files[rel] = {**sig, "track": track}
        log(f"    [{n}/{len(todo)}] {f.name}: " + (
            f"{len(track)} samples  speed max {max(p['speed_kmh'] for p in track):.0f} km/h"
            if track else "no GPS"))
    if failed:
        log(f"  GPS index: {failed} file(s) not checked — will retry on the next run")

    for rel, entry in files.items():
        if entry["track"] and "duration" not in entry:
            files[rel] = {**entry, **(_probe_times(work_dir / rel, ffprobe) or {})}

    if read_new and files != known:
        auto_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"format": _CACHE_FORMAT, "files": files},
                                  separators=(",", ":")))
        tmp.replace(cache_path)

    starts = recording_starts({rel: e for rel, e in files.items() if e["track"]}, log)
    index = {Path(rel).stem: {"start": start, "track": files[rel]["track"]}
             for rel, start in starts.items()}
    log(f"  GPS index: {sum(len(g['track']) for g in index.values())} samples, "
        f"GPS in {len(index)} of {len(files)} files")
    return index


def position_at(index: dict[str, dict]):
    """f(epoch) → (lat, lon) of the ride, from the tracks of build_gps_index();
    None where it is not known. A break between recordings counts as standing
    still when the ride goes on from where it stopped."""
    points = sorted((p["ts"], p["lat"], p["lon"]) for g in index.values() for p in g["track"])
    times = [p[0] for p in points]

    def at(t: float | None) -> tuple[float, float] | None:
        i = bisect.bisect_left(times, t) if t is not None else 0
        if not 0 < i < len(points):
            return None
        (t0, *a), (t1, *b) = points[i - 1], points[i]
        if t1 - t0 > 60 and _haversine_m(*a, *b) > 300:
            return None
        part = (t - t0) / max(t1 - t0, 1e-6)
        return a[0] + (b[0] - a[0]) * part, a[1] + (b[1] - a[1]) * part
    return at


# ── Corrected recording times ─────────────────────────────────────────────────

_SAME_START_S = 20.0     # cameras started together agree within this
_SAME_HOUR_S = 60.0      # the same when the clock is off by whole hours, a time zone: a
                         # chance match is unlikely then, so one after another will do
_ZONES_H = 14            # and no more hours than time zones are apart
_CHAPTER_GAP_S = 30.0    # a recording split by the camera continues within this
_MIN_STARTS = 3          # started together, at least


def _begun(files: list[tuple[float, float]]) -> list[float]:
    """When the camera was started: (start, duration) of its files without those
    that only continue the previous one."""
    starts, until = [], None
    for start, dur in sorted(files):
        if until is None or start - until > _CHAPTER_GAP_S:
            starts.append(start)
        until = start + dur
    return starts


def clock_error(starts: list[float], reference: list[float]) -> tuple[float, int] | None:
    """
    Constant error of a camera clock, from recordings started together with a
    camera whose time is known: (clock - truth, number of matching recordings).
    None unless the match is unambiguous: at least _MIN_STARTS recordings and 60% of
    those of the camera that was started less often agree on one value, and no
    other value gets half as many. When no value to the second does, whole hours are
    tried, 0 included.
    """
    diffs = sorted((s - r, i, j) for i, s in enumerate(starts) for j, r in enumerate(reference))

    def matches(pairs: list[tuple]) -> int:
        return min(len({p[1] for p in pairs}), len({p[2] for p in pairs}))

    def best(pairs: list[tuple]) -> list[tuple]:
        top, a = [], 0
        for b in range(len(pairs)):
            while pairs[b][0] - pairs[a][0] > _SAME_START_S:
                a += 1
            if matches(pairs[a:b + 1]) > matches(top):
                top = pairs[a:b + 1]
        return top

    def clear(n: int, rival: int) -> bool:
        return n >= _MIN_STARTS and n >= 0.6 * min(len(starts), len(reference)) and 2 * rival < n

    top = best(diffs)
    if top:
        err = statistics.median(p[0] for p in top)
        if clear(matches(top), matches(best([p for p in diffs if abs(p[0] - err) > 2 * _SAME_START_S]))):
            return err, matches(top)
    hours = sorted(((matches([p for p in diffs if abs(p[0] - h * 3600) <= _SAME_HOUR_S]), h)
                    for h in range(-_ZONES_H, _ZONES_H + 1)), reverse=True)
    (n, h), (rival, _) = hours[:2]
    return (h * 3600.0, n) if clear(n, rival) else None


def recording_times(work_dir: Path, camera_of: dict[str, str] | None = None,
                    cam_offsets: dict[str, float] | None = None, ffprobe: str = "ffprobe",
                    log=print) -> dict[str, float]:
    """
    When every source recording began: {source name: epoch}. The one place that
    decides it, for chronology, same-moment exclusion and moving bans.
    A camera with its own (non-zero) offset in cam_offsets: clock + offset.
    Otherwise satellite time where the file has it; other files of that camera
    get the camera's clock error. A camera without GPS is corrected only when its
    recordings clearly started together with those of a camera that has it, or,
    when none has, with the first camera of the project.
    """
    from concurrent.futures import ThreadPoolExecutor

    from cameras import CAMERA_360, project_cameras, recordings

    files = recordings(work_dir)
    with ThreadPoolExecutor(8) as pool:
        probed = dict(zip(files, pool.map(lambda f: _probe_times(f, ffprobe), files.values())))
    cams: dict[str, dict[str, dict]] = {}
    for name, info in probed.items():
        if info and info["created"] is not None:
            cam = (camera_of or {}).get(name) or files[name].parent.name
            cams.setdefault(cam, {})[name] = info
    gps = {stem: g["start"] for stem, g in
           build_gps_index(work_dir, log=log, ffprobe=ffprobe, read_new=False).items()}
    offsets = {k.lower(): v for k, v in (cam_offsets or {}).items() if v}

    times: dict[str, float] = {}
    with_gps: list[str] = []
    unsure: list[str] = []

    def started(names: list[str]) -> list[float]:
        return [t for c in names for t in
                _begun([(times[s], r["duration"]) for s, r in cams[c].items()])]

    for cam, recs in cams.items():
        errors = [recs[s]["created"] - gps[s] for s in recs if s in gps]
        if cam.lower() in offsets:
            times.update({s: r["created"] + offsets[cam.lower()] for s, r in recs.items()})
        elif errors:
            err = statistics.median(errors)
            times.update({s: gps.get(s, r["created"] - err) for s, r in recs.items()})
            with_gps.append(cam)
            if abs(err) > _CLOCK_SLACK_S:
                log(f"  Time: {cam} from GPS, its clock is off by {_hms(err)}")
        else:
            times.update({s: r["created"] for s, r in recs.items()})
            unsure.append(cam)
    if with_gps:
        trusted, why = [with_gps], "a camera that has GPS"
    else:
        # Set by hand counts as known too: 360 often shares the clock of such a camera.
        listed = [c for c in project_cameras(work_dir) if c in cams]
        unsure = [c for c in unsure if listed and c in {*listed, CAMERA_360} - {listed[0]}]
        trusted, why = [listed[:1], [c for c in listed if c.lower() in offsets]], "{}, the reference as no camera has GPS"
    for cam in unsure:
        starts = _begun([(r["created"], r["duration"]) for r in cams[cam].values()])
        found, names = next(((e, t) for t in trusted if t and (e := clock_error(starts, started(t)))), (None, []))
        if found is None:
            log(f"  Time: {cam} has no GPS and no clear match with "
                f"{' or '.join(dict.fromkeys(c for t in trusted for c in t))}, its clock is used as it is")
        elif abs(found[0]) > _SAME_START_S:
            log(f"  Time: {cam} corrected by {_hms(-found[0])}: {found[1]} of {len(starts)} recordings "
                f"started together with {why.format(' + '.join(names))}")
            for s in cams[cam]:
                times[s] -= found[0]
    return times


def _hms(sec: float) -> str:
    if abs(sec) >= 2 * 86400:
        return f"{sec / 86400:+.0f} days"
    h, rest = divmod(round(abs(sec)), 3600)
    return f"{'-' if sec < 0 else '+'}{h}:{rest // 60:02d}:{rest % 60:02d}"


# ── Clip time helpers ─────────────────────────────────────────────────────────

def _clip_duration(clip_path: Path, ffprobe: str = "ffprobe") -> float:
    """Return clip duration in seconds, or 10.0 as fallback."""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(clip_path)],
            capture_output=True, text=True, timeout=10,
        )
        return float(r.stdout.strip())
    except Exception:
        return 10.0


# ── GPS metrics for a clip ────────────────────────────────────────────────────

def _gps_metrics(track: list[dict], clip_start: float, clip_dur: float) -> dict:
    """
    Aggregate GPS metrics for a clip's time window [clip_start, clip_start+clip_dur].
    Returns {} if no GPS samples overlap (clip_start may be off — don't annotate).
    """
    clip_end = clip_start + clip_dur
    pts = [p for p in track if clip_start <= p["ts"] <= clip_end]
    if not pts:
        return {}
    speeds   = [p["speed_kmh"]     for p in pts]
    alts     = [p["alt"]           for p in pts]
    alt_chgs = [p.get("alt_change_ms", 0.0) for p in pts]
    # Turn rate only from moving samples
    moving = [p for p in pts if p.get("speed_kmh", 0) >= MOVING_MIN_KMH]
    turns  = [p["turn_deg_s"] for p in moving] if moving else [0.0]
    return {
        "gps_speed_avg":      round(sum(speeds)   / len(speeds), 1),
        "gps_speed_max":      round(max(speeds),                 1),
        "gps_turn_max":       round(max(turns),                  1),
        "gps_altitude_avg":   round(sum(alts)     / len(alts),   1),
        "gps_alt_change_max": round(max(alt_chgs),               2),
    }


# ── CSV annotation ────────────────────────────────────────────────────────────

GPS_COLS = ["gps_speed_avg", "gps_speed_max", "gps_turn_max",
            "gps_altitude_avg", "gps_alt_change_max"]
from scene_id import SCENE_SUFFIX_RE as _STEM_RE

def annotate_scores_csv(
    scores_csv: Path,
    autocut_dir: Path,
    gps_index: dict[str, dict],
    ffprobe: str = "ffprobe",
) -> bool:
    """
    Set the GPS columns of scores_csv in-place; clips without GPS get empty ones.
    Returns True if at least one clip was annotated.
    """
    if not scores_csv.exists():
        return False

    text = scores_csv.read_text()
    rows = list(csv.DictReader(text.splitlines()))
    if not rows:
        return False

    existing_cols = list(rows[0].keys())
    annotated = 0

    for row in rows:
        scene = row["scene"]
        row.update(dict.fromkeys(GPS_COLS, ""))
        gps = gps_index.get(_STEM_RE.sub("", scene))
        if not gps:
            continue
        try:
            clip_start = gps["start"] + float(row.get("offset_sec") or 0)
        except ValueError:
            continue
        clip_dur = _clip_duration(autocut_dir / f"{scene}.mp4", ffprobe=ffprobe)
        metrics  = _gps_metrics(gps["track"], clip_start, clip_dur)
        if metrics:
            row.update(metrics)
            annotated += 1

    if annotated == 0:
        if gps_index:
            print("  GPS annotate: no clips matched GPS track")
        if not set(GPS_COLS) & set(existing_cols):
            return False

    # Write back — preserve existing columns, append new GPS ones
    all_cols = existing_cols + [c for c in GPS_COLS if c not in existing_cols]
    lines = [",".join(all_cols)]
    for row in rows:
        lines.append(",".join(str(row.get(c, "")) for c in all_cols))
    scores_csv.write_text("\n".join(lines) + "\n")

    if annotated:
        print(f"  GPS annotate: {annotated}/{len(rows)} clips ← "
              f"speed/turn from {len(gps_index)} source files")
    return annotated > 0


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    import configparser

    ap = argparse.ArgumentParser(
        description="Extract GPS from Insta360 MP4s and annotate scene_scores.csv")
    ap.add_argument("work_dir", help="Job work directory (same as pipeline)")
    ap.add_argument("--exiftool", default="exiftool")
    ap.add_argument("--ffprobe",  default="ffprobe")
    ap.add_argument("--rebuild",  action="store_true",
                    help="Rebuild GPS index even if gps_index.json cache exists")
    args = ap.parse_args()

    work_dir = Path(args.work_dir)
    auto_dir = work_dir / "_autoframe"

    cfg = configparser.ConfigParser()
    cfg.read([str(Path(__file__).parent.parent / "config.ini"),
              str(work_dir / "config.ini")])
    ffprobe  = cfg.get("paths", "ffprobe",  fallback=args.ffprobe)
    exiftool = cfg.get("paths", "exiftool", fallback=args.exiftool)

    gps_index = build_gps_index(work_dir, exiftool=exiftool,
                                rebuild=args.rebuild, ffprobe=ffprobe)
    if not gps_index:
        print("No GPS data found.")
        sys.exit(0)

    allcam_csv = auto_dir / "scene_scores_allcam.csv"
    scores_csv = allcam_csv if allcam_csv.exists() else auto_dir / "scene_scores.csv"
    autocut_dir = auto_dir / "autocut"

    ok = annotate_scores_csv(
        scores_csv, autocut_dir, gps_index,
        ffprobe=ffprobe,
    )
    print("Done." if ok else "No changes made.")
