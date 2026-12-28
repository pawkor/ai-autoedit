"""
edit_plan.py — plan of a music-driven film: how long each shot is, where photos
and phone clips go, how good every clip is, and which clip plays when. Pure
functions, no ffmpeg; music_driven.py loads the data and renders the result.
"""
from __future__ import annotations

import itertools
import random

import numpy as np

# ── Weights ───────────────────────────────────────────────────────────────────

# Defaults of the [music_driven] keys described in config.ini.
WEIGHTS = {
    "w_loud": 1.5, "w_finale": 2.0, "w_mood": 0.35,
    "chron_weight": 0.20, "w_order": 3.0, "w_similar": 0.4, "w_neighbour_gap": 0.15,
    "repeat_penalty": 0.08, "aesthetic_share": 0.5, "worst_frame_share": 0.4,
}

_ORDER_SLACK_SEC = 20 * 60        # shots may swap places within this much of the day
_OPENING_APART_SEC = 30 * 60      # opening shots come from different places
OPENING_SHOTS = 4
_FINALE_SHOTS = 3
_WIDE_PART = 85                   # percentile of the scenic score that makes a wide view
_UNIFORM = 0.015                  # more alike than the most varied camera: every shot looks the same
_STOP_SEC = 10 * 60               # phone clips this close were taken at one stop
_CONFLICT = 50.0                  # one moment twice, or a clip shorter than its slot
_STATIC = 5.0                     # a parked bike loses to anything that moves
_ALONE_SEC = 30 * 60             # no other camera ran this close: nothing to alternate with
_CAM_RUN = 5.0                    # each shot over the same-camera limit
_FINALE_SLACK_SEC = 40 * 60       # and the last shots by this much more
_LATE_PART = 0.75                 # of the day: where the last shots come from
_PLACE_M = 250.0                  # recorded this close together: one place
_PLACE_SEC = 60.0                 # the same without GPS
_VIEW_M, _VIEW_SEC = 5000.0, 30 * 60    # one view may be seen from this far apart,
_VIEW = 0.6                       # if the pictures are this alike (centred embeddings)
PLACE_SHOTS = 2                   # of one place in the whole film
PLACE_GAP_SEC = 60.0              # of film between them
_PLACE_COST = 20.0
_UNIFORM_SHARE = 0.25             # of the film for a camera whose shots all look the same
_BACKGROUND = 0.45                # its shots have to differ more than this in what is behind
_ROUNDS = 3000                    # about 10 s for 60 shots and 700 clips


# ── Shot lengths ──────────────────────────────────────────────────────────────

def cut_points(beat_times: list[float], start: float, end: float,
               max_step: float = 1.0) -> list[tuple[float, bool]]:
    """(time, is a beat) of every place a cut may land in start..end, both included.
    Passages without beats get evenly spaced points."""
    beats = [b for b in beat_times if start + 0.05 < b < end - 0.05]
    out = [(start, True)]
    for t in [*beats, end]:
        gap = t - out[-1][0]
        if gap > 3 * max_step:
            n, a = int(gap / max_step), out[-1][0]
            out += [(a + gap * k / n, False) for k in range(1, n)]
        out.append((t, True))
    return out


class Loudness:
    """Loudness of the music, 0-1 by rank, and its three levels."""

    def __init__(self, beat_times, section_energy, segments=()):
        self.t = np.asarray(beat_times, float)
        e = np.asarray(section_energy, float)
        seg = np.array([next((s["energy"] for s in segments if s["start"] <= t < s["end"]),
                             np.nan) for t in self.t])
        e = np.where(np.isnan(seg), e, 0.5 * e + 0.5 * np.nan_to_num(seg))
        order = np.sort(e)
        self.e = (np.searchsorted(order, e, "left") + np.searchsorted(order, e, "right")) / 2 / len(e)

    def mean(self, a: float, b: float) -> float:
        i, j = np.searchsorted(self.t, [a - 1e-3, b - 1e-3])
        i = min(int(i), len(self.e) - 1)
        return float(self.e[i:max(int(j), i + 1)].mean())

    @staticmethod
    def level(e: float) -> str:
        return "loud" if e >= 0.65 else "calm" if e <= 0.30 else "mid"


def build_schedule(points: list[tuple[float, bool]], loud: Loudness, downbeats: list[float],
                   min_shot: float, max_shot: float = 99.0) -> list[dict]:
    """Cut points[0]..points[-1] into shots that together fit the music best:
    loud 3-3.5 s, middle 4-5 s, calm 5-6 s (for min_shot = 3), cuts on beats and
    preferably on the first beat of a bar. Never shorter than min_shot, unless the
    whole range is."""
    t = np.array([p[0] for p in points])
    if len(t) < 2 or t[-1] <= t[0]:
        return []
    bands = {"loud": (min_shot, min_shot + 0.5), "mid": (min_shot + 1, min_shot + 2),
             "calm": (min_shot + 2, min_shot + 3)}
    bars = np.asarray(downbeats, float)
    off = [0.0 if j == len(t) - 1 else
           2.0 if not points[j][1] else
           0.5 if len(bars) and np.abs(bars - t[j]).min() > 0.08 else 0.0
           for j in range(len(t))]
    slots: list[dict] = []
    for limit in (max(max_shot, min_shot + 0.5), np.inf):
        best = np.full(len(t), np.inf)
        prev = np.full(len(t), -1)
        best[0] = 0.0
        for j in range(1, len(t)):
            for i in range(j - 1, -1, -1):
                dur = t[j] - t[i]
                if dur > limit + 1e-6:
                    break
                if dur < min_shot - 1e-6 or not np.isfinite(best[i]):
                    continue
                lo, hi = bands[loud.level(loud.mean(t[i], t[j]))]
                miss = max(lo - dur, dur - hi, 0.0)
                cost = best[i] + dur * (4 * miss ** 2 + off[j])
                if cost < best[j]:
                    best[j], prev[j] = cost, i
        if np.isfinite(best[-1]):
            j = len(t) - 1
            while j > 0:
                slots.append(_slot(t[prev[j]], t[j], loud))
                j = prev[j]
            return slots[::-1]
    return [_slot(t[0], t[-1], loud)]


