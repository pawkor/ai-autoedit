#!/usr/bin/env python3
"""events_scan.py WORK_DIR — the last step of Analyze: the events of the day.

A local vision model describes a shot about every STEP_SEC of the day, day_events.py makes a
list of what was special out of that, and the model then says of the clips and photos around
each event whether they show it. Leaves events.json; clips that are missing are listed there
under "cut" and made by clip_scan.py (phase "events"). Everything the model said is kept in
event_notes.json, so that only new recordings are looked at again."""
import configparser
import csv
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np

import day_events
import frame_store
import gravel
import picture
import places
from cameras import CAMERA_360, film_roles, project_cameras, recordings
from gps_index import _clip_duration, build_gps_index, position_at
from media_probe import motion_cache_fingerprint, photo_epoch
from scene_id import is_photo, source_of
from shot_model import Model, ModelError, missing, prompt_id

ROOT = Path(__file__).resolve().parent.parent
NOTES = "event_notes.json"
STEP_SEC = 120.0
SHOT_SEC = 9.0              # what the frames of one shot span
FRAMES = 4
WIDTH = 960
HINTED = 5                  # clips of a kind that hints() adds to the even shots
HINT_APART_SEC = 300.0
HINT_SEC = 4.0              # what the frames of such a shot span
PHOTOS = 40                 # looked at, at most
LIMIT_SEC = 30 * 60.0       # for the whole step
AROUND_SEC = 45.0           # an event's clips may be from so long before or after it
LOOKS = 8                   # clips tried for one event
CUTS = 2                    # and moments without a clip
ENOUGH = 3                  # that show it, then the search ends
SHOWS = 2                   # clearly recognisable, see shot_model
FAILURES = 3                # answers in a row that could not be used


def load_config(work_dir: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.read([ROOT / "config.ini", work_dir / "config.ini"])
    return cp


def is_on(cp: configparser.ConfigParser) -> bool:
    return cp.getboolean("events", "enabled", fallback=True)


def programs(cp: configparser.ConfigParser) -> tuple[Path, Path]:
    """(llama-server, weights) from [events]."""
    return tuple(Path(os.path.expanduser(cp.get("events", key, fallback=default))) for key, default in (
        ("server", "/opt/llama/llama-server"),
        ("model", "~/.cache/ai-autoedit/models/qwen3.5-9b-q4_k_m.gguf")))


# ── what to look at ──────────────────────────────────────────────────────────

def middles(dur: float, step: float = STEP_SEC) -> list[float]:
    """Evenly spread moments of a recording, one at least."""
    n = max(1, round(dur / step))
    return [round((i + 0.5) * dur / n, 1) for i in range(n)]


def spots(middle: float, dur: float, span: float = SHOT_SEC) -> list[float]:
    """Times of the frames of a shot."""
    span = min(span, 0.8 * dur)
    first = min(max(middle - span / 2, 0.1 * dur if dur < 2 * span else 0.0), dur - span)
    return [round(first + span * i / (FRAMES - 1), 2) for i in range(FRAMES)]


def shots_of_day(files: dict[str, Path], camera_of: dict[str, str], roles: list[str], phones: set[str],
                 epochs: dict[str, float], length, clips: list[dict]) -> list[dict]:
    """
    {"source", "camera", "file", "at", "epoch", "extra"} of every shot to describe: the
    camera that looks ahead every STEP_SEC, the next ones only where none before them ran,
    360 footage by its clips. Phone clips all, as "extra".
    """
    shots: list[dict] = []
    for cam in roles:
        phone, ran = cam in phones, [s["epoch"] for s in shots]
        if cam == CAMERA_360:
            found = [(c["epoch"] + c["dur"] / 2, c["source"], c["path"], c["dur"] / 2, c["dur"]) for c in clips if c["camera"] == cam]
        else:
            found = []
            for name, f in files.items():
                if camera_of.get(name) == cam and name in epochs and (dur := length(f)) > 1:
                    found += [(epochs[name] + t, name, f, t, dur) for t in middles(dur)]
        for epoch, name, f, t, dur in sorted(found, key=lambda x: x[0]):
            if phone or all(abs(epoch - o) >= 0.75 * STEP_SEC for o in ran):
                shots.append({"source": name, "camera": cam, "file": f, "t": t, "at": spots(t, dur), "epoch": epoch, "extra": phone})
                if cam == CAMERA_360:
                    ran.append(epoch)
    return sorted(shots, key=lambda s: s["epoch"])


def hints(clips: list[dict], embeddings: dict[str, np.ndarray], texts: dict[str, np.ndarray]) -> list[tuple[dict, float]]:
    """[(clip, second of it)] that look like one of day_events.HINTS more than like an ordinary
    road, the best HINTED of each kind from different moments. texts: {kind: rows}, "" = the
    ordinary road."""
    frames = {}
    for c in clips:
        if len(x := np.asarray(embeddings.get(c["scene"], ()), np.float32)):
            frames[c["scene"]] = x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-6)
    plain = {n: (x @ texts[""].T).max(1) for n, x in frames.items()}
    found: list[tuple[dict, float]] = []
    for kind in sorted(texts.keys() - {""}):
        by_frame = {n: (x @ texts[kind].T).max(1) - plain[n] for n, x in frames.items()}
        like = {n: float(np.sort(v)[-2:].mean()) for n, v in by_frame.items()}
        mine: list[dict] = []
        for c in sorted((c for c in clips if like.get(c["scene"], 0) > 0), key=lambda c: -like[c["scene"]]):
            if len(mine) < HINTED and all(abs(c["epoch"] - o["epoch"]) > HINT_APART_SEC for o in mine):
                mine.append(c)
        for c in mine:
            at = (int(by_frame[c["scene"]].argmax()) + 0.5) / len(by_frame[c["scene"]]) * c["dur"]
            if all(abs(c["epoch"] + at - o["epoch"] - t) > SHOT_SEC / 2 for o, t in found):
                found.append((c, at))
    return sorted(found, key=lambda x: x[0]["epoch"])


