"""
taste.py — pairs of short clips the user compares in Studio, and what they chose.

Everything lives in webapp/taste/, projects are only read:
  clips.jsonl    clips cut for rating        clips/<id>.mp4, frames/<id>_<n>.jpg
  pairs.jsonl    pairs in the order shown    weak.jsonl     pairs made of bans and includes
  ratings.jsonl  one line per answer or undo, written to disk before it counts
  projects/      looks and recording times of the projects the clips come from
  settings.json, features.npz, model.npz, report.json   (taste_model.py)

CLI: taste.py [prepare N] — have N unrated pairs ready; taste.py projects — list the sources
"""
from __future__ import annotations

import csv
import fcntl
import hashlib
import json
import os
import random
import secrets
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import edit_plan
import picture
from media_probe import load_motion_cache, motion_cache_lookup, motion_profile
from scene_id import is_photo, source_of

APP = Path(__file__).resolve().parent.parent
SHOT_SEC, SHORTEST_SEC = 4.0, 2.95   # some projects have clips of 3 s
FRAME_STEP_SEC = 1.5              # as in clip_scan.py, or the model would see other frames
SIZE = (960, 540)
AHEAD = 50                        # unrated pairs kept ready
SAME_PROJECT, BETTER_HALF = 0.6, 0.7
REPEAT_EVERY = 20                 # this one is an earlier pair the other way round
NEIGHBOUR_SEC = 300.0             # clips of a project this close show much the same
KEEP_RATED = 30                   # their small films stay, for undo and repeats
WEAK_PER_PROJECT = 40
_MIN_CLIPS = 20                   # projects with fewer are skipped
_BACK = ThreadPoolExecutor(4)
_BANS = ("ban", "ban-new", "exclude")


def home() -> Path:
    return Path(os.environ.get("AI_AUTOEDIT_DATA") or APP / "webapp") / "taste"


# ── Storage ───────────────────────────────────────────────────────────────────

def read_lines(path: Path) -> list[dict]:
    out = []
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:          # cut off by a restart in the middle of a write
            pass
    return out