def _slot(a: float, b: float, loud: Loudness) -> dict:
    e = loud.mean(a, b)
    return {"start": float(a), "end": float(b), "duration": float(b - a),
            "energy": e, "level": loud.level(e)}


# ── Photos, phone clips and short includes: places of their own ───────────────

EVENT_LEAD_SEC = 15.0            # none in the first seconds of the film
_EVENT_TAIL_SEC = 10.0           # nor in the last ones, those are for the best shots
_EVENT_GAP_SEC = (10.0, 4.0)     # between two of them: normal, smallest
PHOTO_SEC = (3.0, 3.5, 4.5)      # shortest, ideal, longest; the minimum shot length wins


def _own_costs(ev: dict, t: np.ndarray, loud: Loudness, first: float,
               last: float) -> tuple[np.ndarray, np.ndarray]:
    """Cost of starting an event at each point, and the point where it would end."""
    cost, stop = np.full(len(t), np.inf), np.zeros(len(t), int)
    lo, hi = ev.get("within", (first, last))
    for i in np.flatnonzero((t >= max(first, lo) - 1e-6) & (t <= hi + 1e-6)):
        a = np.searchsorted(t, t[i] + ev["lo"] - 1e-6)
        b = np.searchsorted(t, min(t[i] + ev["hi"], last) + 1e-6)
        if a >= b:
            continue
        j = a + int(np.argmin(np.abs(t[a:b] - t[i] - ev["ideal"])))
        away = abs((t[i] + t[j]) / 2 - ev["want"])
        cost[i] = (ev["calm"] * loud.mean(t[i], t[j]) + away / 200
                   + max(0.0, away - ev["radius"]) / 10)
        stop[i] = j
    return cost, stop


def _place(costs: list[tuple[np.ndarray, np.ndarray]], t: np.ndarray,
           gap: float) -> list[tuple[float, float]] | None:
    """Best (start, end) for every event, in order and gap apart; None = no room."""
    total, came = costs[0][0], []
    for (_, stop), (cost, _) in zip(costs, costs[1:]):
        ends = np.where(np.isfinite(total), t[stop] + gap, np.inf)
        order = np.argsort(ends, kind="stable")
        # Cheapest way so far among those that end early enough for each start
        lowest = np.minimum.accumulate(total[order])
        who = np.maximum.accumulate(np.where(total[order] == lowest, np.arange(len(t)), 0))
        n = np.searchsorted(ends[order], t + 1e-6, "right")
        came.append(order[who[np.maximum(n - 1, 0)]])
        total = cost + np.where(n > 0, lowest[np.maximum(n - 1, 0)], np.inf)
    i = int(np.argmin(total))
    if not np.isfinite(total[i]):
        return None
    out = []
    for k in range(len(costs) - 1, -1, -1):
        out.append((float(t[i]), float(t[costs[k][1][i]])))
        if k:
            i = came[k - 1][i]
    return out[::-1]


def spread_places(events: list[dict], same: np.ndarray, first: float, last: float,
                  opened: dict[int, float]) -> None:
    """
    Keep events of one place PLACE_GAP_SEC apart, those of one minute twice as far:
    moves their "want" as little as that takes and limits them to "within".
    same: same_place() of the events; opened: {event: when the opening showed its place}.
    """
    left = set(range(len(events)))
    while left:
        group, todo = [], [left.pop()]
        while todo:
            i = todo.pop()
            group.append(i)
            near = {j for j in left if same[i, j]}
            left -= near
            todo += near
        after = max([opened[i] + PLACE_GAP_SEC for i in group if i in opened], default=first)
        if len(group) == 1 and after <= first:
            continue
        group.sort(key=lambda i: (events[i]["want"], events[i].get("time") or 0))
        times = [events[i].get("time") for i in group]
        gaps = [PLACE_GAP_SEC * (2 if a and b and abs(a - b) <= 60 else 1.25) for a, b in zip(times, times[1:])]
        fit = min(1.0, (last - after) / max(sum(gaps), 1e-6))
        at = np.concatenate([[0.0], np.cumsum(gaps)]) * fit
        wants = np.array([events[i]["want"] for i in group])
        if len(group) > 1 and (np.diff(wants) >= np.diff(at)).all() and wants[0] >= after:
            at = wants                                   # far enough apart as they are
        else:
            at = at + np.clip(np.mean(wants) - at.mean(), after, last - at[-1])
        room = np.maximum(np.diff(at) - PLACE_GAP_SEC, 0)
        # Several places end up at an end of the film, so those may move inwards more
        share = 0.75 if at[-1] >= last - 1 else 0.25 if at[0] <= after + 1 else 0.5
        for i, w, back, on in zip(group, at, [np.inf, *room * share], [*room * (1 - share), np.inf]):
            events[i]["moved"] = abs(events[i]["want"] - w) > 10
            events[i]["want"] = float(w)
            events[i]["within"] = (max(after, w - back), w + on)