def frames_of(file: Path, at: list[float], ffmpeg: str, ffprobe: str) -> list[bytes]:
    """JPEGs, the longer side WIDTH; [] when one of them cannot be read."""
    vf = ",".join(x for x in (picture.sdr_vf(str(file), ffprobe),
                              f"scale='if(gt(iw,ih),{WIDTH},-2)':'if(gt(iw,ih),-2,{WIDTH})':flags=area,format=yuvj420p") if x)
    out = []
    for t in at:
        r = subprocess.run([ffmpeg, "-v", "error", "-threads", "2", "-ss", f"{t:.2f}", "-i", str(file), "-frames:v", "1",
                            "-vf", vf, "-q:v", "2", "-f", "mjpeg", "-"], stdin=subprocess.DEVNULL, capture_output=True)
        if not r.stdout:
            return []
        out.append(r.stdout)
    return out


def photo_frame(file: Path) -> list[bytes]:
    import io

    from PIL import Image, ImageOps
    try:
        with Image.open(file) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((WIDTH, WIDTH))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=90)
        return [out.getvalue()]
    except OSError:
        return []


def light_of(pictures: list[bytes]) -> float:
    import cv2
    return round(float(np.mean([cv2.imdecode(np.frombuffer(p, np.uint8), 0).mean() for p in pictures])), 1)


# ── what the model said ──────────────────────────────────────────────────────

class Notes:
    """event_notes.json: descriptions by recording, second looks by clip."""

    def __init__(self, auto_dir: Path, key: str):
        self.path, self.key, self.used = auto_dir / NOTES, key, set()
        try:
            data = json.loads(self.path.read_text())
            self.known = data["said"] if data["key"] == key else {}
        except (OSError, ValueError, KeyError, TypeError):
            self.known = {}

    @staticmethod
    def name(file: Path, at: list[float], question: str = "") -> str:
        return hashlib.sha256(json.dumps([Path(file).name, motion_cache_fingerprint(file), at, question]).encode()).hexdigest()[:24]

    def get(self, name: str) -> dict | None:
        self.used.add(name)
        return self.known.get(name)

    def put(self, name: str, answer: dict) -> None:
        self.known[name] = answer

    def save(self, whole: bool = False) -> None:
        """whole: everything was looked at, so what was not asked for is out of date."""
        said = {k: v for k, v in self.known.items() if not whole or k in self.used}
        part = self.path.with_suffix(".tmp")
        part.write_text(json.dumps({"key": self.key, "said": said}))
        part.replace(self.path)