def append_line(path: Path, entry: dict) -> None:
    """On disk when this returns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(json.dumps(entry).encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".tmp")
    part.write_text(json.dumps(data))
    part.replace(path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def ratings() -> dict[int, str]:
    """{pair: a | b | same} in the order given, without what was taken back."""
    out: dict[int, str] = {}
    for r in read_lines(home() / "ratings.jsonl"):
        if "undo" in r:
            out.pop(r["undo"], None)
        elif r.get("choice") in ("a", "b", "same"):
            out.pop(r["pair"], None)
            out[r["pair"]] = r["choice"]
    return out


def waiting(done: dict[int, str]) -> list[dict]:
    return [p for p in read_lines(home() / "pairs.jsonl") if p["id"] not in done]


def rate(pair: int, choice: str) -> None:
    done = ratings()
    if choice not in ("a", "b", "same") or pair not in {p["id"] for p in waiting(done)}:
        raise ValueError("no such pair to rate")
    append_line(home() / "ratings.jsonl", {"pair": pair, "choice": choice})


def undo() -> int | None:
    done = ratings()
    if not done:
        return None
    append_line(home() / "ratings.jsonl", {"undo": (last := list(done)[-1])})
    return last


# ── Where the clips come from ─────────────────────────────────────────────────

def projects(root: Path) -> list[Path]:
    """Every analysed project under root, without projects inside other projects
    (the same recordings analysed once more)."""
    found = sorted({a.parent for year in root.glob("20*")
                    for depth in ("*", "*/*", "*/*/*") for a in year.glob(f"{depth}/_autoframe")})
    return [p for p in found if not any(o in p.parents for o in found)]


def project_clips(work_dir: Path) -> list[dict]:
    """
    Clips of a project that may be rated: {"project", "scene", "path", "camera",
    "source", "duration" (None = unknown), "ss", "q", "better", "mark", "offset"}.
    q is the quality the film would go by today, "better" means the upper half of
    its camera, "mark" is ban | include | None.
    """
    auto = work_dir / "_autoframe"
    try:
        files = {e.name[:-4]: e.path for e in os.scandir(auto / "autocut") if e.name.endswith(".mp4")}
        scores = next(p for n in ("scene_scores_allcam.csv", "scene_scores.csv") if (p := auto / n).exists())
        rows = list(csv.DictReader(open(scores, newline="")))
    except (OSError, StopIteration):
        return []
    cameras = picture.camera_map(work_dir)
    cut = read_json(auto / "duration_cache.json", {})
    marks = read_json(auto / "manual_overrides.json", {})
    rated = (read_json(auto / "frame_scores.json") or {}).get("clips", {})
    cp = picture._project_config(work_dir)
    phones = {c.strip() for c in cp.get("music_driven", "phone_cameras", fallback="phone").split(",")}

    def num(row: dict, key: str) -> float:
        try:
            return float(row.get(key) or "nan")
        except ValueError:
            return float("nan")

    clips, frames = [], {}
    for r in rows:
        scene = r.get("scene", "")
        if (is_photo(scene) or scene.startswith("highlight-") or scene not in files     # old films
                or not np.isfinite(num(r, "score"))):
            continue
        if num(r, "avg_brightness") < cp.getfloat("music_driven", "brightness_ban", fallback=25.0):
            continue
        entry = motion_cache_lookup(rated, scene, Path(files[scene]))
        if entry and entry.get("t"):
            frames[scene] = entry
        duration = (entry or {}).get("dur") or cut.get(f"{scene}.mp4")
        if duration and duration < SHORTEST_SEC:
            continue
        source, mark = source_of(scene), marks.get(scene)
        clips.append({"project": str(work_dir), "scene": scene, "path": files[scene],
                      "camera": cameras.get(source, ""), "source": source,
                      "known": duration, "duration": duration or 2 * SHOT_SEC,
                      "score": num(r, "score"), "aesthetic": num(r, "aesthetic_score"),
                      "offset": num(r, "offset_sec"),
                      "mark": "ban" if mark in _BANS else mark if mark == "include" else None})
    edit_plan.rate_frames(clips, frames, phones, edit_plan.WEIGHTS["aesthetic_share"])
    by_camera: dict[str, list[float]] = {}
    for c in clips:
        c["q"], c["ss"] = edit_plan.best_window(c, min(SHOT_SEC, c["duration"]), edit_plan.WEIGHTS["worst_frame_share"])
        by_camera.setdefault(c["camera"], []).append(c["q"])
    middle = {k: float(np.median(v)) for k, v in by_camera.items()}
    return [{"project": c["project"], "scene": c["scene"], "path": c["path"], "camera": c["camera"],
             "source": c["source"], "duration": c["known"], "ss": c["ss"], "q": round(c["q"], 4),
             "better": c["q"] >= middle[c["camera"]], "mark": c["mark"],
             "offset": c["offset"] if np.isfinite(c["offset"]) else None} for c in clips]


def neighbours(a: dict, b: dict) -> bool:
    """Whether two clips are likely to show the same thing."""
    if a["project"] != b["project"]:
        return False
    if a["time"] is None or b["time"] is None:
        return a["source"] == b["source"]
    return abs(a["time"] - b["time"]) < NEIGHBOUR_SEC


class Pool:
    """All clips there are to choose from, read once."""

    def __init__(self, root: Path):
        found = projects(root)
        with ThreadPoolExecutor(6) as pool:
            every = list(pool.map(project_clips, found))
        self.marked = {p: c for p, c in zip(found, every) if any(x["mark"] for x in c)}
        self.clips = {p: free for p, c in zip(found, every)
                      if len(free := [x for x in c if not x["mark"]]) >= _MIN_CLIPS}
        self._info: dict[Path, dict] = {}

    def draw(self, rnd: random.Random, project: Path | None, better: bool, used: set[tuple]) -> dict | None:
        """A random unused clip: first the project, then the camera, then the clip,
        so that long trips and busy cameras do not take over."""
        if project is None:
            names = list(self.clips)
            project = rnd.choices(names, [len(self.clips[p]) ** 0.5 for p in names])[0]
        free = [c for c in self.clips[project]
                if (c["better"] or not better) and (c["project"], c["scene"]) not in used]
        if not free:
            return None
        camera = rnd.choice(sorted({c["camera"] for c in free}))
        return dict(rnd.choice([c for c in free if c["camera"] == camera]))

    def info(self, project: Path) -> dict:
        """Looks and recording times of a project, kept here and not in the project."""
        if project not in self._info:
            store = home() / "projects"
            store.mkdir(parents=True, exist_ok=True)
            name = hashlib.sha1(str(project).encode()).hexdigest()[:12]
            times = read_json(store / f"{name}.times.json")
            if times is None:
                from gps_index import recording_times
                cp = picture._project_config(project)
                offsets = {}
                for k, v in (cp.items("cam_offsets") if cp.has_section("cam_offsets") else ()):
                    try:
                        offsets[k] = float(v)
                    except ValueError:
                        pass
                times = recording_times(project, picture.camera_map(project), offsets, log=lambda line: None)
                write_json(store / f"{name}.times.json", times)
            self._info[project] = {
                "looks": picture.camera_looks(project, cache=store / f"{name}.looks.json"),
                "times": times, "config": picture._project_config(project)}
        return self._info[project]


# ── Cutting ───────────────────────────────────────────────────────────────────

def _motion(clip: dict) -> float:
    known = motion_cache_lookup(load_motion_cache(Path(clip["project"]) / "_autoframe/motion_cache.json"),
                                clip["scene"], Path(clip["path"]))
    return known["lvl"] if known else motion_profile(Path(clip["path"]), duration=clip["duration"])[1]


def _cut(clip: dict, info: dict, film: bool = True) -> dict | None:
    """Cut the small film and the frames to rate; None when it is no use: too
    short, unreadable, or a tunnel or night."""
    from color_correct import chain_from_cp
    path, cp = clip["path"], info["config"]
    if clip["duration"] is None:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                            "csv=p=0", path], capture_output=True, text=True)
        try:
            clip["duration"] = float(r.stdout)
        except ValueError:
            return None
        clip["ss"] = round(max(0.0, (clip["duration"] - SHOT_SEC) / 2), 3)
    length = min(SHOT_SEC, clip["duration"])
    if length < SHORTEST_SEC:
        return None
    new = secrets.token_hex(8)
    for d in ("clips", "frames"):
        (home() / d).mkdir(parents=True, exist_ok=True)
    out, frames = home() / "clips" / f"{new}.mp4", home() / "frames"
    crop = cp.get("cam_crop_16x9", clip["camera"] or "-", fallback="").strip() in ("1", "true", "yes")
    sdr = picture.sdr_vf(path)
    shown = picture.shot_vf(path, *SIZE, look=info["looks"].get(clip["camera"]), crop=crop,
                            sliders=chain_from_cp(cp), exact="fps=30")
    motion = _BACK.submit(_motion, clip)
    r = subprocess.run(
        ["nice", "-n", "15", "ffmpeg", "-y", "-v", "error", "-hwaccel", "cuda", "-ss", f"{clip['ss']:.3f}",
         "-t", f"{length:.3f}", "-i", path,
         *(["-map", "0:v:0", "-vf", shown, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-threads", "4", "-g", "30", "-movflags", "+faststart", "-map_metadata", "-1", str(out)] if film else []),
         "-map", "0:v:0", "-vf", f"fps=1/{FRAME_STEP_SEC},scale=960:-2" + (f",{sdr}" if sdr else ""),
         "-q:v", "4", str(frames / f"{new}_%d.jpg")], capture_output=True)
    stills = sorted(frames.glob(f"{new}_*.jpg"))
    if r.returncode or len(stills) < 2 or any(picture.is_dark(picture.read_small(s)) for s in stills):
        for f in (out, *stills):
            f.unlink(missing_ok=True)
        return None
    begun = info["times"].get(clip["source"])
    return {"id": new, **{k: clip[k] for k in ("project", "scene", "camera", "source", "ss", "q")},
            "dur": round(length, 3), "motion": round(float(motion.result()), 3),
            "time": begun + clip["offset"] + clip["ss"] if begun and clip["offset"] is not None else None}


def _next_pair(pool: Pool, rnd: random.Random, number: int, pairs: list[dict], used: set[tuple]) -> dict | None:
    """Cut the next pair, or repeat an earlier one the other way round."""
    if number % REPEAT_EVERY == 0:
        early = [p for p in pairs[-REPEAT_EVERY + 1:-7] if "repeats" not in p]
        if early:
            p = rnd.choice(early)
            return {"id": number, "a": p["b"], "b": p["a"], "repeats": p["id"]}
    for _ in range(40):
        better = rnd.random() < BETTER_HALF
        a = pool.draw(rnd, None, better, used)
        if a is None:
            continue
        home_project = Path(a["project"])
        if rnd.random() < SAME_PROJECT:
            other = home_project
        else:
            names = [p for p in pool.clips if p != home_project]
            other = rnd.choices(names, [len(pool.clips[p]) ** 0.5 for p in names])[0] if names else home_project
        b = pool.draw(rnd, other, better, used | {(a["project"], a["scene"])})
        if b is None:
            continue
        for c in (a, b):
            begun = pool.info(Path(c["project"]))["times"].get(c["source"])
            c["time"] = begun + c["offset"] if begun and c["offset"] is not None else None
        if neighbours(a, b):
            continue
        used |= {(c["project"], c["scene"]) for c in (a, b)}
        with ThreadPoolExecutor(2) as two:
            cut = list(two.map(lambda c: _cut(c, pool.info(Path(c["project"]))), (a, b)))
        if all(cut):
            for c in cut:
                append_line(home() / "clips.jsonl", c)
            return {"id": number, "a": cut[0]["id"], "b": cut[1]["id"]}
        for c in filter(None, cut):
            _forget(c["id"])
    return None


def _forget(clip_id: str) -> None:
    (home() / "clips" / f"{clip_id}.mp4").unlink(missing_ok=True)
    for f in (home() / "frames").glob(f"{clip_id}_*.jpg"):
        f.unlink()


def _next_weak(pool: Pool, rnd: random.Random, used: set[tuple]) -> bool:
    """One more comparison from a ban or an include: against an unmarked clip of
    the same camera. False when there are no more."""
    done = {}
    for w in read_lines(home() / "weak.jsonl"):
        done.setdefault(w["project"], set()).add(w["scene"])
    for project, clips in pool.marked.items():
        seen = done.get(str(project), set())
        if len(seen) >= WEAK_PER_PROJECT:
            continue
        todo = [c for c in clips if c["mark"] and c["scene"] not in seen]
        if not todo:
            continue
        marked = dict(rnd.choice(todo))
        free = [c for c in clips if not c["mark"] and c["camera"] == marked["camera"]
                and (c["project"], c["scene"]) not in used]
        entry = {"project": str(project), "scene": marked["scene"]}
        if free:
            plain = dict(rnd.choice(free))
            used.add((plain["project"], plain["scene"]))
            cut = [_cut(c, pool.info(project), film=False) for c in (marked, plain)]
            if all(cut):
                for c in cut:
                    append_line(home() / "clips.jsonl", c)
                ids = [c["id"] for c in cut]
                entry |= dict(zip(("a", "b"), ids if marked["mark"] == "include" else ids[::-1]))
            else:
                for c in filter(None, cut):
                    _forget(c["id"])
        append_line(home() / "weak.jsonl", entry)       # a is the better one; without a, b: no use
        return True
    return False


def prepare(pool: Pool, ahead: int = AHEAD, stop=lambda: False, weak: bool = True) -> None:
    """Keep `ahead` unrated pairs ready, and turn bans and includes into comparisons
    in between. stop() is asked before each one."""
    rnd = random.Random()
    lock = home() / "prepare.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        clips = read_lines(home() / "clips.jsonl")
        used = {(c["project"], c["scene"]) for c in clips}
        while not stop() and pool.clips:
            done, pairs = ratings(), read_lines(home() / "pairs.jsonl")
            if sum(p["id"] not in done for p in pairs) >= ahead:
                if weak and _next_weak(pool, rnd, used):
                    continue
                break
            pair = _next_pair(pool, rnd, max((p["id"] for p in pairs), default=0) + 1, pairs, used)
            if pair is None:
                break
            append_line(home() / "pairs.jsonl", pair)
            _tidy()


def _tidy() -> None:
    """Drop the small films nobody will be shown again; their frames stay."""
    done = ratings()
    late = set(list(done)[-KEEP_RATED:])
    keep = {p[k] for p in read_lines(home() / "pairs.jsonl")
            if p["id"] not in done or p["id"] in late for k in ("a", "b")}
    for f in (home() / "clips").glob("*.mp4"):
        if f.stem not in keep:
            f.unlink()


if __name__ == "__main__":
    import sys
    pool = Pool(Path("/data"))
    if sys.argv[1:2] == ["prepare"]:
        prepare(pool, int(sys.argv[2]), weak="--weak" in sys.argv)
        print(f"{len(waiting(ratings()))} pairs ready")
    else:
        for p, clips in pool.clips.items():
            cams: dict[str, int] = {}
            for c in clips:
                cams[c["camera"] or "-"] = cams.get(c["camera"] or "-", 0) + 1
            print(f"{p}\t{len(clips)}\t" + ", ".join(f"{k} {v}" for k, v in sorted(cams.items())))