def event_range(start: float, end: float, min_shot: float, opening_end: float) -> tuple[float, float]:
    """First and last moment of the film where a photo or phone clip may start."""
    return (max(start + EVENT_LEAD_SEC, opening_end + min_shot),
            end - _EVENT_TAIL_SEC - max(PHOTO_SEC[1], min_shot + 1))


def place_events(events: list[dict], points: list[float], loud: Loudness,
                 min_shot: float, opening_end: float = 0.0) -> tuple[list[dict], list[str]]:
    """
    Give photos, phone clips and short includes their own place in the film.
    event: kind (photo | phone | include), name, want (where in the music it
    belongs), radius (seconds it may move for free), calm (weight of a quiet
    place), lo/ideal/hi (length), score (phone). None starts in the opening.
    within (optional): the only part of the film where it may start.
    The space between them shrinks, then "within" is given up, before anything is left out; then the
    lowest-scored phone clip goes first, then the most crowded photo.
    Returns (events with start and end, log lines).
    """
    events, log = sorted(events, key=lambda e: (e["want"], e.get("time") or 0)), []
    first, last = event_range(points[0], points[-1], min_shot, opening_end)[0], points[-1] - _EVENT_TAIL_SEC
    widest, tightest = _EVENT_GAP_SEC
    t = np.asarray(points, float)
    costs = {id(e): _own_costs(e, t, loud, first, last) for e in events}
    while events:
        gap = widest
        while gap >= tightest:
            spans = _place([costs[id(e)] for e in events], t, max(gap, min_shot))
            if spans:
                if gap < widest:
                    log.insert(0, f"  Photos and phone clips: spacing reduced from "
                                  f"{widest:.0f}s to {gap:g}s to fit {len(events)}")
                return [{**e, "start": a, "end": b} for e, (a, b) in zip(events, spans)], log
            gap -= 0.5
        twice = [e for e in events if e["kind"] == "phone" and "within" in e]
        if twice:
            out = min(twice, key=lambda e: e["score"])
            events = [e for e in events if e is not out]
            log.append(f"  Phone clip left out: {out['name']} — its place is shown by another shot too close to it")
            continue
        if any("within" in e for e in events):
            log.append("  ! Photos and phone clips of one place could not all be kept apart")
            events = [{k: v for k, v in e.items() if k != "within"} for e in events]
            costs = {id(e): _own_costs(e, t, loud, first, last) for e in events}
            continue
        phones = [e for e in events if e["kind"] == "phone"]
        photos = [e for e in events if e["kind"] == "photo"]
        if phones:
            out = min(phones, key=lambda e: e["score"])
        else:
            wants = [e["want"] for e in events]
            out = min(photos or events, key=lambda e: min(
                (abs(e["want"] - w) for o, w in zip(events, wants) if o is not e), default=0))
        events = [e for e in events if e is not out]
        log.append(f"  ! {out['kind'].capitalize()} skipped: {out['name']} — no room in the film")
    return [], log


# ── Quality ───────────────────────────────────────────────────────────────────

def _scale(x: np.ndarray) -> np.ndarray:
    """0-1 between the 5th and 99th percentile; 0.5 when there is nothing to tell apart."""
    x = np.asarray(x, float)
    ok = x[np.isfinite(x)]
    if len(ok) < 2:
        return np.where(np.isfinite(x), 0.5, np.nan)
    lo, hi = np.percentile(ok, [5, 99])
    if hi - lo < 1e-6:
        return np.where(np.isfinite(x), 0.5, np.nan)
    return np.clip((x - lo) / (hi - lo), 0, 1)