class Looker:
    """Asks the model, started with the first question, and remembers the answers."""

    def __init__(self, notes: Notes, make_model, grab, began: float):
        self.notes, self.make_model, self.grab, self.began = notes, make_model, grab, began
        self.model, self.failed, self.asked = None, 0, 0

    def __enter__(self) -> "Looker":
        return self

    def __exit__(self, *_) -> None:
        if self.model:
            self.model.close()

    def ask(self, name: str, pictures: list[bytes], question) -> dict | None:
        """question(model, pictures) → answer; None when this one could not be answered."""
        if (known := self.notes.get(name)) is not None:
            return known
        if not pictures:
            return None
        if time.time() - self.began > LIMIT_SEC:
            raise ModelError(f"it took more than {LIMIT_SEC / 60:.0f} minutes")
        if self.model is None:
            self.model = self.make_model().__enter__()
        try:
            answer = question(self.model, pictures)
        except ModelError as e:
            self.failed += 1
            if self.failed >= FAILURES or self.model.process.poll() is not None:
                raise
            print(f"  ! one shot left out: {e}", flush=True)
            return None
        self.failed, self.asked = 0, self.asked + 1
        answer["light"] = light_of(pictures)
        self.notes.put(name, answer)
        return answer


def describe_all(shots: list[dict], look: Looker) -> list[dict]:
    """The shots with what the model says of each; those it could not describe are left out."""
    for s in shots:
        s["name"] = Notes.name(s["file"], s["at"], "photo" if s.get("photo") else "")
    todo = [s for s in shots if s["name"] not in look.notes.known]
    print(f"  {len(shots)} shots of the day to describe, {len(shots) - len(todo)} cached", flush=True)
    t0 = said = time.time()
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(look.grab, s) for s in todo]
        try:
            for n, (s, job) in enumerate(zip(todo, jobs), 1):
                clock = datetime.fromtimestamp(s["epoch"]).strftime("%H:%M")
                pictures = job.result()
                look.ask(s["name"], pictures, lambda m, p: m.describe(p, clock))
                jobs[n - 1] = None
                if n in (5, len(todo)) or time.time() - said > 15:
                    said = time.time()
                    print(f"  [{n}/{len(todo)}] shots described, about "
                          f"{max(0.0, (said - t0) / n * (len(todo) - n)) / 60:.1f} min left", flush=True)
                if n % 20 == 0:
                    look.notes.save()
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
    return [s | note for s in shots if (note := look.notes.get(s["name"]))]


# ── which clips show an event ────────────────────────────────────────────────