def rate_frames(clips: list[dict], frames: dict[str, dict], phone: set[str], aesthetic_share: float,
                liked: dict[str, np.ndarray] | None = None, taste_share: float = 0.0) -> int:
    """
    Set clip["q_t"], clip["q"]: times and 0-1 quality of the scored frames, and
    clip["aes_t"]: their aesthetics on the one scale all cameras share.
    CLIP and aesthetics are scaled per camera; clips without frame scores use
    the single old score and are scaled among themselves. The prompts describe
    riding, so clips of phone cameras go by aesthetics alone.
    liked: {scene: value of each frame} from the taste model, mixed in by
    taste_share on one scale for all cameras; also sets clip["open_t"], what
    choose_opening() goes by then.
    Returns the number of clips without frame scores.
    """
    groups: dict[tuple, list[dict]] = {}
    for c in clips:
        groups.setdefault((c["camera"], c["scene"] in frames), []).append(c)
    for (cam, scored), group in groups.items():
        rows = [frames[c["scene"]] if scored else
                {"t": [c["duration"] / 2], "clip": [c["score"]],
                 "aes": [c.get("aesthetic", np.nan)], "sharp": [np.nan]} for c in group]
        clip = _scale(np.concatenate([r["clip"] for r in rows]))
        aes = _scale(np.concatenate([np.asarray(r["aes"], float) for r in rows]))
        sharp = np.concatenate([np.asarray(r["sharp"], float) for r in rows])
        share = 1.0 if cam in phone else aesthetic_share
        q = np.where(np.isfinite(aes), (1 - share) * clip + share * np.nan_to_num(aes), clip)
        if liked:
            q = np.concatenate([(1 - taste_share) * part + taste_share * liked.get(c["scene"], part)
                                for c, part in zip(group, np.split(q, np.cumsum([len(r["t"]) for r in rows])[:-1]))])
        if np.isfinite(sharp).any():
            blur = np.clip(1 - sharp / (0.5 * np.nanmedian(sharp) + 1e-9), 0, 1)
            q = q - 0.3 * np.nan_to_num(blur)
        at = 0
        for c, r in zip(group, rows):
            c["q_t"], c["q"] = np.asarray(r["t"], float), q[at:at + len(r["t"])]
            c["aes_t"] = np.asarray(r["aes"], float)
            at += len(r["t"])
    return sum(len(g) for (_, scored), g in groups.items() if not scored)


def rate_opening(clips: list[dict], photos: list[dict], liked: dict[str, np.ndarray], taste_share: float) -> None:
    """Set clip["open_t"] and photo["open"]: aesthetics and taste on one scale.
    Photos are in liked by their "scene"."""
    def mixed(aes: np.ndarray, scene: str) -> np.ndarray:
        return (1 - taste_share) * aes + taste_share * liked.get(scene, aes)

    shots = [np.atleast_1d(np.asarray(v, float)) for v in [*(c["aes_t"] for c in clips), *(p["aes"] for p in photos)]]
    parts = np.split(_scale(np.concatenate(shots)), np.cumsum([len(s) for s in shots])[:-1])
    for c, part in zip(clips, parts):
        c["open_t"] = mixed(part, c["scene"])
    for p, part in zip(photos, parts[len(clips):]):
        p["open"] = float(mixed(part, p["scene"])[0])


def window_value(t: np.ndarray, q: np.ndarray, ss: float, dur: float, worst_share: float) -> float:
    inside = q[(t >= ss) & (t <= ss + dur)]
    if not len(inside):
        inside = q[[int(np.argmin(np.abs(t - ss - dur / 2)))]]
    mean = inside.mean()
    return float(mean - worst_share * (mean - inside.min()))


def best_window(clip: dict, dur: float, worst_share: float, by: str = "q") -> tuple[float, float]:
    """(quality, start) of the best dur-long part of a clip. One bad frame pulls
    the quality down, one good frame does not save it."""
    room = max(0.0, clip["duration"] - dur)
    t, q = clip["q_t"], clip[by]
    if len(t) == 1:
        # Nothing to choose by: the strongest movement a third into the shot.
        peak = clip.get("motion_peak", clip["duration"] / 2)
        return float(q[0]), round(float(np.clip(peak - 0.3 * dur, 0, room)), 3)
    best = (-np.inf, 0.0, 0.0)
    for ss in np.arange(0, room + 1e-6, 0.25):
        value = window_value(t, q, ss, dur, worst_share)
        best = max(best, (round(value, 4), -abs(float(ss) - room / 2), float(ss)))
    return best[0], round(best[2], 3)


# ── Places ────────────────────────────────────────────────────────────────────

def set_views(shots: list[dict], phone: set[str]) -> None:
    """Set shot["view"]: what tells a shot from the others of its camera, i.e. its
    embedding ("look") without what they all have in common; None without one.
    Photos and phone clips count as one camera: there are few of them."""
    groups: dict[str, list[dict]] = {}
    for s in shots:
        s["view"] = None
        if s.get("look") is not None:
            cam = s["camera"]
            groups.setdefault("" if cam is None or cam in phone else cam, []).append(s)
    for group in groups.values():
        if len(group) < 8:
            continue
        middle = np.mean([s["look"] for s in group], 0)
        for s in group:
            v = s["look"] - middle
            s["view"] = v / (np.linalg.norm(v) + 1e-9)


def _likeness(shots: list[dict]) -> np.ndarray:
    """Similarity of the views of every two shots, 0 where unknown."""
    size = next((len(s["view"]) for s in shots if s.get("view") is not None), 1)
    v = np.stack([s["view"] if s.get("view") is not None else np.zeros(size) for s in shots])
    return v @ v.T


def same_place(shots: list[dict], phone: set[str]) -> np.ndarray:
    """
    Which shots show one place or view: recorded within _PLACE_M of each other, or
    alike and not far apart. shots: {"camera" (None = photo), "time", "pos" (lat,
    lon), "view"}. Where a position is missing, time decides: a minute, or one stop
    for photos and phone clips.
    """
    if not shots:
        return np.zeros((0, 0), bool)
    time = np.array([np.nan if s["time"] is None else s["time"] for s in shots], float)
    pos = np.array([s.get("pos") or (np.nan, np.nan) for s in shots], float)
    on_foot = np.array([s["camera"] is None or s["camera"] in phone for s in shots])
    with np.errstate(invalid="ignore"):
        apart = np.abs(time[:, None] - time[None])
        north = (pos[:, None, 0] - pos[None, :, 0]) * 111_320
        east = (pos[:, None, 1] - pos[None, :, 1]) * 111_320 * np.cos(np.radians(pos[:, 0]))[:, None]
        far = np.hypot(north, east)
        by_time = apart < np.where(on_foot[:, None] & on_foot, _STOP_SEC, _PLACE_SEC)
        known = np.isfinite(far)
        same = np.where(known, far < _PLACE_M, by_time)
        same |= (_likeness(shots) > _VIEW) & np.where(known, far < _VIEW_M, apart < _VIEW_SEC)
    np.fill_diagonal(same, False)
    return same


# ── Opening and phone clips ───────────────────────────────────────────────────

def _alike(a: dict, b: dict) -> float:
    return float(np.dot(a["emb"], b["emb"])) if a["emb"] is not None and b["emb"] is not None else np.nan