def show(event: dict, clips: list[dict], shots: list[dict], look: Looker) -> None:
    """Sets "clips", "photos" and "cut" of an event: what clearly shows it, the best first."""
    kind = event["kinds"][0]
    telling = [s["epoch"] for s in event["shots"] if kind in (*s["events"], s["road"], s["view"])
               ] or [s["epoch"] for s in event["shots"]] or [(event["from"] + event["to"]) / 2]
    if "top" in event:
        telling = [event["top"]]
    off = lambda t: min(abs(t - x) for x in telling)
    lo, hi = event["from"] - AROUND_SEC, event["to"] + AROUND_SEC
    about = day_events.text_of(event) if kind == "landmark" else ""
    question = day_events.SHOWN[kind]
    found: list[dict] = []

    def look_at(entry: dict, file: Path, at: list[float]) -> None:
        name = Notes.name(file, at, question + about)
        pictures = [] if name in look.notes.known else look.grab({"file": file, "at": at, "photo": "photo" in entry})
        said = look.ask(name, pictures, lambda m, p: m.check(p, question, about))
        if said and said["shows"] >= SHOWS and said["spoiled"] == "nothing" and said["light"] >= day_events.DARK * (kind != "tunnel"):
            best = at[min(said["best"], len(at)) - 1] if at else 0.0
            found.append({**entry, "shows": said["shows"], "seen": said["seen"], "best": best, "file": str(file)})

    for s in [s for s in shots if s.get("photo") and lo <= s["epoch"] <= hi][:LOOKS]:
        look_at({"photo": str(s["file"])}, s["file"], [])
    near = sorted((c for c in clips if c["epoch"] < hi and c["epoch"] + c["dur"] > lo), key=lambda c: off(c["epoch"] + c["dur"] / 2))
    for c in near[:LOOKS]:
        if sum("scene" in f for f in found) >= ENOUGH:
            break
        look_at({"scene": c["scene"], "source": c["source"], "view": c["view"], "start": c["start"]},
                c["path"], spots(c["dur"] / 2, c["dur"], c["dur"]))
    if not any("scene" in f for f in found):
        from_road = [s for s in event["shots"] if not s.get("photo") and s["camera"] != CAMERA_360]
        for s in sorted(from_road, key=lambda s: off(s["epoch"]))[:CUTS]:
            look_at({"cut": s["source"]}, s["file"], s["at"])
            if any("cut" in f for f in found):
                break
    found.sort(key=lambda f: -f["shows"])
    event["photos"] = [{"path": f["photo"], "shows": f["shows"]} for f in found if "photo" in f]
    event["cut"] = [{"source": f["cut"], "ts": f["best"], "shows": f["shows"]} for f in found if "cut" in f]
    event["clips"] = [{"scene": f["scene"], "at": [f["source"], round(f["start"] + f["best"], 2)], "view": f["view"],
                       "shows": f["shows"]} for f in found if "scene" in f]
    event["best"] = found[0] if found else None


def number_cuts(events: list[dict], old: list[dict], dur: float) -> dict[str, dict]:
    """{scene: {"source", "ts", "dur"}} of the clips to be cut; adds them to the clips of
    their events. A moment that was cut before keeps its name."""
    before = {(c["source"], c["ts"]): scene for scene, c in old.items()}
    taken, cuts = set(old), {}
    for e in events:
        for c in e.pop("cut", ()):
            scene = before.get((c["source"], c["ts"]))
            if scene is None:
                n = day_events.FIRST_NUMBER
                while (scene := f"{c['source']}-clip-{n:03d}") in taken:
                    n += 1
            taken.add(scene)
            cuts[scene] = {"source": c["source"], "ts": c["ts"], "dur": dur}
            e["clips"].append({"scene": scene, "at": [c["source"], c["ts"]], "view": "", "shows": c["shows"]})
    return cuts