def uniform_cameras(clips: list[dict], phone: set[str]) -> set[str]:
    """Cameras whose shots all look much the same, such as one that always sees the
    rider: clearly more alike than those of the most varied camera on the bike."""
    alike = {}
    for cam in sorted({c["camera"] for c in clips} - phone):
        own = sorted((c for c in clips if c["camera"] == cam and c["emb"] is not None),
                     key=lambda c: c["scene"])
        own = own[::len(own) // 300 + 1]
        if len(own) < 10:
            continue
        emb, src = np.stack([c["emb"] for c in own]), np.array([c["source"] for c in own])
        sims = (emb @ emb.T)[src[:, None] != src[None, :]]
        if len(sims):
            alike[cam] = float(np.median(sims))
    return {c for c, v in alike.items() if v > min(alike.values()) + _UNIFORM}


def choose_opening(durations: list[float], clips: list[dict], photos: list[dict], phone: set[str],
                   included: set[str], worst_share: float) -> list[dict]:
    """
    The shots the film opens with, one per duration: the most beautiful ones of all
    cameras and photos, compared by plain aesthetics. Different places, at most one
    photo and one shot of each uniform camera, nothing upright, at least one wide view.
    photos: {"name", "time", "aes", "upright"}; clips need "upright" as well.
    Clips with "crowded" set are from a place that enough photos show already.
    Returns {"clip" or "photo", "clip_ss", "value"} per slot; the limits are only
    loosened when they leave nothing to choose from.
    """
    longest = max(durations)
    uniform = uniform_cameras(clips, phone)
    views = [c["scenic_score"] for c in clips if np.isfinite(c["scenic_score"])]
    wide = np.percentile(views, _WIDE_PART) if views else np.inf
    rated = [c for c in clips if np.isfinite(c["aes_t"]).all()]
    by = "q" if not rated else "open_t" if "open_t" in rated[0] else "aes_t"
    found = []
    for c in rated or clips:
        if (c["upright"] or c.get("crowded") or c["duration"] < longest or
                (c["static"] and c["camera"] not in phone and c["scene"] not in included)):
            continue
        found.append({"value": best_window(c, longest, worst_share, by)[0], "clip": c, "time": c["time"],
                      "group": c["camera"] if c["camera"] in uniform else None, "cam": c["camera"],
                      "place": c["source"], "wide": c["scenic_score"] > wide})
    if rated:
        found += [{"value": p.get("open", p["aes"]), "photo": p, "time": p["time"], "group": "a photo", "cam": None,
                   "place": p["name"], "wide": False}
                  for p in photos if not p["upright"] and np.isfinite(p["aes"])]
    found.sort(key=lambda f: (-f["value"], f["place"]))

    def goes(a: dict, b: dict, apart: float) -> bool:
        if a["place"] == b["place"] or (a["group"] and a["group"] == b["group"]):
            return False
        return a["time"] is None or b["time"] is None or abs(a["time"] - b["time"]) >= apart

    def search(n: int, apart: float, need_wide: bool) -> list[dict] | None:
        best: tuple[float, list | None] = (-np.inf, None)
        last_wide = max((i for i, f in enumerate(found) if f["wide"]), default=-1)

        def add(start: int, got: list[dict], value: float, seen_wide: bool) -> None:
            nonlocal best
            if len(got) == n:
                if value > best[0] and (seen_wide or not need_wide):
                    best = (value, got)
                return
            left = n - len(got)
            for i in range(start, len(found)):
                f = found[i]
                if value + left * f["value"] <= best[0] or (need_wide and not seen_wide and i > last_wide):
                    return
                if left == 1 and need_wide and not seen_wide and not f["wide"]:
                    continue
                if all(goes(f, g, apart) for g in got):
                    add(i + 1, [*got, f], value + f["value"], seen_wide or f["wide"])
        add(0, [], 0.0, False)
        return best[1]

    chosen = None
    for n in range(len(durations), 0, -1):
        for apart in (_OPENING_APART_SEC, _OPENING_APART_SEC / 3, _OPENING_APART_SEC / 10):
            chosen = chosen or search(n, apart, True)
        chosen = chosen or search(n, _OPENING_APART_SEC / 10, False)
    if not chosen:
        return []
    # The best one first, then no two neighbours from one camera
    order = min(itertools.permutations(range(len(chosen))), key=lambda o: (
        sum(chosen[a]["cam"] == chosen[b]["cam"] for a, b in zip(o, o[1:])), o))
    out = []
    for i, dur in zip(order, durations):
        f = chosen[i]
        ss = best_window(f["clip"], dur, worst_share, by)[1] if "clip" in f else 0.0
        out.append({**f, "clip_ss": ss})
    return out


def pick_phone_clips(clips: list[dict], taken: list[dict], room: int) -> list[dict]:
    """
    Which phone clips get a place in the film, best first: one per recording and one
    per stop. A second one from a stop only when it shows something clearly else:
    less alike than most pairs from different stops. taken: phone clips that are in
    the film anyway (opening, includes); they count for their stops.
    """
    def one_stop(a: dict, b: dict) -> bool:
        return a["time"] is not None and b["time"] is not None and abs(a["time"] - b["time"]) <= _STOP_SEC

    everyone = [*taken, *clips]
    other = [s for a, b in itertools.combinations(everyone, 2)
             if not one_stop(a, b) and np.isfinite(s := _alike(a, b))]
    different = float(np.percentile(other, 25)) if len(other) >= 20 else -np.inf
    chosen: list[dict] = []
    for c in clips:
        there = [*taken, *chosen]
        if len(there) >= room:
            break
        near = [x for x in there if one_stop(c, x)]
        if any(x["source"] == c["source"] for x in there) or len(near) > 1:
            continue
        if not near or _alike(c, near[0]) < different:
            chosen.append(c)
    return chosen


# ── The plan ──────────────────────────────────────────────────────────────────

def day_position(times: list[float]):
    """f(t): which part of the day's footage was recorded before t, 0-1."""
    ts = np.sort(np.array([t for t in times if t is not None], float))
    if len(ts) < 2 or ts[-1] - ts[0] < 1:
        return lambda t: 0.5
    return lambda t: float(np.interp(t, ts, np.linspace(0, 1, len(ts))))


def _fit_mood(clip: dict, energy: float, gps_weight: float) -> float:
    """How well a clip suits the music: riding when loud, views when calm."""
    ride = [(clip.get("action_n"), 1.0), (clip.get("motion_n"), 0.5), (clip.get("gps_n"), gps_weight)]
    ride = [(v, w) for v, w in ride if v is not None and v == v and w > 0]
    drive = sum(v * w for v, w in ride) / sum(w for _, w in ride) if ride else 0.5
    view = clip.get("scenic_n")
    view = 0.5 if view is None or view != view else view
    return energy * drive + (1 - energy) * view


def plan_film(slots: list[dict], clips: list[dict], w: dict, included: set[str] = frozenset(),
              max_cam_run: int = 2, cam_pattern: list | None = None, same_moment_sec: float = 15.0,
              neighbour_gap_sec: float = 180.0, gps_weight: float = 0.0,
              rounds: int | None = None, seed: int = 0, n_open: int = 0,
              same: np.ndarray | None = None, uniform: set[str] = frozenset()) -> list[int]:
    """
    Choose a clip for every slot, looking at the whole film at once.
    slots: in film order; {"start", "duration", "energy", "level"}, plus "fixed" =
    index into clips for a slot that is already decided (photo, phone clip).
    clips: {"scene", "duration", "camera", "source", "q_t", "q", "time", "end",
    "static", "emb", ...}; camera None = photo. Clips outside "fixed" with
    "reserved" set are not used. The first n_open slots are the opening: decided
    already, and outside the order of the day.
    same: same_place() of the clips; a place gets PLACE_SHOTS shots, PLACE_GAP_SEC
    apart. uniform: cameras that get _UNIFORM_SHARE of the film at most, with a
    different background in every shot; the others may then run one shot longer.
    Returns clip indices, one per slot. Needs at least as many usable clips as
    free slots. Same input, same result.
    """
    n, m = len(slots), len(clips)
    fixed = {i: s["fixed"] for i, s in enumerate(slots) if s.get("fixed") is not None}
    free = [i for i in range(n) if i not in fixed]
    opening = np.arange(n) < n_open
    finale = np.arange(n) >= n - min(_FINALE_SHOTS, max(1, n // 6))

    # Clip against slot
    time = np.array([np.nan if c.get("time") is None else c["time"] for c in clips], float)
    end = np.array([np.nan if c.get("end") is None else c["end"] for c in clips], float)
    known = np.isfinite(time)
    where = day_position([t for t, c in zip(time[known], np.array(clips, object)[known])
                          if not c.get("reserved")])
    pos = np.array([where(t) if k else np.nan for t, k in zip(time, known)])
    t0, t1 = slots[min(n_open, n - 1)]["start"], slots[-1]["start"]
    riding = np.array([c["camera"] if c["camera"] and not c.get("reserved") else "" for c in clips])
    alone = np.array([bool(known[k] and riding[k]) and not np.any(
        (np.abs(time - time[k]) < _ALONE_SEC) & (riding != "") & (riding != riding[k])) for k in range(m)])
    fits: dict[tuple, float] = {}
    unary = np.zeros((n, m))
    for i, s in enumerate(slots):
        if i in fixed:
            continue
        gain = max(w["w_finale"] if finale[i] else 1.0,
                   w["w_loud"] if s["level"] == "loud" else 1.0)
        want_cam = cam_pattern[free.index(i) % len(cam_pattern)] if cam_pattern else None
        at = (s["start"] - t0) / (t1 - t0) if t1 > t0 else 0.5
        for k, c in enumerate(clips):
            if c.get("reserved"):
                unary[i, k] = -np.inf
                continue
            key = (k, round(s["duration"], 1))
            if key not in fits:
                fits[key] = best_window(c, s["duration"], w["worst_frame_share"])[0]
            v = gain * fits[key] + w["w_mood"] * _fit_mood(c, s["energy"], gps_weight)
            if known[k]:
                off = abs(pos[k] - at)
                if finale[i]:      # any of the late ones, or they could not be the best
                    off = 0.2 * off + max(0.0, _LATE_PART - pos[k])
                v -= w["chron_weight"] * off / 0.1
            if want_cam and c["camera"] != want_cam and not alone[k]:
                v -= 1.0
            if c["duration"] < s["duration"] - 0.02:
                v -= _CONFLICT
            if c.get("static") and c["scene"] not in included:
                v -= _STATIC
            unary[i, k] = v

    # Clip against clip
    with np.errstate(invalid="ignore"):
        apart = np.abs(time[:, None] - time[None, :])
        gap = np.maximum(time[:, None] - end[None, :], time[None, :] - end[:, None])
        clash = (apart < same_moment_sec) | (gap < 0)
        late = time[:, None] - time[None, :] - _ORDER_SLACK_SEC      # row plays before column
        order, order_last = (np.where(x > 0, w["w_order"] * (0.5 + x / 3600), 0.0)
                             for x in (late, late - _FINALE_SLACK_SEC))
        # A photo or phone clip has its place already: without a limit one taken late
        # at night would drag all the shots after it towards the night.
        for x in (order, order_last):
            for part in (np.s_[list(fixed.values())], np.s_[:, list(fixed.values())]):
                x[part] = np.minimum(x[part], 0.5 * w["w_order"])
            # One moved away from its time of day says nothing about its neighbours.
            moved = [k for k in fixed.values() if clips[k].get("moved")]
            x[moved], x[:, moved] = 0.0, 0.0
        near = np.where(gap < neighbour_gap_sec,
                        1 - np.maximum(gap, 0) / max(neighbour_gap_sec, 1e-6), 0.0)
    src = np.array([c["source"] for c in clips])
    cam_ids = {c: i for i, c in enumerate(sorted({c["camera"] for c in clips if c["camera"]}))}
    cam = np.array([cam_ids.get(c["camera"], -1) for c in clips])
    same_src = (src[:, None] == src[None, :]) & (cam >= 0)[:, None]
    look = np.zeros((m, m))
    has = np.array([c.get("emb") is not None for c in clips])
    if has.sum() > 2:
        emb = np.stack([clips[i]["emb"] for i in np.flatnonzero(has)]).astype(np.float32)
        emb /= np.linalg.norm(emb, axis=1, keepdims=True) + 1e-9
        sim = emb @ emb.T
        lo, hi = np.percentile(sim[np.triu_indices(len(sim), 1)], [50, 99])
        look[np.ix_(has, has)] = np.clip((sim - lo) / max(hi - lo, 1e-6), 0, 1.5)
    always = _CONFLICT * clash + w["repeat_penalty"] * same_src + w["w_similar"] * (look > 1)
    beside = w["w_similar"] * look + w["w_neighbour_gap"] * near
    for a in (always, order, order_last, beside):
        np.fill_diagonal(a, 0.0)
    same = np.zeros((m, m), bool) if same is None else same
    crowd = same.astype(np.float32)
    starts = np.array([s["start"] for s in slots])
    close = np.abs(starts[:, None] - starts[None]) < PLACE_GAP_SEC
    dull = [np.array([c["camera"] == u for c in clips]) for u in sorted(uniform)]
    if dull:
        max_cam_run += 1
        for own in dull:
            always += _PLACE_COST / 2 * ((_likeness(clips) > _BACKGROUND) & own & own[:, None])
        np.fill_diagonal(always, 0.0)
    limit_run = len({cam[k] for k in range(m) if cam[k] >= 0 and not clips[k].get("reserved")}) > 1

    seq = np.full(n, -1)
    for i, k in fixed.items():
        seq[i] = k

    def values(i: int) -> np.ndarray:
        """Worth of every clip in slot i, given the other slots."""
        v = unary[i].copy()
        at_used = np.flatnonzero((seq >= 0) & (np.arange(n) != i))
        used = seq[at_used]
        v -= always[used].sum(0)
        nearby = crowd[used]                            # clips of the same place in the film
        shown = nearby[:, used].sum(1)
        v -= _PLACE_COST * (np.maximum(nearby.sum(0) - (PLACE_SHOTS - 1), 0)
                            + nearby[shown >= PLACE_SHOTS - 1].sum(0)
                            + nearby[close[i][at_used]].sum(0))
        for own in dull:
            if own[used].sum() >= int(_UNIFORM_SHARE * n):
                v -= _PLACE_COST * own
        rest = ~opening & (seq >= 0)
        v -= (order_last if finale[i] else order)[seq[rest & (np.arange(n) < i)]].sum(0)
        after = rest & (np.arange(n) > i)
        v -= order[:, seq[after & ~finale]].sum(1) + order_last[:, seq[after & finale]].sum(1)
        if i > 0 and seq[i - 1] >= 0:
            v -= beside[seq[i - 1]]
        if i < n - 1 and seq[i + 1] >= 0:
            v -= beside[:, seq[i + 1]]
        if limit_run:
            around = [cam[seq[j]] if 0 <= j < n and seq[j] >= 0 else -1
                      for j in range(i - max_cam_run, i + max_cam_run + 1)]
            for a in range(max_cam_run + 1):
                run = around[a:a + max_cam_run + 1]
                if any(alone[seq[i - max_cam_run + a + p]] for p, x in enumerate(run)
                       if x >= 0 and a + p != max_cam_run):
                    continue
                others = {x for p, x in enumerate(run) if a + p != max_cam_run}
                if len(others) == 1 and -1 not in others:
                    v -= _CAM_RUN * ((cam == others.pop()) & ~alone)
        v[used] = -np.inf
        return v

    def total() -> float:
        idx = np.arange(n)
        s = sum(unary[i, seq[i]] for i in free)
        s -= always[np.ix_(seq, seq)].sum() / 2
        shown = crowd[np.ix_(seq, seq)]
        s -= _PLACE_COST * (np.maximum(shown.sum(1) - (PLACE_SHOTS - 1), 0).sum()
                            + (shown * close).sum() / 2
                            + sum(max(0, own[seq].sum() - int(_UNIFORM_SHARE * n)) for own in dull))
        body, last = seq[~opening & ~finale], seq[finale & ~opening]
        s -= np.triu(order[np.ix_(body, body)], 1).sum() + order_last[np.ix_(body, last)].sum()
        s -= np.triu(order_last[np.ix_(last, last)], 1).sum()
        s -= beside[seq[idx[:-1]], seq[idx[1:]]].sum()
        if limit_run:
            c = cam[seq]
            s -= _CAM_RUN * sum(c[i] >= 0 and len(set(c[i:i + max_cam_run + 1])) == 1
                                and not alone[seq[i:i + max_cam_run + 1]].any()
                                for i in range(n - max_cam_run))
        return float(s)

    # Includes first, each where it belongs in the day; they may only swap places.
    pinned: set[int] = set()
    for k in sorted((k for k, c in enumerate(clips)
                     if c["scene"] in included and not c.get("reserved")),
                    key=lambda k: -float(np.max(clips[k]["q"]))):
        open_slots = [i for i in free if seq[i] < 0]
        if not open_slots:
            break
        i = max(open_slots, key=lambda i: values(i)[k])
        seq[i] = k
        pinned.add(k)

    def fill(todo: list[int]) -> None:
        for i in todo:
            seq[i] = int(np.argmax(values(i)))

    def settle(todo: list[int]) -> None:
        for _ in range(6):
            moved = False
            for i in todo:
                if seq[i] in pinned:
                    continue
                v = values(i)
                k = int(np.argmax(v))
                if v[k] > v[seq[i]] + 1e-9:
                    seq[i], moved = k, True
            if not moved:
                return

    fill([i for i in free if seq[i] < 0])
    settle(free)
    rnd = random.Random(seed)
    score = total()
    for _ in range((_ROUNDS if rounds is None else rounds) if len(free) > 1 else 0):
        before = seq.copy()
        if rnd.random() < 0.3:
            i, j = rnd.sample(free, 2)
            seq[i], seq[j] = seq[j], seq[i]
            todo = [x for x in (i - 1, i, i + 1, j - 1, j, j + 1) if x in free]
        else:
            size = rnd.randint(2, min(6, len(free)))
            a = rnd.randrange(len(free) - size + 1)
            todo = free[a:a + size] if rnd.random() < 0.6 else rnd.sample(free, size)
            todo = [i for i in todo if seq[i] not in pinned]
            for i in todo:
                seq[i] = -1
            fill(rnd.sample(todo, len(todo)))
        settle(todo)
        new = total()
        if new > score + 1e-9:
            score = new
        else:
            seq[:] = before
    return seq.tolist()


def summary(edit: list[dict]) -> dict[str, float]:
    """Mean quality of the whole film and of its key parts (photos left out)."""
    shots = [e for e in edit if e.get("type") != "photo"]
    n_open = sum(1 for e in edit if e.get("opening") and e.get("type") != "photo")
    n_last = min(_FINALE_SHOTS, max(1, len(shots) // 6))

    def mean(part: list[dict]) -> float:
        q = [e["quality"] for e in part]
        return round(sum(q) / len(q), 3) if q else float("nan")
    return {"film": mean(shots), "opening": mean(shots[:n_open]),
            "loudest": mean([e for e in shots if e.get("level") == "loud"]),
            "finale": mean(shots[-n_last:])}