def thumbnail(event: dict, folder: Path, grab) -> str:
    """A picture of an event for the list in Studio."""
    best = event.get("best")
    if not best and event["shots"]:
        s = event["shots"][len(event["shots"]) // 2]
        best = {"file": str(s["file"]), "best": s["at"][1] if s["at"] else 0.0, **({"photo": 1} if s.get("photo") else {})}
    if not best:
        return ""
    name = hashlib.sha256(json.dumps([best["file"], best["best"]]).encode()).hexdigest()[:16] + ".jpg"
    if not (folder / name).exists():
        pictures = grab({"file": Path(best["file"]), "at": [best["best"]], "photo": "photo" in best})
        if not pictures:
            return ""
        import cv2
        im = cv2.imdecode(np.frombuffer(pictures[0], np.uint8), 1)
        k = 320 / im.shape[1]
        folder.mkdir(exist_ok=True)
        cv2.imwrite(str(folder / name), cv2.resize(im, None, fx=k, fy=k, interpolation=cv2.INTER_AREA))
    return f"{folder.name}/{name}"


# ── the step ─────────────────────────────────────────────────────────────────

def read_clips(auto_dir: Path, camera_of: dict[str, str], epochs: dict[str, float], darkest: float) -> list[dict]:
    """The clips of the pool that a film can use, those cut for events before left out."""
    try:
        lengths = json.loads((auto_dir / "duration_cache.json").read_text())
    except (OSError, ValueError):
        lengths = {}
    scores = next((f for f in (auto_dir / "scene_scores_allcam.csv", auto_dir / "scene_scores.csv") if f.exists()), None)
    if scores is None:
        return []
    clips = []
    with open(scores, newline="") as f:
        for r in csv.DictReader(f):
            scene, path = r["scene"], auto_dir / "autocut" / f"{r['scene']}.mp4"
            source = source_of(scene)
            try:
                start, dur = float(r["offset_sec"]), float(lengths[f"{scene}.mp4"])
                dark = float(r.get("avg_brightness") or "nan") < darkest
            except (KeyError, ValueError):
                continue
            if is_photo(scene) or day_events.is_cut(scene) or dark or source not in epochs or not path.exists():
                continue
            clips.append({"scene": scene, "source": source, "camera": camera_of.get(source, ""), "view": r.get("view") or "",
                          "start": start, "dur": dur, "epoch": epochs[source] + start, "path": path})
    return clips


def gravel_measure(saved: dict):
    """f(shot) → whether gravel.py measured gravel there, None where it did not look."""
    files = {n: (np.array(f["t"]), gravel._median(np.array(f["gravel"], float), gravel.SMOOTH))
             for n, f in saved.get("files", {}).items() if f["t"]}

    def at(shot: dict) -> bool | None:
        if shot["source"] not in files or shot.get("photo"):
            return None
        t, value = files[shot["source"]]
        i = int(np.abs(t - shot["t"]).argmin())
        return bool(value[i] >= gravel.GRAVEL) if abs(t[i] - shot["t"]) <= 2 * gravel.STEP_SEC else None
    return at


def scan(work_dir: Path, photos: list[Path], cp: configparser.ConfigParser) -> None:
    auto_dir, began = work_dir / "_autoframe", time.time()
    server, weights = programs(cp)
    if why := missing(server, weights):
        raise ModelError(why)
    ffmpeg, ffprobe = (os.path.expanduser(cp.get("paths", x, fallback=x)) for x in ("ffmpeg", "ffprobe"))
    files = recordings(work_dir)
    epochs = gravel.clock(work_dir, ffprobe)
    try:
        with open(auto_dir / "camera_sources.csv") as f:
            camera_of = {r["source"]: r["camera"] for r in csv.DictReader(f)}
    except (OSError, KeyError):
        camera_of = {n: f.parent.name for n, f in files.items()}
    listed = project_cameras(work_dir)
    cams = [c for c in listed if c in camera_of.values()] + sorted(set(camera_of.values()) - set(listed))
    phones = {c.strip().lower() for c in cp.get("music_driven", "phone_cameras", fallback="phone").split(",")}
    phones = {c for c in cams if c.lower() in phones}
    if phones >= set(cams):
        phones = set()
    clips = read_clips(auto_dir, camera_of, epochs, float(cp.get("music_driven", "brightness_ban", fallback="") or 25))
    with ThreadPoolExecutor(8) as pool:
        lengths = dict(zip(files.values(), pool.map(lambda f: _clip_duration(f, ffprobe), files.values())))
    shots = shots_of_day(files, camera_of, list(film_roles(cams, phones)), phones, epochs, lengths.get, clips)
    try:
        with np.load(auto_dir / day_events.HINT_TEXTS) as z:
            texts, model = {k[5:]: z[k] for k in z.files if k.startswith("text ")}, str(z["model"])
        eyes = [c for c in clips if c["camera"] not in {*phones, CAMERA_360}]
        for c, at in hints(eyes, frame_store.load(auto_dir, model), texts):
            file, t = files[c["source"]], round(c["start"] + at, 1)
            shots.append({"source": c["source"], "camera": c["camera"], "file": file, "t": t, "epoch": c["epoch"] + at,
                          "at": spots(t, lengths[file], HINT_SEC), "extra": True})
    except (OSError, KeyError, ValueError):
        pass                                # an earlier Analyze: the even shots are enough
    riding = [s["epoch"] for s in shots if not s["extra"]]
    if not riding:
        raise ModelError("no recording with a known time")
    for p in photos[::max(1, -(-len(photos) // PHOTOS))]:
        if (t := photo_epoch(p)) is not None:
            shots.append({"source": p.stem, "camera": "", "file": p, "t": 0.0, "at": [], "epoch": t, "extra": True, "photo": True})
    shots = sorted((s for s in shots if min(riding) - 86400 < s["epoch"] < max(riding) + 86400), key=lambda s: s["epoch"])

    def grab(s: dict) -> list[bytes]:
        return photo_frame(s["file"]) if s.get("photo") else frames_of(s["file"], s["at"], ffmpeg, ffprobe)

    saved = gravel.read(auto_dir)
    ride = gravel.ride_of(saved, epochs) if cp.getboolean("music_driven", "climb_story", fallback=True) else {"why": "off"}
    index = build_gps_index(work_dir, ffprobe=ffprobe, read_new=False, log=lambda line: None)
    points = day_events.track_points(index)
    old = day_events.read(auto_dir)
    gone = [e for e in old.get("events", ()) if e.get("removed")]
    notes = Notes(auto_dir, prompt_id(weights))
    with Looker(notes, lambda: Model(server, weights, lambda line: print(line, flush=True)), grab, began) as look:
        try:
            told = describe_all(shots, look)
            day_events.mark(told, gravel_measure(saved), position_at(index))
            tried = day_events.find(told, None if "why" in ride else ride, points,
                                    places.near(day_events.high_points(points)))
            events: list[dict] = []
            for n, e in enumerate(tried, 1):
                if len(events) == day_events.MOST:
                    break
                if any(day_events.same_event(e, g) for g in gone):
                    continue
                if e.get("climb"):
                    e |= {"clips": [], "photos": [], "best": None}
                else:
                    show(e, clips, told, look)
                    print(f"  [{n}/{len(tried)}] looking closer: {day_events.label(e)}: "
                          f"{len(e['clips']) + len(e['photos']) + len(e['cut'])} shot(s) show it", flush=True)
                    if e["known_by"][0] == "picture" and not (e["clips"] or e["photos"] or e["cut"]):
                        continue            # nobody would recognise it, or the model was wrong
                events.append(e)
        except BaseException:
            notes.save()
            raise
    cuts = number_cuts(events, old.get("cut", {}), float(cp.get("events", "clip_sec", fallback="") or 10))
    listing = []
    for e in events:
        first = e["shots"][0] if e["shots"] else {"source": "gps", "t": round(e["from"])}
        listing.append({
            "id": f"{e['kinds'][0].replace(' ', '-')}-{first['source']}-{first['t']:.0f}",
            **{k: e[k] for k in ("kinds", "from", "to", "known_by", "score", "clips", "photos")},
            **{k: e[k] for k in ("name", "alt", "climb", "bends") if e.get(k)},
            "text": day_events.text_of(e), "picture": thumbnail(e, auto_dir / "event_pictures", grab)})
    day_events.write(auto_dir, {"events": listing + gone, "cut": cuts})
    kept = {Path(e["picture"]).name for e in listing + gone if e.get("picture")}
    for f in (auto_dir / "event_pictures").glob("*.jpg"):
        if f.name not in kept:
            f.unlink()
    notes.save(whole=True)
    print(f"  {len(listing)} event(s), {look.asked} question(s) to the model, {time.time() - began:.0f}s", flush=True)
    for e in listing:
        print(f"    {day_events.label(e)}: {e['text']}" + f" ({', '.join(e['known_by'])})", flush=True)


def main() -> int:
    work_dir = Path(sys.argv[1])
    cp = load_config(work_dir)
    print("Events of the day:", flush=True)
    try:
        photos = [Path(p) for p in json.loads(os.environ.get("PHOTOS") or "[]")]
        scan(work_dir, [p for p in photos if p.exists()], cp)
    except ModelError as e:
        earlier = "the earlier list stays" if day_events.read(work_dir / "_autoframe") else "there is no list"
        again = "" if missing(*programs(cp)) else " Run Analyze again to make it: what is ready is cached."
        print(f"{day_events.FAILED} {earlier}, {e}.{again}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
