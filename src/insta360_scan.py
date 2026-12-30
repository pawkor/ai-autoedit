#!/usr/bin/env python3
"""insta360_scan.py — 360° footage → auto-reframed clips for the pool.

Pipeline (per project with a 360/ subdir of Insta360 X-series recordings):
  A. scan     LRV (dual-fisheye preview): where ahead is, where the bike and
              the rider are (bike_view) → rear, left and right view every
              --interval s → SigLIP2 scores with [clip_prompts]  (GPU)
  B. select   per file: the best moments of each view, min time gap
  C. stitch   MediaSDKTest: ONE invocation per VID _00_/_10_ pair exporting
              the frames of ALL selected windows as jpg (FlowState,
              optflow). The SDK seeks — cost
              scales with window count, not file length.
  D. assemble per window: how the bike sits in every stitched frame
              (attitude), rear view locked to it, side views tracking
              within their limits → NVENC clip
              + AAC audio from the source .insv; creation_time metadata
              = source start + window offset.
  E. merge    scene_scores_allcam.csv, camera_sources.csv (camera="360"),
              duration_cache.json, frames/{scene}.jpg.

The Insta360 MediaSDK is a licensed, user-supplied dependency (EULA forbids
redistribution): [paths] insta360_mediasdk in config.ini must point at the
MediaSDKTest binary. Nothing from the SDK ships with this repo.

Caches in _autoframe/insta360/: raw scores per LRV (interval/views/prompts
hash) and done/{recording}.json with the moment, view and settings of every
clip. A clip whose settings still hold stays; only the others are stitched.

Usage:
  python3 insta360_scan.py <work_dir> [--interval 2] [--clip-dur 6] [--min-gap 30]
      [--clips "rear 4, left 2, right 2"] [--jobs 3] [--accel auto]
      [--stitch-size 5760x2880] [--clip-size 2560x1440]
  The last five default to [insta360] clips, jobs, accel, stitch_size, clip_size.
"""
import argparse
import configparser
import csv
import functools
import hashlib
import io
import itertools
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import bike_view
import frame_store
import picture
import gravel
import roadside
from cameras import CAMERA_360, SUFFIX_360, source_name
from media_probe import (INSV_EXT, creation_epoch, motion_cache_fingerprint,
                         parse_creation_time)
from scene_id import source_of
from scene_marks import POSITIONS_FILE, RENAMED_FILE, rename_slots

MODEL = "ViT-SO400M-16-SigLIP2-384"
PRETRAINED = "webli"
VIEW_W, VIEW_H = 480, 270
PANO_W, PANO_H = 1024, 512   # of the scan, a little more than the LRV holds
LRV_ROLL = 90            # sideways bike mount; SDK output is gyro-levelled,
                         # the roll only matters for the cheap LRV scan
LRV_EQUIRECT = f"v360=input=dfisheye:output=e:ih_fov=190:iv_fov=190:roll={LRV_ROLL}"
STITCH_SIZE = "5760x2880"
CLIP_SIZE = "2560x1440"
CLIPS = "rear 4, left 2, right 2"
# How a clip gets its view out of the stitched picture. A change here makes every
# clip again: 1 = scan directions taken as they are and a picture 11% too tall,
# 2 = eight fixed directions, 3 = rear, left and right by where the rider is.
VIEW = 3
BATCH = 64
SMALLEST_BATCH = 4       # pictures scored at once when the card is short of memory
EXTRA_NEG = [
    "close-up of a motorcycle helmet blocking most of the view",
    "back of a motorcyclist filling the frame, scenery obscured",
    # User (2026-10-01): dropped "camera pointing at the rider, road barely
    # visible" — unlike the two above, it didn't require blocking/obscuring,
    # just the rider being IN frame + road not visible, which also penalized
    # good "rider + scenery" shots with no road in view (e.g. a side/rear
    # angle showing mountains, not the road). Merely being visible is fine;
    # only blocking/filling-the-frame framing should be penalized.
    #
    # A rock wall/cliff filling the frame is worse than the helmet-blocking
    # case above, not just an equal nuisance — "extreme close-up ... filling
    # the entire frame" on purpose, so this doesn't penalize a genuinely
    # scenic rock/mountain shot with sky in frame.
    "extreme close-up of a rock wall or cliff face filling the entire frame, no sky or horizon visible",
]

REPO_ROOT = Path(__file__).resolve().parent.parent

# Hub policy (src/hf_policy.py) is applied in main(), NOT at import time:
# pipeline.py imports this module merely for the ownership manifest, and an
# import-time apply() consumed the online window / pinned offline env in the
# long-lived webapp process (audit finding).
import hf_policy


_recording = threading.local()    # .stem: which one the lines of this thread are about


def log(msg: str) -> None:
    stem = getattr(_recording, "stem", "")
    print("\n".join(f"[{stem}] {ln}" for ln in msg.strip().splitlines()) if stem else msg, flush=True)


# ── config ───────────────────────────────────────────────────────────────────

def load_cfg(work_dir: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser()
    cp.read([REPO_ROOT / "config.ini", work_dir / "config.ini"])
    return cp


def settings(cp: configparser.ConfigParser) -> dict:
    """[insta360] jobs, accel, stitch_size, clip_size, clips, forward_yaw_deg (None = measured)."""
    def size(key: str, default: str, ratio: float) -> str:
        text = cp.get("insta360", key, fallback="").strip().lower() or default
        m = re.fullmatch(r"(\d{3,5})x(\d{3,5})", text)
        if not m or int(m[1]) % 2 or int(m[2]) % 2 or abs(int(m[1]) / int(m[2]) - ratio) > 0.01:
            raise ValueError(f"[insta360] {key} = {text}: expected a size like {default}")
        return text
    jobs = cp.get("insta360", "jobs", fallback="").strip() or "3"
    if not jobs.isdigit() or not 1 <= int(jobs) <= 8:
        raise ValueError(f"[insta360] jobs = {jobs}: expected a number from 1 to 8")
    accel = cp.get("insta360", "accel", fallback="").strip().lower() or "auto"
    if accel not in ("auto", "cpu"):
        raise ValueError(f"[insta360] accel = {accel}: expected auto or cpu")
    ahead = cp.get("insta360", "forward_yaw_deg", fallback="").strip().lower()
    try:
        forward = None if ahead in ("", "auto") else float(ahead) % 360
    except ValueError:
        raise ValueError(f"[insta360] forward_yaw_deg = {ahead}: expected degrees or auto") from None
    text = cp.get("insta360", "clips", fallback="").strip().lower() or CLIPS
    clips = dict(re.findall(r"([a-z]+)\s*[ :=]\s*(\d+)", text))
    if (not set(clips) <= set(bike_view.FOV) or not any(map(int, clips.values()))
            or len(clips) != len(re.split(r"[,;]", text.strip(",; ")))):
        raise ValueError(f"[insta360] clips = {text}: expected clips per recording like {CLIPS}")
    return {"jobs": int(jobs), "accel": accel, "forward": forward, "clips": {v: int(clips.get(v, 0)) for v in bike_view.FOV},
            "stitch_size": size("stitch_size", STITCH_SIZE, 2),
            "clip_size": size("clip_size", CLIP_SIZE, 16 / 9)}


def sdk_binary(cp: configparser.ConfigParser) -> Path | None:
    raw = cp.get("paths", "insta360_mediasdk", fallback="").strip()
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = REPO_ROOT / p
    p = p.resolve()
    if p.is_file() and os.access(p, os.X_OK) and (p.parent / "models").is_dir():
        return p
    return None


def prompts(cp) -> tuple[list[str], list[str], float, str]:
    def _lines(key):
        raw = cp.get("clip_prompts", key, fallback="")
        return [l.strip() for l in raw.splitlines() if l.strip()]
    pos = _lines("positive")
    neg = _lines("negative") + EXTRA_NEG
    neg_w = cp.getfloat("clip_scan", "neg_weight", fallback=0.5)
    ph = hashlib.sha256(("\n".join(pos) + "\n---\n" + "\n".join(neg)).encode()).hexdigest()[:16]
    return pos, neg, neg_w, ph


# ── discovery ────────────────────────────────────────────────────────────────

_VID_RE = re.compile(r"^VID_(\d{8}_\d{6})_00_(\d+)\.insv$", re.IGNORECASE)


def discover(dir360: Path) -> list[dict]:
    """VID _00_/_10_ pairs + their LRV. Sorted by name (= chronological)."""
    pairs = []
    for f in sorted(dir360.iterdir()):
        m = _VID_RE.match(f.name)
        if not m:
            continue
        ts, seq = m.group(1), m.group(2)
        p10 = dir360 / f"VID_{ts}_10_{seq}.insv"
        lrv = dir360 / f"LRV_{ts}_11_{seq}.insv"
        if not p10.exists():
            log(f"  ! {f.name}: missing _10_ counterpart — skipped")
            continue
        pairs.append({"stem": source_name(f), "vid00": f, "vid10": p10,
                      "lrv": lrv if lrv.exists() else None})
    return pairs


def probe_fps_dur_ct(ffprobe: str, path: Path) -> tuple[float, float, float | None]:
    """(fps, duration_sec, creation_epoch|None)."""
    r = subprocess.run(
        [ffprobe, "-v", "quiet", "-select_streams", "v:0",
         "-show_entries", "stream=r_frame_rate,duration",
         "-show_entries", "format_tags=creation_time",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=15)
    j = json.loads(r.stdout or "{}")
    st = (j.get("streams") or [{}])[0]
    num, _, den = (st.get("r_frame_rate") or "30/1").partition("/")
    fps = float(num) / float(den or 1)
    dur = float(st.get("duration") or 0)
    ct = None
    ts = (j.get("format", {}).get("tags") or {}).get("creation_time", "")
    if ts:
        try:
            ct = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return fps, dur, ct


# ── phase A: scan ────────────────────────────────────────────────────────────

def cached_scan(cache: Path, key: dict) -> dict | None:
    """{"rows": [[ts, view, score]], "seated": [[ts, likeness]], "near": {view: [[ts, share]]}} when made with key."""
    data = _read_json(cache, {})
    return data if data.get("key") == key else None


def _panoramas(ffmpeg: str, lrv: Path, step: int):
    """BGR panoramas (camera coordinates) of the frames 0, 1, step, step + 1, 2 step, …"""
    import numpy as np
    size = PANO_W * PANO_H * 3
    for decoder in (["-hwaccel", "cuda"], []):       # decoding takes nearly all the time
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(
                [ffmpeg, "-hide_banner", "-loglevel", "error", *decoder, "-i", str(lrv), "-vf",
                 f"select=lt(mod(n\\,{step})\\,2),{LRV_EQUIRECT}:w={PANO_W}:h={PANO_H}", "-fps_mode", "passthrough",
                 "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE, stderr=errors)
            some = False
            try:
                while len(raw := proc.stdout.read(size)) == size:
                    some = True
                    yield np.frombuffer(bytearray(raw), np.uint8).reshape(PANO_H, PANO_W, 3)
                code = proc.wait()
            finally:
                proc.kill()
            errors.seek(0)
            message = errors.read()[-200:].decode(errors="replace")
        if some:
            if code:
                raise RuntimeError(f"the preview could not be read to its end: {message}")
            return
    raise RuntimeError(f"the preview cannot be read: {message}")


def _in_order(pool, work, items):
    """work(*item) of every item, in order, a few of them ahead."""
    waiting = deque()
    for item in items:
        waiting.append(pool.submit(work, *item))
        if len(waiting) > READ_AHEAD:
            yield waiting.popleft().result()
    while waiting:
        yield waiting.popleft().result()


@functools.cache
def _person_finder():
    """pictures -> the box (left, top, right, bottom, 0-1) of the largest person in each, or
    None; None instead of that when the model cannot be had."""
    os.environ.setdefault("YOLO_OFFLINE", "true")          # no usage statistics
    try:
        from ultralytics import YOLO
        model = YOLO(Path(__file__).with_name("yolo11n.pt"))
    except Exception as e:
        log(f"  ! no person detector ({e}): a rider who stands up may be cut off at the top")
        return None

    def find(pictures: list) -> list:
        found = model(pictures, classes=[0], conf=0.3, imgsz=VIEW_W, verbose=False, device="cpu")
        return [max(r.boxes.xyxyn.tolist(), key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None)
                for r in found]
    return find


def cut_off(pictures: list) -> list[bool]:
    """Whether the rider reaches the upper edge, as one who stands on the pegs does."""
    find = _person_finder()
    return [bool(box) and box[1] < bike_view.EDGE for box in find(pictures)] if find else [False] * len(pictures)


def scan_lrv(lrv: Path, cache: Path, key: dict, interval: float, mount: dict,
             ffmpeg: str, scorer, fps: float) -> dict | None:
    """The score of every view of mount["views"] and whether the rider is on the bike, every
    interval, levelled like the clips by how far the bike leans; and how much of the side
    views is taken by something near, see roadside. fps: of the preview."""
    import cv2
    known = cached_scan(cache, key)
    if known:
        return known
    framers = {name: Reframer(VIEW_W, VIEW_H, v["fov"]) for name, v in mount["views"].items()}
    faces = {name: bike_view.facing(v["yaw"], v["pitch"]) for name, v in mount["views"].items()}
    readings = bike_view.sensors(lrv)
    lean = bike_view.leans(readings, mount["axes"])
    step = max(2, round(fps * roadside.EVERY_S))
    every = max(1, round(interval * fps / step))      # pairs of frames to a scored one, the middle of them
    sides = {name: bike_view.facing(v["yaw"]) for name, v in mount["views"].items() if name != "rear"}
    near: dict[str, list] = {name: [] for name in sides}
    mark = bike_view.rider_mark(mount["outline"], mount["usual"]) if mount["outline"] is not None else None
    seated, rider_views = [], []

    def stand_up():
        """One whose helmet is cut off does not sit as usual."""
        for moment, cut in zip(seated[-len(rider_views):], cut_off(rider_views) if rider_views else []):
            moment[1] = 0.0 if cut else moment[1]
        rider_views.clear()

    def look(n: int, one, two):
        ts, like, views = round(n * step / fps, 3), None, []
        level = bike_view.leaning(bike_view.lean_at(lean, ts)).T @ mount["axes"]
        turning = bike_view.turning_at(readings, ts, 1 / fps)
        shares = {name: round(roadside.near_share(one, two, face @ level, turning, 1 / fps), 3)
                  for name, face in sides.items()}
        if n % every == every // 2:
            if mark is not None:
                gray = bike_view.to_bike(cv2.cvtColor(one, cv2.COLOR_BGR2GRAY), mount["axes"])
                like = round(bike_view.rider_there(gray, mount["usual"], mark), 3)
            views = [(framer.view(one, faces[name] @ level), ts, name) for name, framer in framers.items()]
        return ts, like, views, shares

    def pairs():
        frames = _panoramas(ffmpeg, lrv, step)
        return ((n, *pair) for n, pair in enumerate(zip(frames, frames)))

    def items():
        with ThreadPoolExecutor(READ_AHEAD) as pool:
            for ts, like, views, shares in _in_order(pool, look, pairs()):
                for name, share in shares.items():
                    near[name].append([ts, share])
                if like is not None:
                    seated.append([ts, like])
                    rider_views.extend(p for p, _, name in views if mount["views"][name].get("rider"))
                    if len(rider_views) >= BATCH:
                        stand_up()
                yield from views
        stand_up()

    # Loaded before the threads start: it changes OpenCV's number of threads, and OpenCV
    # crashes when that happens while it works
    _person_finder()
    rows = scorer(items())
    if not rows:
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    found = {"key": key, "rows": rows, "seated": seated, "near": near}
    _rewrite(cache, json.dumps(found))
    return found


def forward_yaws(given: float | None, pairs: list[dict], cache: Path,
                 ffmpeg: str, ffprobe: str) -> list[tuple[float, str]]:
    """
    (raw yaw of "ahead", where it comes from) of every recording. The camera gets turned
    on its mount between recordings, so it is measured in each of them; one that hardly
    moves takes it from the nearest other. given: the setting of the project, wins.
    """
    if given is not None:
        return [(given, "set in the project")] * len(pairs)
    import travel_direction
    known = _read_json(cache, {})
    new = [p["lrv"] for p in pairs if p["lrv"] and p["lrv"].stem not in known]
    if new:
        log(f"  measuring the direction ahead in {len(new)} recording(s) …")
    for lrv in new:
        known[lrv.stem] = travel_direction.ahead(ffmpeg, lrv, LRV_EQUIRECT, probe_fps_dur_ct(ffprobe, lrv)[1])
    if new:
        cache.parent.mkdir(parents=True, exist_ok=True)
        _rewrite(cache, json.dumps(known, indent=1))
    found = [known.get(p["lrv"].stem) if p["lrv"] else None for p in pairs]
    measured = [i for i, yaw in enumerate(found) if yaw is not None]
    if not measured:
        log("  ! The direction ahead could not be measured, 0 is assumed: check the clips, "
            "or set it in the project")
        return [(0.0, "not measured")] * len(pairs)
    nearest = [min(measured, key=lambda m: (abs(m - i), m > i)) for i in range(len(pairs))]
    return [(found[m], "measured" if m == i else f"as in {pairs[m]['stem']}") for i, m in enumerate(nearest)]


def mounts(pairs: list[dict], ahead: list[tuple[float, str]], cache_dir: Path,
           ffmpeg: str, ffprobe: str, given: bool) -> list[dict]:
    """
    For every recording {"axes", "outline", "usual", "views", "forward", "origin", "seen"}:
    how the bike sits in the camera's picture and the views that follow. What was settled
    once stays, so that more recordings do not change the clips of the others.
    given: the direction ahead is set in the project and not to be corrected.
    """
    import numpy as np
    known: list[dict] = []
    for pair, (forward, _) in zip(pairs, ahead):
        path = cache_dir / f"{pair['lrv'].stem}.npz" if pair["lrv"] else None
        data = {}
        if path and path.exists():
            with np.load(path) as f:
                data = {k: f[k] for k in f.files}
        if data.get("version") != VIEW or data["ahead"] != round(forward, 1):
            data = {}
        known.append(data)
    new = [i for i, p in enumerate(pairs) if p["lrv"] and not known[i]]
    if new:
        log(f"  finding the bike and its rider in {len(new)} recording(s) …")
    for i in new:
        lrv = pairs[i]["lrv"]
        up, dur = bike_view.up_in_camera(bike_view.sensors(lrv)), probe_fps_dur_ct(ffprobe, lrv)[1]
        axes = bike_view.bike_axes(up, ahead[i][0])
        found = bike_view.outline_of([bike_view.to_bike(p, axes) for p in
                                      bike_view.riding(ffmpeg, lrv, LRV_EQUIRECT, dur)])
        known[i] = {"version": VIEW, "ahead": round(ahead[i][0], 1), "up": up,
                    **({"own": found["outline"], "own_usual": found["usual"]} if found else {})}

    agreed = bike_view.agree([k.get("own") for k in known]) if new else []
    result = []
    for i, (pair, data, (forward, origin)) in enumerate(zip(pairs, known, ahead)):
        if i in new:
            source, off, outline = agreed[i]
            data["off"] = 0.0 if given else off
            if source is not None:
                data.update(outline=outline, usual=known[source]["own_usual"], source=pairs[source]["stem"])
            cache_dir.mkdir(parents=True, exist_ok=True)
            part = cache_dir / f"{pair['lrv'].stem}.tmp.npz"
            np.savez_compressed(part, **data)
            part.replace(cache_dir / f"{pair['lrv'].stem}.npz")
        off, outline = float(data.get("off", 0)), data.get("outline")
        seen = str(data.get("source", ""))
        result.append({
            "axes": bike_view.bike_axes(data["up"], forward - off) if data else None, "outline": outline,
            "usual": data.get("usual"), "forward": (forward - off) % 360,
            "origin": f"{origin}, corrected by {-off:+.0f}° so that the bike is where it is in {seen}" if off else origin,
            "seen": "" if not seen else "here" if seen == pair["stem"] else f"as in {seen}",
            "views": bike_view.views(outline)})
    return result


def free_card() -> None:
    """Give the memory PyTorch holds but does not use back to the card."""
    import gc
    import torch
    gc.collect()
    torch.cuda.empty_cache()


def make_scorer(pos: list[str], neg: list[str], neg_w: float):
    import torch
    import open_clip
    from PIL import Image
    from device_policy import select_torch_device
    dev = select_torch_device("insta360_scan")
    try:
        model, _, preprocess = open_clip.create_model_and_transforms(
            MODEL, pretrained=PRETRAINED)
        tok = hf_policy.get_tokenizer(MODEL)
    except Exception as _e:
        # Re-audit #2: the tokenizer call was OUTSIDE this try — weights
        # cached but tokenizer files missing crashed the scanner with no
        # retry, same class of gap as yesterday's mood_score crash.
        hf_policy.retry_online_or_return(f"{MODEL}/{PRETRAINED}: {_e}")
        raise SystemExit(
            f"model load failed while online ({_e})") from _e
    model = model.to(dev).eval()
    import torch as _t
    with _t.no_grad():
        pf = model.encode_text(tok(pos).to(dev)); pf /= pf.norm(dim=-1, keepdim=True)
        nf = model.encode_text(tok(neg).to(dev)); nf /= nf.norm(dim=-1, keepdim=True)
    del model.text                       # more than half of the model, only the prompts needed it
    free_card()

    def prepared(item):
        view, ts, name = item
        return preprocess(Image.fromarray(view[:, :, ::-1])), ts, name

    def scores_of(imgs) -> list[float]:
        with _t.no_grad(), _t.amp.autocast(device_type=dev, enabled=(dev == "cuda")):
            f = model.encode_image(imgs.to(dev)); f /= f.norm(dim=-1, keepdim=True)
            s = ((f @ pf.T.to(f.dtype)).mean(1)
                 - (f @ nf.T.to(f.dtype)).mean(1) * neg_w)
        return s.float().cpu().tolist()

    def scorer(items) -> list[list]:
        """items: (BGR picture, ts, view name). [[ts, view name, score]]"""
        rows, at_once = [], BATCH
        # The next batch is made ready while this one is on the GPU
        with ThreadPoolExecutor(1) as loader, ThreadPoolExecutor(4) as pool:
            batch = lambda: list(pool.map(prepared, itertools.islice(items, BATCH)))
            coming = loader.submit(batch)
            while chunk := coming.result():
                coming = loader.submit(batch)
                imgs, scores = _t.stack([x[0] for x in chunk]), []
                while len(scores) < len(chunk):
                    part = imgs[len(scores):len(scores) + at_once]
                    try:
                        scores += scores_of(part)
                        continue
                    except _t.OutOfMemoryError:
                        if len(part) <= SMALLEST_BATCH:
                            raise
                    free_card()          # here, as the error keeps the memory of the failed try
                    at_once = max(SMALLEST_BATCH, len(part) // 2)
                    log(f"  ! {NO_MEMORY}: {at_once} pictures are scored at once instead of {len(part)}")
                rows += [[ts, name, sc] for (_, ts, name), sc in zip(chunk, scores)]
        return rows

    return scorer


# ── phase B: select ──────────────────────────────────────────────────────────

def select_windows(rows, seated, dur: float, clip_dur: float, min_gap: float,
                   clips: dict[str, int], interval: float, refused=lambda view, start: "",
                   kept: list[dict] = (), tally: Counter | None = None) -> list[dict]:
    """
    The best moments of every view: [{ts, view, score, instead}], ts = window START, by
    time; instead: the other views that can be shown then, the best first.
    rows: (ts, view, score). Scores are compared within a view only: a side has a higher
    one by nature than a view with the rider in it. clips: how many of each view; a
    recording too short for all of them gets fewer in the same proportion, and a view
    that runs out or has no scores leaves its share to the others. seated: (ts, rider_there()).
    refused(view, start): why that view cannot be shown then, "" when it can; tally counts
    {(view, reason): moments}. kept: windows that stay, the new ones go around them.
    """
    if dur < clip_dur:
        return []

    def start_of(ts: float) -> float:
        return max(0.0, min(ts - clip_dur / 2, dur - clip_dur))

    middle = lambda ts: start_of(ts) + clip_dur / 2
    enough = bike_view.seated([like for _, like in seated])

    def riding(ts: float) -> bool:
        return all(like >= enough for t, like in seated
                   if abs(t - middle(ts)) <= (clip_dur + interval) / 2)

    left, usual = {}, {}
    for view, wanted in clips.items():
        scores = [sc for _, v, sc in rows if v == view]
        if wanted and scores:
            left[view] = sorted(((sc, ts) for ts, v, sc in rows if v == view and riding(ts)), reverse=True)
            usual[view] = statistics.fmean(scores), statistics.pstdev(scores) or 1.0
    picked: list[tuple[float, str, float]] = []
    taken = [(w["ts"] + clip_dur / 2, w["view"]) for w in kept]           # the middle of every window
    while len(taken) < sum(clips.values()):
        for view in list(left):
            left[view] = [x for x in left[view] if all(abs(middle(x[1]) - at) >= min_gap for at, _ in taken)]
            while left[view] and (why := refused(view, start_of(left[view][0][1]))):      # slow, so only of the best
                left[view].pop(0)
                if tally is not None:
                    tally[view, why] += 1
            if not left[view]:
                del left[view]
        if not left:
            break

        def due(view: str) -> tuple[float, float]:
            had = sum(v == view for _, v in taken)
            mean, spread = usual[view]
            return clips[view] / (2 * had + 1), (left[view][0][0] - mean) / spread
        view = max(left, key=due)
        score, ts = left[view][0]
        picked.append((ts, view, score))
        taken.append((middle(ts), view))
    then = {(ts, v): (sc - usual[v][0]) / usual[v][1] for ts, v, sc in rows if v in usual}
    new = [{"ts": round(start_of(ts), 3), "view": view, "score": round(score, 5),
            "instead": sorted((v for v in usual if v != view and not refused(v, start_of(ts))),
                              key=lambda v: -then.get((ts, v), 0.0))}
           for ts, view, score in picked]
    return sorted([*kept, *new], key=lambda w: w["ts"])


STANDS = "the bike stands"
NEAR = "something close to the road hides the view"
RIDER = "the rider gets into the picture"
DARK = "the sun is behind a dark slope"


def panoramas_of(ffmpeg: str, lrv: Path, start: float, dur: float) -> list:
    """[(ts, BGR panorama)] once a second."""
    import numpy as np
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(lrv), "-vf",
         f"fps=1,{LRV_EQUIRECT}:w={PANO_W}:h={PANO_H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        capture_output=True).stdout
    size = PANO_W * PANO_H * 3
    return [(start + k + 0.5, np.frombuffer(raw, np.uint8, size, k * size).reshape(PANO_H, PANO_W, 3))
            for k in range(len(raw) // size)]


def refusals(mount: dict, readings, near: dict[str, list], clip_dur: float, pictures):
    """For select_windows(): the bike has to ride all through a clip, and a side has to be
    open, stay clean however the bike leans and have light on it. pictures(start): see
    panoramas_of(), asked last because it takes a second."""
    lean = bike_view.leans(readings, mount["axes"])
    on_the_move = functools.cache(lambda start: bike_view.moving(readings, start, start + clip_dur))

    @functools.cache
    def clean(view: str, low: int, high: int) -> bool:
        poses = [bike_view.leaning(d) for d in {low, (low + high) // 2, high}]
        return bike_view.view(mount["outline"], view, poses) is not None

    @functools.cache
    def light(start: float) -> tuple[list, dict[str, list]]:
        """The yaw of the sun and the dark share of both sides, once a second."""
        suns, dark = [], {view: [] for view in mount["views"] if view != "rear"}
        for ts, panorama in pictures(start):
            level = bike_view.leaning(bike_view.lean_at(lean, ts)).T @ mount["axes"]
            suns.append(roadside.sun_yaw(panorama, level))
            for view, shares in dark.items():
                shares.append(roadside.dark_share(panorama, bike_view.facing(mount["views"][view]["yaw"]) @ level))
        return suns, dark

    @functools.cache
    def refused(view: str, start: float) -> str:
        if not on_the_move(start):
            return STANDS
        if view == "rear":
            return ""
        if roadside.blocked(near.get(view, []), start, start + clip_dur):
            return NEAR
        there = [bike_view.lean_at(lean, start + clip_dur * k / 12) for k in range(13)]
        if not clean(view, 3 * round(min(there) / 3), 3 * round(max(there) / 3)):
            return RIDER
        suns, dark = light(start)
        return DARK if roadside.against_the_sun(dark[view], suns, mount["views"][view]["yaw"]) else ""
    return refused


# ── phase C: stitch ──────────────────────────────────────────────────────────

# Who draws for MediaSDK, which uses OpenGL for most of its work: libglvnd reads this.
GL_ON_GPU = str(Path(__file__).with_name("nvidia_egl.json"))
GL_ON_CPU = "/usr/share/glvnd/egl_vendor.d/50_mesa.json"
STALL_SEC = 90       # a frame takes about half a second, the first one 5 s
SDK_MB = 1800        # of the card's memory for one MediaSDK process, also when the CPU draws
ROOM_WAIT_SEC = 300
NO_MEMORY = "the card is out of memory"


class Stitcher:
    """Whether MediaSDK draws on the GPU. Shared by all recordings of a scan: after the first
    failure all that is left goes to the CPU, and the log says why once."""

    def __init__(self, accel: str = "auto"):
        self.on_gpu = accel != "cpu"
        self._lock = threading.Lock()

    def check(self) -> None:
        """Leave the GPU alone when the container has no OpenGL driver for it."""
        if not self.on_gpu:
            return log("Stitching on the CPU ([insta360] accel = cpu)")
        library = json.loads(Path(GL_ON_GPU).read_text())["ICD"]["library_path"]
        if subprocess.run([sys.executable, "-c", f"import ctypes; ctypes.CDLL('{library}')"],
                          capture_output=True).returncode == 0:
            log("Stitching on the GPU")
        else:
            self.give_up("the container has no NVIDIA OpenGL driver (package libnvidia-gl on the "
                         "Docker host, see docs/insta360.md)")

    def give_up(self, why: str) -> None:
        with self._lock:
            if self.on_gpu:
                self.on_gpu = False
                log(f"! Stitching on the CPU from here on, the GPU cannot be used: {why}")


_starting = threading.Lock()     # held until the process has its memory, so that two never count on the same
_running: set = set()
_patience = [ROOM_WAIT_SEC]


def wait_for_room() -> bool:
    """Whether the card has memory for one more MediaSDK; decoding and optical flow always run
    on it. Waits for our own ones to end, for other programs ROOM_WAIT_SEC in the whole scan."""
    told = False
    while True:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True)
        if r.returncode or int(r.stdout.split()[0]) >= SDK_MB:
            return True
        if not _running:
            if _patience[0] <= 0:
                return False
            _patience[0] -= 5
        if not told:
            log(f"  waiting for {SDK_MB} MB of free memory on the card")
            told = True
        time.sleep(5)


def run_sdk(cmd: list[str], out_dir: Path, egl: str) -> str:
    """Run MediaSDKTest. "" when it ended well, otherwise what went wrong. It can hang for
    good, e.g. without memory on the card, so it is stopped when no new frame comes."""
    log_file = out_dir / "sdk.log"           # a file: it can print gigabytes
    count = lambda: sum(1 for _ in out_dir.glob("*.jpg"))
    seen, why, sdk = count(), "", None
    _starting.acquire()
    starting = True
    try:
        if not wait_for_room():
            return NO_MEMORY
        with open(log_file, "w") as sink:
            sdk = subprocess.Popen(cmd, stdout=sink, stderr=subprocess.STDOUT,
                                   env={**os.environ, "__EGL_VENDOR_LIBRARY_FILENAMES": egl})
        _running.add(sdk)
        since = time.monotonic()
        while sdk.poll() is None and not why:
            if (n := count()) != seen:
                seen, since = n, time.monotonic()
                if starting:
                    starting = False
                    _starting.release()
            elif time.monotonic() - since > STALL_SEC:
                why = f"no new frame for {STALL_SEC} s"
            try:
                sdk.wait(1)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if sdk and sdk.poll() is None:
            sdk.kill()
            sdk.wait()
        _running.discard(sdk)
        if starting:
            _starting.release()
    with open(log_file, "rb") as f:
        text = f.read(10_000_000)
        f.seek(max(f.tell(), log_file.stat().st_size - 4000))
        text = (text + f.read()).decode(errors="replace")
    if not why and sdk.returncode < 0:
        why = f"MediaSDK crashed (signal {-sdk.returncode})"
    elif not why and sdk.returncode:
        why = f"MediaSDK ended with code {sdk.returncode}"
    # Runtime errors come with exit code 0. "glGetError:" is harmless.
    errors = [ln.strip() for ln in text.splitlines() if ln.strip().lower().startswith("error:")]
    if errors:
        why = f"{why}, {errors[-1]}" if why else errors[-1]
    if re.search("out.of.memory", text, re.I):
        why = f"{why}, {NO_MEMORY}" if why else NO_MEMORY
    if not why and "flowstate: ON" not in text:
        log("  ! warning: FlowState not confirmed (gyro missing?) — horizon may roll")
    return why


def usable(why: str) -> bool:
    """Whether the frames of a run that went wrong may be kept. After an error of its own or
    without memory MediaSDK goes on, with a worse seam."""
    return "error:" not in why.lower() and NO_MEMORY not in why


def all_there(files: list[Path]) -> bool:
    """Whether every frame of a window is complete and it is not all black, which is what a
    broken GPU renders while it reports success."""
    import numpy as np
    from PIL import Image
    try:
        for f in files:
            with open(f, "rb") as jpg:
                jpg.seek(-2, os.SEEK_END)
                if jpg.read() != b"\xff\xd9":
                    return False
        return any(np.asarray(Image.open(f).convert("L").reduce(8)).mean() >= 2
                   for f in (files[0], files[len(files) // 2], files[-1]))
    except OSError:
        return False


def stitch_windows(sdk: Path, pair: dict, windows: list[dict], fps: float,
                   clip_dur: float, out_dir: Path, stitcher: Stitcher,
                   stitch_size: str = STITCH_SIZE,
                   stitch_type: str = "optflow") -> dict[int, list[int]]:
    """{window index: its frame numbers} of the windows that are ready as jpgs in out_dir. One
    MediaSDKTest run for all of them; what the GPU does not finish, the CPU does."""
    n = max(1, round(clip_dur * fps))
    frames = {wi: list(range(first := round(w["ts"] * fps), first + n)) for wi, w in enumerate(windows)}
    out_dir.mkdir(parents=True, exist_ok=True)
    ready: dict[int, list[int]] = {}
    for egl in (GL_ON_GPU, GL_ON_CPU):
        if egl == GL_ON_GPU and not stitcher.on_gpu:
            continue
        todo = {wi: idxs for wi, idxs in frames.items() if wi not in ready}
        cmd = [str(sdk),
               "-inputs", str(pair["vid00"]), str(pair["vid10"]),
               "-image_sequence_dir", str(out_dir),
               "-image_type", "jpg",
               "-export_frame_index", "-".join(str(i) for idxs in todo.values() for i in idxs),
               "-stitch_type", stitch_type,
               "-output_size", stitch_size,
               # FlowState only, no DirectionLock. It levels the horizon, but its
               # yaw 0 is a heading of its own, not the camera's: attitude() tells
               # how the camera is turned in it.
               "-enable_flowstate",
               # Only the Vulkan part. "auto" crashes here, and where it does not the
               # pictures are black or no faster: the time goes to OpenGL and jpgs.
               "-image_processing_accel", "cpu",
               "-model_root_dir", str(sdk.parent / "models") + "/"]
        why = run_sdk(cmd, out_dir, egl)
        if usable(why):
            ready |= {wi: idxs for wi, idxs in todo.items() if all_there([out_dir / f"{i}.jpg" for i in idxs])}
        good = {i for idxs in ready.values() for i in idxs}
        for f in out_dir.glob("*.jpg"):
            if int(f.stem) not in good:
                f.unlink()
        if len(ready) == len(frames):
            break
        why = why or "frames are missing or black"
        if egl == GL_ON_GPU:
            stitcher.give_up(why)
        else:
            log(f"  ! {len(frames) - len(ready)} window(s) not stitched: {why}")
    return ready


# ── phase D2: object-lock tracking ───────────────────────────────────────────
# Reproject–track–recenter: render a flat view at the current yaw/pitch,
# let a tracker measure the target's offset from centre, convert the offset
# to Δyaw/Δpitch, repeat. Distant landmarks (hills, castles) drift slowly
# across the sphere — the angular-velocity clamp naturally rejects close
# parallax objects the lock cannot follow anyway.

TRACK_W, TRACK_H = 960, 540
# To the ride. What is close goes by at 40 and more: followed, it threw the view from one
# limit to the other within a second. Slower than this it is a calm turn, 30 degrees a clip.
MAX_DEG_PER_SEC = 5.0
READ_AHEAD = 5                    # 22 MB each
TRACK_OK_RATIO = 0.9
ATTITUDE_HZ = 5
POSE_STEP = 12               # every how many frames a view is checked for the rider
ATTITUDE_SMOOTH_S = 0.35


def _view_map(rays, turn, w: int, h: int, lib):
    """Where in a w x h equirect frame each pixel of a flat view comes from. rays: x, y, z
    of its pixels, numpy or torch (lib); turn: 3x3, bike_view.facing() and the like."""
    x, y, z = (sum(r * float(t) for r, t in zip(rays, column)) for column in zip(*turn))
    lon, lat = lib.arctan2(x, z), lib.arcsin(lib.clip(y, -1.0, 1.0))
    return ((lon / (2 * math.pi) + 0.5) % 1.0) * w, (lat / math.pi + 0.5) * h


@functools.cache
def _reframe_on_gpu() -> bool:
    try:
        from device_policy import select_torch_device
        return select_torch_device("insta360 reframing") == "cuda"
    except (ImportError, OSError, RuntimeError) as e:
        log(f"  Reframing on the CPU: {e}")
        return False


class Reframer:
    """Flat views out of stitched equirect frames: on the GPU, or with OpenCV when
    there is no CUDA or its memory is taken."""

    def __init__(self, w: int, h: int, fov: float, gpu: bool = True):
        self.rays = [bike_view.view_rays(fov, w, h)[..., k].astype("float32") for k in range(3)]
        self.on_gpu = None
        if gpu and _reframe_on_gpu():
            import torch
            try:
                self.on_gpu = [torch.from_numpy(r).cuda() for r in self.rays]
            except RuntimeError as e:
                self._cpu(e)

    def _cpu(self, reason: Exception) -> None:
        log(f"  Reframing goes on on the CPU: {str(reason)[:120]}")
        self.on_gpu = None

    def views(self, paths: list[Path], angles):
        """BGR uint8 picture of every frame, None once for a missing or broken one.
        angles(i) gives (yaw, pitch) of frame i when it comes to it. Reading the JPEGs
        takes longest, so a few are read ahead."""
        import cv2
        with ThreadPoolExecutor(READ_AHEAD) as pool:
            ahead: deque = deque()
            for i in range(len(paths)):
                while len(ahead) < READ_AHEAD + 1 and i + len(ahead) < len(paths):
                    ahead.append(pool.submit(cv2.imread, str(paths[i + len(ahead)])))
                frame = ahead.popleft().result()
                if frame is None:
                    yield None
                    return
                yield self.view(frame, bike_view.facing(*angles(i)))

    def view(self, frame, turn):
        import cv2
        import numpy as np
        h, w = frame.shape[:2]
        if self.on_gpu:
            import torch
            try:
                eq = torch.from_numpy(frame).cuda().permute(2, 0, 1)
                # One more column, the first again: views may cross the seam
                eq = torch.cat([eq, eq[:, :, :1]], 2)[None].float()
                mx, my = _view_map(self.on_gpu, turn, w, h, torch)
                grid = torch.stack([mx * 2 / w - 1, my * 2 / (h - 1) - 1], -1)[None]
                out = torch.nn.functional.grid_sample(eq, grid, mode="bilinear",
                                                      padding_mode="border", align_corners=True)
                return out[0].permute(1, 2, 0).round().byte().cpu().numpy()
            except RuntimeError as e:
                self._cpu(e)
        mx, my = _view_map(self.rays, turn, w, h, np)
        return cv2.remap(frame, mx.astype(np.float32), my.astype(np.float32), cv2.INTER_LINEAR,
                         borderMode=cv2.BORDER_WRAP)


def _rotation(a, b):
    """3x3 R with b = R a for most of the unit vectors a, b (n x 3), None without one."""
    import numpy as np
    if len(a) < 20:
        return None

    def triads(one, two):
        across = np.cross(one, two)
        across /= np.linalg.norm(across, axis=1, keepdims=True) + 1e-9
        return np.stack([one, across, np.cross(one, across)], 2)
    rng = np.random.default_rng(1)
    i, j = rng.integers(0, len(a), (2, 400))
    guesses = triads(b[i], b[j]) @ triads(a[i], a[j]).transpose(0, 2, 1)
    near = np.einsum("kij,mj,mi->km", guesses, a, b) > math.cos(math.radians(1.5))
    good = near[near.sum(1).argmax()]
    if good.sum() < max(20, len(a) / 3):
        return None
    for _ in range(3):
        u, _, vt = np.linalg.svd(b[good].T @ a[good])
        turn = u @ np.diag([1, 1, np.linalg.det(u @ vt)]) @ vt
        good = np.einsum("ij,mj,mi->m", turn, a, b) > math.cos(math.radians(0.7))
        if good.sum() < 12:
            return None
    return turn


def attitude(ffmpeg: str, lrv: Path, jpg_dir: Path, idxs: list, fps: float):
    """
    n x 3 x 3, for every frame: turns a direction in the LRV, which is fixed to the camera
    and so to the bike, into the same one in the stitched frame, which FlowState levels.
    Found by matching both panoramas five times a second, then smoothed: the views follow
    the turns of the bike, not its shaking. None when they do not match.
    """
    import cv2
    import numpy as np
    w, h = 1536, 768
    step = max(1, round(fps / ATTITUDE_HZ))
    at = list(range(0, len(idxs), step))
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-ss", f"{idxs[0] / fps:.3f}", "-i", str(lrv), "-vf",
         f"select=not(mod(n\\,{step})),{LRV_EQUIRECT}:w={w}:h={h}", "-fps_mode", "passthrough",
         "-frames:v", str(len(at)), "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    preview = np.frombuffer(raw[:len(raw) // (w * h) * w * h], np.uint8).reshape(-1, h, w)

    def points(img):
        found, looks = cv2.SIFT_create(2500).detectAndCompute(img, None)
        lon = (np.array([p.pt[0] for p in found]) / w - 0.5) * 2 * np.pi
        lat = (np.array([p.pt[1] for p in found]) / h - 0.5) * np.pi
        return np.stack([np.sin(lon) * np.cos(lat), np.sin(lat), np.cos(lon) * np.cos(lat)], -1), looks

    def measure(k: int):
        stitched = cv2.imread(str(jpg_dir / f"{idxs[at[k]]}.jpg"), cv2.IMREAD_REDUCED_GRAYSCALE_2)
        if stitched is None:
            return None
        (a, looks_a), (b, looks_b) = points(preview[k]), points(cv2.resize(stitched, (w, h), interpolation=cv2.INTER_AREA))
        if len(a) < 20 or len(b) < 20:
            return None
        pairs = [(p.queryIdx, p.trainIdx) for p, q in cv2.BFMatcher().knnMatch(looks_a, looks_b, k=2)
                 if p.distance < 0.75 * q.distance]
        if len(pairs) < 20:
            return None
        i, j = np.array(pairs).T
        return _rotation(a[i], b[j])

    with ThreadPoolExecutor(READ_AHEAD) as pool:
        found = [(at[k], turn) for k, turn in enumerate(pool.map(measure, range(len(preview)))) if turn is not None]
    if len(found) < max(3, len(at) / 3):
        return None
    when, turns = np.array([k for k, _ in found]) / fps, np.array([t for _, t in found])
    # Local straight lines through the entries; no drag at the ends as with a mean
    smooth = []
    for t in np.arange(len(idxs)) / fps:
        d = when - t
        weight = np.exp(-0.5 * (d / max(ATTITUDE_SMOOTH_S, np.sort(np.abs(d))[2])) ** 2)
        s0, s1, s2 = weight.sum(), (weight * d).sum(), (weight * d * d).sum()
        share = weight * (s2 - s1 * d) / (s0 * s2 - s1 * s1)
        u, _, vt = np.linalg.svd(np.tensordot(share, turns, 1))
        smooth.append(u @ np.diag([1, 1, np.linalg.det(u @ vt)]) @ vt)
    return np.array(smooth)


def heading_and_poses(axes, turns):
    """(yaw of the way ahead in every stitched frame, without jumps by a whole turn;
    pose of the bike in every frame, see bike_view.leaning)."""
    import numpy as np
    bike = np.einsum("nij,kj->nki", turns, axes)                 # its right, down, ahead
    heading = np.degrees(np.unwrap(np.arctan2(bike[:, 2, 0], bike[:, 2, 2])))
    return heading, [b @ bike_view.facing(h).T for b, h in zip(bike, heading)]


def _make_tracker():
    import cv2
    for attr in ("TrackerCSRT_create", "TrackerMIL_create"):
        fn = getattr(cv2, attr, None) or getattr(
            getattr(cv2, "legacy", None) or object, attr, None)
        if fn:
            return fn()
    return None


def track_window(jpg_dir: Path, idxs: list, fps: float, fov: float, yaws: list[float],
                 low: list[float], high: list[float], pitch: float, gpu: bool = True):
    """(trajectory [(yaw,pitch)] aligned with idxs) or None when tracking
    is unavailable/unreliable — caller falls back to yaws. The pitch stays.
    Per frame: yaws is the view locked to the bike, low and high its limits, in the
    stitched picture and on the same turn."""
    if _make_tracker() is None:
        return None
    reframer = Reframer(TRACK_W, TRACK_H, fov, gpu)
    within = lambda turn, k: max(low[k] - yaws[k], min(high[k] - yaws[k], turn))
    max_step = MAX_DEG_PER_SEC / fps

    def _run(order):                  # positions in idxs; the turn away from yaws at each
        turn = 0.0
        tracker, out, ok_ct = None, [], 0
        views = reframer.views([jpg_dir / f"{idxs[k]}.jpg" for k in order], lambda n: (yaws[order[n]] + turn, pitch))
        for k, view in zip(order, views):
            if view is None:
                return None, 0
            if tracker is None:
                bw, bh = int(TRACK_W * 0.3), int(TRACK_H * 0.3)
                tracker = _make_tracker()
                tracker.init(view, (TRACK_W // 2 - bw // 2,
                                    TRACK_H // 2 - bh // 2, bw, bh))
                ok_ct += 1
            else:
                ok, box = tracker.update(view)
                if ok and box[2] > 4 and box[3] > 4:
                    aside = (box[0] + box[2] / 2 - TRACK_W / 2) / TRACK_W * fov
                    turn += max(-max_step, min(max_step, aside))
                    ok_ct += 1
            turn = within(turn, k)
            out.append(turn)
        return out, ok_ct

    mid = len(idxs) // 2          # window is centred on the scan peak
    fwd, fwd_ok = _run(range(mid, len(idxs)))
    bwd, bwd_ok = _run(range(mid, -1, -1))
    if fwd is None or bwd is None:
        return None
    if (fwd_ok + bwd_ok - 2) / max(1, len(idxs)) < TRACK_OK_RATIO:
        return None
    traj = list(reversed(bwd))[:-1] + fwd
    def _smooth(vals, w=7):
        return [sum(vals[max(0, i - w // 2):i + w // 2 + 1])
                / (min(len(vals), i + w // 2 + 1) - max(0, i - w // 2))
                for i in range(len(vals))]

    return [(yaws[k] + within(turn, k), pitch) for k, turn in enumerate(_smooth(traj))]


def assemble_clip(ffmpeg: str, jpg_dir: Path, idxs: list, fps: float,
                     path: list, fov: float, out: Path, src: Path, ts: float, dur: float,
                     ct_epoch, out_w: int, out_h: int, gpu: bool = True) -> bool:
    """path: (yaw, pitch) of every frame → rawvideo pipe → NVENC, sound of the recording."""
    meta = []
    if ct_epoch is not None:
        iso = datetime.fromtimestamp(ct_epoch + ts, tz=timezone.utc)\
            .strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        meta = ["-metadata", f"creation_time={iso}"]
    reframer = Reframer(out_w, out_h, fov, gpu)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{out_w}x{out_h}",
           "-framerate", f"{fps:.6f}", "-i", "-",
           "-ss", f"{ts:.3f}", "-t", f"{dur:.3f}", "-i", str(src),
           "-map", "0:v", "-map", "1:a?",
           "-vf", f"scale={picture.TO_STANDARD},{picture.STANDARD}",
           "-c:v", "h264_nvenc", "-preset", "p5", "-b:v", f"{out_w * out_h / 130_000:.0f}M",
           "-c:a", "aac", "-b:a", "128k", "-shortest",
           *meta, str(out)]
    # stderr to a FILE: an undrained pipe can fill while we write stdin and
    # deadlock both processes — with the NVENC semaphore held (audit TS#4).
    _errf = out.with_suffix(".enc.log")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL,
                            stderr=open(_errf, "w"))
    try:
        for view in reframer.views([jpg_dir / f"{i}.jpg" for i in idxs], path.__getitem__):
            if view is None:
                raise RuntimeError("a stitched frame is missing")
            proc.stdin.write(view.tobytes())
        proc.stdin.close()
        proc.wait(timeout=300)
    except Exception as e:
        log(f"  ! assemble failed for {out.name}: {e}")
        try:
            proc.kill()
        except Exception:
            pass
        return False
    if proc.returncode != 0 or not out.exists():
        err = ""
        try:
            err = _errf.read_text(errors="replace")[-200:]
        except OSError:
            pass
        log(f"  ! assemble failed for {out.name}: {err}")
        return False
    _errf.unlink(missing_ok=True)
    return True


def extract_pool_frame(ffmpeg: str, clip: Path, frames_dir: Path,
                       scene: str) -> bool:
    """Single-frame pool thumbnail. Production (2026-10-01): 32/120 clips
    silently had no thumbnail (grey square in the gallery) after a run under
    heavy GPU/CPU contention (concurrent Vulkan-fallback stitching) — this
    had no returncode check, no retry, no log line, so the failure was
    invisible. Now retried once and reported; still non-fatal (the clip
    itself is fine, only its pool preview is missing)."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    out = frames_dir / f"{scene}.jpg"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-ss", "0.5", "-i", str(clip), "-frames:v", "1",
           "-vf", "scale=640:-2", "-q:v", "4", str(out)]
    for _attempt in range(2):
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=30)
        except Exception:
            # Re-audit #1(b): only TimeoutExpired was caught — a missing
            # ffmpeg binary or any OSError escaped uncaught, past this
            # function's "never fatal" contract, up into _process_pair's
            # blanket except — dropping the WHOLE pair's 8 good clips over
            # one thumbnail. Must never raise.
            continue
        if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
            return True
    log(f"  ! pool thumbnail failed for {scene} (clip itself is fine)")
    return False


# ── phase E: merge ───────────────────────────────────────────────────────────

CSV_COLS = ["scene", "score", "pos_score", "neg_score", "aesthetic_score",
            "offset_sec", "avg_brightness", "gps_speed_avg", "gps_speed_max",
            "gps_turn_max", "gps_altitude_avg", "gps_alt_change_max", "view"]


def _manifest_path(auto_dir: Path) -> Path:
    return auto_dir / "insta360" / "own_scenes.json"


def save_manifest(auto_dir: Path, rows: list[dict], cam_sources: list[str],
                  durations: dict) -> None:
    """Ownership manifest: the normal pipeline rewrites the shared CSVs and
    prunes autocut/frames wholesale — this file lets it (a) protect our
    clips from cleanup and (b) re-merge our rows after its own writes."""
    p = _manifest_path(auto_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    old = {}
    if p.exists():
        try:
            old = json.loads(p.read_text())
        except Exception:
            old = {}
    # Sources covered by THIS run replace their scene set wholesale —
    # unioning kept clips 005-008 alive forever after --per-file shrank
    # (audit #12).
    _run_stems = set(cam_sources)
    by_scene = {r["scene"]: r for r in old.get("rows", [])
                if not any(r["scene"].startswith(f"{s}-clip-")
                           for s in _run_stems)}
    for r in rows:
        by_scene[r["scene"]] = r
    _rewrite(p, json.dumps({
        "rows": list(by_scene.values()),
        "cam_sources": sorted(set(old.get("cam_sources", []) + cam_sources)),
        "durations": {k: v for k, v in {**old.get("durations", {}), **durations}.items() if k in by_scene},
    }, indent=1))


def _rewrite(path: Path, text: str) -> None:
    part = path.with_name(path.name + ".tmp")
    part.write_text(text)
    part.replace(path)


def _is_360_clip(clip: Path, row: dict, duration: float, begun: float | None) -> bool:
    """Whether a file is still the clip the manifest describes: another camera's scan
    may have written its own under the same name since."""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration:format_tags=creation_time", "-of", "json", str(clip)],
                       capture_output=True, text=True)
    try:
        found = json.loads(r.stdout)["format"]
        length = float(found["duration"])
    except (ValueError, KeyError):
        return False
    created = parse_creation_time((found.get("tags") or {}).get("creation_time", ""))
    return (abs(length - duration) < 0.3 and created is not None
            and (begun is None or abs(created - begun - float(row["offset_sec"])) < 2))


def rename_old_clips(work_dir: Path) -> list[str]:
    """
    Give 360 clips made before they had source names of their own the names
    source_name() gives them now: files, caches, scores, marks. Nothing is stitched
    again. Returns log lines, [] when there is nothing to do. Safe to run again after
    a break at any point: the manifest is written last.
    RENAMED_FILE keeps {old: new} for scene_marks.rename_marks().
    """
    auto_dir = Path(work_dir) / "_autoframe"
    try:
        manifest = json.loads(_manifest_path(auto_dir).read_text())
    except (OSError, ValueError):
        return []
    old_rows = {r["scene"]: r for r in manifest.get("rows", [])
                if not source_of(r["scene"]).endswith(SUFFIX_360)}
    if not old_rows:
        return []

    def renamed(scene: str) -> str:
        source = source_of(scene)
        return f"{source}{SUFFIX_360}{scene[len(source):]}"

    autocut, frames = auto_dir / "autocut", auto_dir / "frames"
    lengths = manifest.get("durations", {})
    begun = {s: creation_epoch(f) for s in {source_of(x) for x in old_rows}
             if (f := Path(work_dir) / CAMERA_360 / f"{s}{INSV_EXT}").exists()}

    def ours(scene: str) -> bool:
        clip = autocut / f"{scene}.mp4"
        return (autocut / f"{renamed(scene)}.mp4").exists() or clip.exists() and _is_360_clip(
            clip, old_rows[scene], lengths.get(scene, 6.0), begun.get(source_of(scene)))

    with ThreadPoolExecutor(8) as pool:
        kept = [s for s, ok in zip(old_rows, pool.map(ours, old_rows)) if ok]
    names = {s: renamed(s) for s in kept}

    marks = auto_dir / RENAMED_FILE
    before = _read_json(marks, {})
    _rewrite(marks, json.dumps({**before, **names}))

    fingerprints = {}
    for old, new in names.items():
        if not (autocut / f"{new}.mp4").exists():
            (autocut / f"{old}.mp4").rename(autocut / f"{new}.mp4")
        fingerprints[new] = motion_cache_fingerprint(autocut / f"{new}.mp4")
        for thumbs in (frames, auto_dir / "frames_cc"):
            if (thumbs / f"{old}.jpg").exists():
                (thumbs / f"{old}.jpg").replace(thumbs / f"{new}.jpg")
        for cut in (auto_dir / "trimmed").glob(f"{old}_*"):
            cut.unlink()

    # Caches: an entry goes along only when it was measured on the renamed file
    def is_its(entry, new: str) -> bool:
        return isinstance(entry, dict) and fingerprints[new] == (entry.get("mtime"), entry.get("size"))

    measured: set[str] = set()
    for name in ("motion_cache.json", "frame_scores.json"):
        data = _read_json(auto_dir / name, None)
        if data is None:
            continue
        entries = data["clips"] if "clips" in data else data
        for old, new in names.items():
            if old in entries and is_its(entries[old], new):
                entries[new] = entries.pop(old)
            if name == "frame_scores.json" and new in entries:
                measured.add(new)
        _rewrite(auto_dir / name, json.dumps(data))
    seen = frame_store.load(auto_dir)
    moved = {new: seen.pop(old) for old, new in names.items() if old in seen and new in measured and new not in seen}
    if moved:
        frame_store.save(auto_dir, {**seen, **moved}, frame_store.backbone(auto_dir))
    lasting = _read_json(auto_dir / "duration_cache.json", None)
    if lasting is not None:
        for old, new in names.items():
            if old in lasting:
                lasting[new] = lasting.pop(old)
        _rewrite(auto_dir / "duration_cache.json", json.dumps(lasting, indent=1))

    for name in ("scene_scores_allcam.csv", "scene_scores.csv"):
        path = auto_dir / name
        if not path.exists():
            continue
        with open(path, newline="") as fh:
            reader = csv.DictReader(fh)
            cols, rows = reader.fieldnames, list(reader)
        for r in rows:
            own = old_rows.get(r["scene"])
            if own and r.get("offset_sec") and abs(float(r["offset_sec"]) - float(own["offset_sec"])) < 0.05:
                r["scene"] = renamed(r["scene"])
        text = io.StringIO()
        writer = csv.DictWriter(text, fieldnames=cols)
        writer.writeheader()
        writer.writerows(r for r in rows if r["scene"] not in map(renamed, old_rows.keys() - names.keys()))
        _rewrite(path, text.getvalue())

    for name in ("manual_overrides.json", "shorts_best_used.json"):
        data = _read_json(auto_dir / name, None)
        if data:
            _rewrite(auto_dir / name, json.dumps(
                {names.get(k, k): v for k, v in data.items()} if isinstance(data, dict)
                else [names.get(k, k) if isinstance(k, str) else k for k in data]))
    positions = _read_json(auto_dir / POSITIONS_FILE, None)
    if positions:
        _rewrite(auto_dir / POSITIONS_FILE, json.dumps({names.get(k, k): v for k, v in positions.items()}))
    sequence = _read_json(auto_dir / "preview_sequence.json", None)
    if sequence:
        rename_slots(sequence.get("sequence", []), names)
        _rewrite(auto_dir / "preview_sequence.json", json.dumps(sequence, indent=2))

    for marker in (_manifest_path(auto_dir).parent / "done").glob("*.*"):
        stem, _, sig = marker.name.rpartition(".")
        if stem in map(source_of, old_rows):
            marker.replace(marker.with_name(f"{stem}{SUFFIX_360}.{sig}"))

    sources = {source_of(s) for s in old_rows}
    cams = auto_dir / "camera_sources.csv"
    if cams.exists():
        with open(cams, newline="") as fh:
            lines = [(r["source"], r["camera"]) for r in csv.DictReader(fh)
                     if not (r["source"].removesuffix(SUFFIX_360) in sources and r["camera"] == CAMERA_360)]
        text = io.StringIO()
        csv.writer(text).writerows([("source", "camera"), *lines, *(
            (f"{s}{SUFFIX_360}", CAMERA_360) for s in sorted(sources))])
        _rewrite(cams, text.getvalue())

    manifest["rows"] = [r for r in manifest["rows"] if r["scene"] not in old_rows] + [
        {**old_rows[old], "scene": new} for old, new in names.items()]
    manifest["durations"] = {names.get(s, s): d for s, d in lengths.items() if s in names or s not in old_rows}
    manifest["cam_sources"] = sorted({s if s.endswith(SUFFIX_360) else f"{s}{SUFFIX_360}"
                                      for s in manifest.get("cam_sources", [])})
    _rewrite(_manifest_path(auto_dir), json.dumps(manifest, indent=1))
    lost = len(old_rows) - len(names)
    return [f"  360: {len(names)} clip(s) renamed, so that no other camera shares their names"] + (
        [f"  ! 360: {lost} clip(s) had been overwritten by another camera, they will be made again"] if lost else [])


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def protected_scenes(auto_dir: Path) -> set:
    """Scene names owned by the 360 scan — pipeline cleanup must skip them. Those of a
    recording that a broken scan did not finish are only in its record."""
    done = _manifest_path(auto_dir).parent / "done"
    return {r["scene"] for r in _read_json(_manifest_path(auto_dir), {}).get("rows", [])} | {
        clip_name(f.stem, n) for f in done.glob("*.json") for n in _read_json(f, {}).get("clips", {})}


def reintegrate(auto_dir: Path) -> int:
    """Re-merge manifest rows into the shared CSVs/caches after the normal
    pipeline rebuilt them (it writes from scratch and drops foreign rows).
    Only scenes whose clip still exists are restored. Returns row count."""
    p = _manifest_path(auto_dir)
    if not p.exists():
        return 0
    try:
        m = json.loads(p.read_text())
    except Exception:
        return 0
    autocut = auto_dir / "autocut"
    rows = [r for r in m.get("rows", [])
            if (autocut / f"{r['scene']}.mp4").exists()]
    if not rows:
        return 0
    live = {r["scene"] for r in rows}
    merge_outputs(auto_dir, rows, m.get("cam_sources", []),
                  {k: v for k, v in m.get("durations", {}).items() if k in live})
    return len(rows)


def _write_motion_cache(auto_dir: Path, scenes: list[str], durations: dict,
                        ffmpeg: str = "ffmpeg", workers: int = 2) -> None:
    """Pre-populate motion_cache.json for newly-merged 360 clips (2026-10-07)
    — same motivation as clip_scan.py's copy: music_driven.py --dry-run
    (Build Timeline) reads this cache instead of fabricating motion=0. The
    "stopped rider, camper passing" clip that triggered this fix was a 360
    clip, so this script needs the same hook, not just clip_scan.py.
    See CLAUDE.md "Wada music-driven"."""
    from media_probe import (motion_profile, motion_cache_fingerprint,
                             load_motion_cache, motion_cache_lookup, save_motion_cache)
    autocut = auto_dir / "autocut"
    mc_path = auto_dir / "motion_cache.json"
    mcache = load_motion_cache(mc_path)

    def _measure(scene):
        clip_path = autocut / f"{scene}.mp4"
        if motion_cache_lookup(mcache, scene, clip_path):
            return None
        fp = motion_cache_fingerprint(clip_path)
        if fp is None:
            return None
        dur = durations.get(scene, 6.0)
        peak_t, lvl = motion_profile(clip_path, duration=dur, ffmpeg_bin=ffmpeg)
        return scene, {"mtime": fp[0], "size": fp[1], "dur": dur, "peak": peak_t, "lvl": lvl}

    new = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in as_completed([pool.submit(_measure, s) for s in scenes]):
            res = fut.result()
            if res:
                mcache[res[0]] = res[1]
                new += 1
    save_motion_cache(mc_path, mcache)  # no valid_scenes prune — other producers own other entries
    if scenes:
        print(f"  Motion cache (360): {new} new, {len(scenes) - new} reused ({len(scenes)} clips)")


def merge_outputs(auto_dir: Path, new_rows: list[dict],
                  cam_sources: list[str], durations: dict,
                  ffmpeg: str = "ffmpeg", motion: bool = True) -> None:
    csv_path = auto_dir / "scene_scores_allcam.csv"
    existing: list[dict] = []
    cols = list(CSV_COLS)
    _seed = csv_path if csv_path.exists() else auto_dir / "scene_scores.csv"
    # Seeding from the main CSV matters: creating allcam from ONLY the 360
    # rows made every allcam-preferring consumer lose the normal footage
    # (audit #17).
    if _seed.exists():
        with open(_seed) as fh:
            rd = csv.DictReader(fh)
            cols = list(rd.fieldnames or cols)
            cols += ["view"] * ("view" not in cols)
            new_scenes = {r["scene"] for r in new_rows}
            # The rows of a recording come as a whole: a new set may be shorter
            existing = [r for r in rd if r.get("scene") not in new_scenes
                        and source_of(r.get("scene") or "") not in cam_sources]
    with open(csv_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in existing + new_rows:
            w.writerow({c: r.get(c, "") for c in cols})

    cs_path = auto_dir / "camera_sources.csv"
    seen: set[str] = set()
    lines: list[tuple[str, str]] = []
    if cs_path.exists():
        with open(cs_path) as fh:
            for row in csv.DictReader(fh):
                if row.get("source"):
                    lines.append((row["source"], row.get("camera", "")))
                    seen.add(row["source"])
    for s in cam_sources:
        if s not in seen:
            lines.append((s, CAMERA_360))
    with open(cs_path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["source", "camera"])
        w.writerows(lines)

    dc_path = auto_dir / "duration_cache.json"
    dc = {}
    if dc_path.exists():
        try:
            dc = json.loads(dc_path.read_text())
        except Exception:
            dc = {}
    dc.update(durations)
    dc_path.write_text(json.dumps(dc, indent=1))

    if new_rows and motion:
        _write_motion_cache(auto_dir, [r["scene"] for r in new_rows], durations, ffmpeg)


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("work_dir")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--clip-dur", type=float, default=6.0)
    ap.add_argument("--min-gap", type=float, default=30.0)
    ap.add_argument("--clips", help="clips of a recording by view, like \"" + CLIPS + "\"")
    ap.add_argument("--dir360", default="360",
                    help="subdir of work_dir with the .insv recordings")
    ap.add_argument("--no-track", dest="track", action="store_false",
                    default=True,
                    help="side views locked to the bike, following nothing")
    ap.add_argument("--jobs", type=int, help="recordings stitched at once")
    ap.add_argument("--accel", help="auto = MediaSDK on the GPU when it works, cpu = never")
    ap.add_argument("--stitch-size", help="size of the stitched 360 picture, WxH")
    ap.add_argument("--clip-size", help="size of the clips, WxH")
    ap.add_argument("--stitch-type", default="optflow",
                    choices=["optflow", "dynamicstitch"],
                    help="SDK stitch algorithm (dynamicstitch = faster)")
    a = ap.parse_args()
    hf_policy.apply()   # before the lazy torch/open_clip imports

    work_dir = Path(a.work_dir).resolve()
    dir360 = work_dir / a.dir360
    if not dir360.is_dir():
        sys.exit(f"no {a.dir360}/ directory in {work_dir}")

    cp = load_cfg(work_dir)
    if not cp.has_section("insta360"):
        cp.add_section("insta360")
    for key in ("jobs", "accel", "stitch_size", "clip_size", "clips"):
        if getattr(a, key) is not None:
            cp.set("insta360", key, str(getattr(a, key)))
    try:
        vars(a).update(settings(cp))
    except ValueError as e:
        sys.exit(str(e))
    out_w, out_h = map(int, a.clip_size.split("x"))
    sdk = sdk_binary(cp)
    if sdk is None:
        sys.exit("Insta360 MediaSDK not configured — set [paths] "
                 "insta360_mediasdk in config.ini (see README, 360 support)")
    ffmpeg = os.path.expanduser(cp.get("paths", "ffmpeg", fallback="ffmpeg"))
    ffprobe = str(Path(ffmpeg).parent / "ffprobe") if "/" in ffmpeg else "ffprobe"
    pos, neg, neg_w, phash = prompts(cp)
    if not pos:
        sys.exit("no [clip_prompts] positive in config.ini")

    pairs = discover(dir360)
    if not pairs:
        sys.exit(f"no VID_*_00_*.insv recordings in {dir360}")
    log(f"360 scan: {len(pairs)} recording pair(s) in {dir360}")

    auto_dir = work_dir / "_autoframe"
    i360_dir = auto_dir / "insta360"
    autocut = auto_dir / "autocut"
    autocut.mkdir(parents=True, exist_ok=True)

    _lock = acquire_lock(auto_dir)
    if _lock is None:
        sys.exit("Another 360 scan is already running for this project")
    try:
        for line in rename_old_clips(work_dir):
            log(line)
        return _main_locked(a, work_dir, dir360, out_w, out_h, cp, sdk,
                            ffmpeg, ffprobe, pos, neg, neg_w, phash,
                            pairs, auto_dir, i360_dir, autocut)
    finally:
        release_lock(_lock)


def _main_locked(a, work_dir, dir360, out_w, out_h, cp, sdk, ffmpeg, ffprobe,
                 pos, neg, neg_w, phash, pairs, auto_dir, i360_dir, autocut) -> int:
    # Reclaim tmp dirs from crashed prior runs (re-audit Medium #4): only
    # safe now that the lock proves no OTHER process is mid-run.
    _tmp_root = i360_dir / "tmp"
    if _tmp_root.is_dir():
        for _leftover in _tmp_root.iterdir():
            if _leftover.is_dir():
                shutil.rmtree(_leftover, ignore_errors=True)

    ahead = forward_yaws(a.forward, pairs, i360_dir / "forward.json", ffmpeg, ffprobe)
    seats = mounts(pairs, ahead, i360_dir / "bike", ffmpeg, ffprobe, a.forward is not None)

    begun = gravel.clock(work_dir, ffprobe)
    ride = gravel.ride_of(gravel.read(auto_dir), begun)
    done_dir = i360_dir / "done"
    # ── Pass 1: scan + select every pair (holds the CUDA model) ─────────────
    scorer = None
    plans: list[dict] = []
    emptied: list[str] = []
    failed: list[str] = []
    outcome = Outcome(auto_dir, [p["stem"] for p in pairs])

    def plan_of(pi: int, pair: dict) -> dict | None:
        """What to make of a recording, None when it gets no clips."""
        nonlocal scorer
        stem = pair["stem"]
        if pair["lrv"] is None:
            log("  ! no LRV preview — skipped (scan needs the LRV)")
            return None
        mount = seats[pi]
        log(f"  ahead is at {mount['forward']:.0f}° of the camera ({mount['origin']})")
        views = {name: v for name, v in mount["views"].items() if a.clips[name]}
        if mount["outline"] is None:
            log("  ! The bike could not be found in any recording: views straight back and to the sides, check the clips")
        else:
            log(f"  the rider is {'in the rear view' if mount['views']['rear']['rider'] else 'not in the rear view, the camera sits behind them'}"
                f" ({'seen' if mount['seen'] == 'here' else mount['seen']})")
        log("  views: " + ", ".join(f"{name} at {v['yaw']:.0f}° ({v['fov']:.0f}° wide"
                                        + (f", tilted {v['pitch']:+.1f}°)" if v["pitch"] else ")") for name, v in views.items()))
        for name in a.clips:
            if a.clips[name] and name not in views:
                log(f"  ! no {name} view: the rider or the bike cannot be kept out of it, its clips go to the others")
        fps, dur, ct = probe_fps_dur_ct(ffprobe, pair["vid00"])
        if dur < a.clip_dur:
            log(f"  · too short or damaged ({dur:.1f}s) — skipped")
            return None

        # A: scan (lazy model load — cache hits need no GPU)
        cache = i360_dir / "raw" / f"{pair['lrv'].stem}.json"
        key = {"interval": a.interval, "prompts": phash, "view": VIEW, "near": roadside.MEASURE, "ahead": round(mount["forward"], 1),
               "views": {name: [v["yaw"], v["pitch"], v["fov"]] for name, v in views.items()}}
        if scorer is None and not cached_scan(cache, key):
            log("  loading SigLIP2 …")
            scorer = make_scorer(pos, neg, neg_w)
        found = scan_lrv(pair["lrv"], cache, key, a.interval, {**mount, "views": views}, ffmpeg, scorer,
                         probe_fps_dur_ct(ffprobe, pair["lrv"])[0])
        if not found:
            return None

        # B: select
        made_of = settings_of(a, {**mount, "views": views})
        record = read_record(done_dir, stem)
        near = found.get("near", {})
        if near:
            log("  hidden by something close to the road: " + ", ".join(
                f"{name} {statistics.fmean(roadside.blocked(x, t - a.clip_dur / 2, t + a.clip_dur / 2) for t, _ in x):.0%}"
                for name, x in near.items() if x) + " of the time")
        refused, tally = refusals(mount, bike_view.sensors(pair["lrv"]), near, a.clip_dur,
                                  functools.partial(panoramas_of, ffmpeg, pair["lrv"], dur=a.clip_dur)), Counter()
        chosen = {"clips": a.clips, "prompts": phash, "min gap": a.min_gap, "interval": a.interval}
        usual, of_the_climb = ({**record, "clips": {n: c for n, c in record["clips"].items()
                                                    if (int(n) >= gravel.FIRST_NUMBER) == own}} for own in (False, True))
        wins = choose(usual, chosen, made_of, refused, lambda kept: select_windows(
            found["rows"], found["seated"], dur, a.clip_dur, a.min_gap, a.clips, a.interval, refused, kept, tally))
        for view, wanted in a.clips.items() if wins else ():
            why = ", ".join(f"{n} x {reason}" for (v, reason), n in tally.most_common() if v == view)
            if (got := sum(w["view"] == view for w in wins)) < wanted and view in views:
                log(f"  {view}: {got} clip(s) instead of {wanted}, the other views take over"
                    + (f"; moments refused: {why}" if why else ""))
        if "why" not in ride and stem in begun:
            wins += choose({**of_the_climb, "chosen": {}}, chosen, made_of, lambda view, start: "",
                           lambda _: windows_of_the_climb(ride, begun[stem], found, dur, a.clip_dur, a.interval, refused, wins),
                           gravel.FIRST_NUMBER)
        if not wins:
            log("  · no windows selected: the rider is not on the bike for long enough")
            if forget_recording(auto_dir, stem):
                log("  its clips from an earlier scan are removed")
                emptied.append(stem)
            return None
        plan = {"pair": pair, "wins": wins, "fps": fps, "ct": ct, "mount": {**mount, "views": views},
                "record": record, "chosen": chosen, "made_of": made_of, "refused": refused}
        plan["todo"] = to_make(plan, autocut)
        log(f"  windows: {len(wins)}  " + " ".join(
            f"{w['ts']:.0f}s/{w['view']}{'' if w in plan['todo'] else ' (stays)'}" for w in wins))
        return plan

    for pi, pair in enumerate(pairs):
        log(f"[{pi + 1:2d}/{len(pairs)}] {pair['stem']}")
        try:
            if plan := plan_of(pi, pair):
                plans.append(plan)
            else:
                outcome.set(pair["stem"], "")
        except Exception as e:
            failed.append(pair["stem"])
            outcome.set(pair["stem"], reason_of(e))
            log(f"  ! failed: {reason_of(e)}")
        if scorer is not None:
            free_card()

    # Free the SigLIP model BEFORE stitching — it would otherwise hold VRAM
    # while the SDK and NVENC need the same GPU.
    if scorer is not None:
        scorer = None
        _person_finder.cache_clear()
        free_card()
        log("Scan model released")

    stay = sum(len(p["wins"]) - len(p["todo"]) for p in plans)
    log(f"  {stay} clip(s) stay as they are")
    for why, stems in reasons_of(plans).items():
        log(f"  {len(stems)} clip(s) of {len(set(stems))} recording(s) to make: {why}")

    # ── Pass 2: stitch + assemble (optionally N pairs in parallel) ──────────
    # NVENC sessions are the scarce resource (consumer GPUs allow ~5):
    # bound them separately from SDK job count.
    enc_sem = threading.Semaphore(2)
    ctx = {"a": a, "ffmpeg": ffmpeg, "sdk": sdk, "auto_dir": auto_dir,
           "autocut": autocut, "i360_dir": i360_dir, "enc_sem": enc_sem,
           "out_w": out_w, "out_h": out_h, "stitcher": Stitcher(a.accel)}
    rows_of, durations, n_clips = {}, {}, 0

    def merge(stems: list[str], **how) -> None:
        rows = [row for stem in stems for row in rows_of.get(stem, [])]
        merge_outputs(auto_dir, rows, stems, durations, ffmpeg=ffmpeg, **how)
        save_manifest(auto_dir, rows, stems, durations)

    if any(p["todo"] for p in plans):
        ctx["stitcher"].check()
    log(f"[ 0/{len(plans)}] recordings ready, {a.jobs} at once")
    with ThreadPoolExecutor(max_workers=a.jobs) as ex:
        running = {ex.submit(_process_pair, p, ctx): p for p in plans}
        for i, fut in enumerate(as_completed(running), 1):
            stem = running[fut]["pair"]["stem"]
            rows, lengths, n_new, why = fut.result()
            n_clips += n_new
            if rows:
                rows_of[stem] = rows
                durations.update(lengths)
                merge([stem], motion=False)        # at once: a scan stopped later loses nothing
            outcome.set(stem, why)
            if why:
                failed.append(stem)
            log(f"[{i:2d}/{len(plans)}] recordings ready"
                + (f", {len(failed)} failed" if failed else ""))
    if failed:
        log(f"! Not all clips made, the next scan will try again: {', '.join(sorted(failed))}")

    if rows_of or emptied:
        merge([*emptied, *sorted(rows_of)])
        log(f"Done: {n_clips} new clip(s), {sum(map(len, rows_of.values()))} pool entries "
            f"({len(rows_of)} source file(s), camera=360)")
    else:
        log("Done: nothing new")
    return 0


def _process_pair(plan: dict, ctx: dict):
    """Phases C+D for one pair (thread-safe: writes only its own stitch dir,
    record and clip files; shared CSV/manifest merging stays in main).
    Returns (rows, durations, number of new clips, why some are missing or ""): the rows of
    every clip there is, also when making the others failed. Never raises: one worker's
    crash must not abort the others (audit TS#1)."""
    stem = _recording.stem = plan["pair"]["stem"]
    n_new, why = 0, ""
    try:
        n_new, complete = _process_pair_inner(plan, ctx)
        why = "" if complete else "not all clips could be made"
    except Exception as _e:
        why = reason_of(_e)
        log(f"! failed: {_e}")
    finally:
        _recording.stem = ""
    rows, lengths = [], {}
    for n, c in read_record(ctx["i360_dir"] / "done", stem)["clips"].items():
        scene = clip_name(stem, n)
        if not c.get("out") and (ctx["autocut"] / f"{scene}.mp4").exists():
            rows.append(_row(scene, {**c, "view": c["shown"]}))
            lengths[scene] = c["made"].get("clip length", ctx["a"].clip_dur)
    return rows, lengths, n_new, why


# ── how a scan ended ─────────────────────────────────────────────────────────

NOT_DONE = "the scan ended before it was ready"


def reason_of(e: Exception) -> str:
    """An error in a few words."""
    if type(e).__name__ == "OutOfMemoryError":
        return NO_MEMORY
    return (str(e).strip().splitlines() or [""])[0][:200] or type(e).__name__


class Outcome:
    """Why each recording has no new clips, "" when all is well. On disk from the start, so
    that ending() knows it also when the scan breaks off."""

    def __init__(self, auto_dir: Path, stems: list[str]):
        self._path, self._why = _outcome_path(auto_dir), dict.fromkeys(stems, NOT_DONE)
        self._save()

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _rewrite(self._path, json.dumps({"pid": os.getpid(), "recordings": self._why}, indent=1))

    def set(self, stem: str, why: str) -> None:
        self._why[stem] = why
        self._save()


def _outcome_path(auto_dir: Path) -> Path:
    return auto_dir / "insta360" / "last_scan.json"


def ending(auto_dir: Path, pid: int, code: int) -> list[str]:
    """What the user has to know after the scan with that process id and exit code: [] when
    all is well. For whoever started it, as the last lines of the log."""
    data = _read_json(_outcome_path(auto_dir), {})
    recordings = data.get("recordings", {}) if data.get("pid") == pid else {}
    failed = {stem: why for stem, why in recordings.items() if why}
    if not code and not failed:
        return []
    how = f"ended with an error (exit {code}), " if code else ""
    return [f"! 360 scan: {how}{len(failed)} of {len(recordings)} recording(s) without new clips"
            if recordings else f"! 360 scan: ended with an error before the first recording (exit {code}), see above",
            *(f"    {stem}: {why}" for stem, why in failed.items()),
            "  Run Analyze again to make them: what is ready is cached. "
            "Earlier clips stay, those of the other cameras can be used."]


# ── which clips stay ─────────────────────────────────────────────────────────

BEFORE = "made before there were views by where the rider is"


def clip_name(stem: str, n) -> str:
    return f"{stem}-clip-{int(n):03d}"


def settings_of(a, mount: dict):
    """view -> everything a clip of that view depends on besides its moment, None when there
    is no such view."""
    def made_of(view: str) -> dict | None:
        v = mount["views"].get(view)
        return v and {
            "view": VIEW, "clip length": a.clip_dur, "clip size": a.clip_size, "stitch size": a.stitch_size,
            "stitch type": a.stitch_type, "direction ahead": round(mount["forward"]),
            "view angles": [v["yaw"], v["pitch"], v["fov"], v["low"], v["high"]],
            "tracking": MAX_DEG_PER_SEC if a.track and v["low"] < v["high"] else 0.0}
    return made_of


def read_record(done_dir: Path, stem: str) -> dict:
    """
    What is known of the clips of a recording: {"chosen": how the moments were chosen, None
    = as now, "clips": {number: {ts, view, score, instead, shown, made, out}}}; shown: the
    view it got, made: settings_of() then, out: it could not be made. "before": there
    are clips, but nobody knows of what.
    """
    record = _read_json(done_dir / f"{stem}.json", None)
    if record:
        for c in record["clips"].values():
            c["made"].pop("rule for sides", None)          # until 2026-12-29, now choose() asks refusals()
        return record
    record = {"chosen": None, "clips": {}}
    for marker in done_dir.glob(f"{stem}.*"):               # until 2026-12-29: one for the whole set
        old = _read_json(marker, None)
        if not old or old.get("view") != VIEW:
            record["before"] = True
            continue
        for n, w in enumerate(old["windows"], 1):
            shown = old["shown"].get(str(n), w["view"])
            angles = old["views"][shown]
            record["clips"][str(n)] = {**w, "shown": shown, "out": n in old["left out"], "made": {
                **{k: old[k] for k in ("view", "clip length", "clip size", "stitch size", "stitch type", "direction ahead")},
                "view angles": angles, "tracking": 40.0 if old["tracking"] and angles[3] < angles[4] else 0.0}}
    return record


def choose(record: dict, chosen: dict, made_of, refused, select, first: int = 1) -> list[dict]:
    """
    The windows of a recording, those that stay or are made again under their old number
    with "n". select(kept): select_windows(). When the moments are chosen as before, the
    clips whose settings hold and that refusals() still allows stay whatever the others
    become; else all moments are chosen again and a clip stays when its own is among them.
    first: number of the first new one.
    """
    holds = [{**c, "n": n} for n, c in record["clips"].items()
             if c["made"] == made_of(c["shown"]) and not refused(c["shown"], c["ts"])]
    if record["chosen"] in (None, chosen):
        wins = select(holds)
    else:
        wins = []
        for w in select([]):
            same = next((c for c in holds if c["view"] == w["view"]
                         and abs(c["ts"] - w["ts"]) <= chosen["interval"] / 2), None)
            wins.append({**same, "score": w["score"]} if same else w)
    used = {w.get("n") for w in wins}
    free = (str(n) for n in itertools.count(first) if str(n) not in used)
    return [w if "n" in w else {**w, "n": next(free)} for w in wins]


def windows_of_the_climb(ride: dict, begun: float, found: dict, dur: float, clip_dur: float, interval: float,
                         refused, there: list[dict]) -> list[dict]:
    """select_windows() of what the ride up to a summit still lacks, see gravel.parts(): every
    view of the start and of the climb, and the view back from the summit, where the bike may
    stand and nobody has to sit on it. there: windows that are made anyway; begun: when the
    recording did."""
    wins = []
    # On gravel a rider sits in another way than on the road; only a helmet cut off counts
    seated = [(t, 0.0 if like == 0 else 1.0) for t, like in found["seated"]]
    for part, (first, last) in gravel.parts(ride).items():
        first, last = max(first - begun, 0.0), min(last - begun, dur)
        rows = [r for r in found["rows"] if first + clip_dur / 2 <= r[0] <= last - clip_dur / 2]
        has = [w for w in there if first <= w["ts"] and w["ts"] + clip_dur <= last]
        summit = part in ("arrival", "summit")
        views = {"rear": gravel.PART_MOMENTS[part]} if summit else dict.fromkeys(("rear", "left", "right"), 1)
        near = [w for w in [*there, *wins] if w not in has and first - gravel.PART_GAP_SEC < w["ts"] < last + gravel.PART_GAP_SEC]

        def not_now(view: str, start: float) -> str:
            if any(abs(start - w["ts"]) < gravel.PART_GAP_SEC for w in near):
                return "shown already"
            return "" if summit else refused(view, start)
        new = select_windows(rows, [] if summit else seated, dur, clip_dur, gravel.PART_GAP_SEC, views,
                             interval, not_now, has)
        wins += [w for w in new if w not in has]
    return wins


def to_make(plan: dict, autocut: Path) -> list[dict]:
    """The windows without a clip."""
    return [w for w in plan["wins"] if "made" not in w or not w.get("out")
            and not (autocut / f"{clip_name(plan['pair']['stem'], w['n'])}.mp4").exists()]


def reasons_of(plans: list[dict]) -> dict[str, list[str]]:
    """{why clips have to be made: [recording of each]}."""
    why: dict[str, list[str]] = {}
    for p in plans:
        stay = {w["n"] for w in p["wins"] if "made" in w}
        gone = []
        for n, c in p["record"]["clips"].items():
            now = p["made_of"](c["shown"]) or {}
            if n not in stay:
                gone.append("changed: " + ", ".join(k for k in now if c["made"].get(k) != now[k])
                            if c["made"] != now else p["refused"](c["shown"], c["ts"]) or "other moments chosen")
        for w in p["todo"]:
            reason = ("some of the files are gone" if "made" in w else gone.pop(0) if gone
                      else BEFORE if p["record"].get("before") else "new")
            why.setdefault(reason, []).append(p["pair"]["stem"])
    return why


def forget_clip(auto_dir: Path, scene: str) -> None:
    """Remove a clip this scan made, with the pictures and cuts made of it."""
    for old in (auto_dir / "autocut" / f"{scene}.mp4", auto_dir / "frames" / f"{scene}.jpg",
                auto_dir / "frames_cc" / f"{scene}.jpg", *(auto_dir / "trimmed").glob(f"{scene}_*")):
        old.unlink(missing_ok=True)


def forget_recording(auto_dir: Path, stem: str) -> bool:
    """Remove the clips of a recording that gets none any more. True when it had some."""
    old = [clip.stem for clip in (auto_dir / "autocut").glob(f"{stem}-clip-*.mp4")]
    for scene in old:
        forget_clip(auto_dir, scene)
    for marker in (_manifest_path(auto_dir).parent / "done").glob(f"{stem}.*"):
        marker.unlink()
    return bool(old)


def _process_pair_inner(plan: dict, ctx: dict) -> tuple[int, bool]:
    """(number of new clips, whether none is missing). The record on disk always tells the
    truth about the files, so a scan may be stopped anywhere."""
    a, ffmpeg, sdk = ctx["a"], ctx["ffmpeg"], ctx["sdk"]
    auto_dir, autocut, i360_dir = ctx["auto_dir"], ctx["autocut"], ctx["i360_dir"]
    enc_sem, out_w, out_h = ctx["enc_sem"], ctx["out_w"], ctx["out_h"]
    pair, wins, todo, fps, ct = plan["pair"], plan["wins"], plan["todo"], plan["fps"], plan["ct"]
    stem, mount = pair["stem"], plan["mount"]
    clips = dict(plan["record"]["clips"])

    def save() -> None:
        record = i360_dir / "done" / f"{stem}.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        _rewrite(record, json.dumps({"chosen": plan["chosen"], "clips": clips}, indent=1))
        for old in record.parent.glob(f"{stem}.*"):
            if old != record:
                old.unlink()

    stitch_dir = i360_dir / "tmp" / f"{stem}.{os.getpid()}"
    if todo:
        # Unique per invocation: overlapping scans of one project must not
        # delete each other's frames or interleave SDK logs (audit TS#2).
        if stitch_dir.exists():
            shutil.rmtree(stitch_dir)
        log(f"stitching {len(todo)} window(s) via MediaSDK …")
        idx_map = stitch_windows(sdk, pair, todo, fps, a.clip_dur, stitch_dir, ctx["stitcher"],
                                 a.stitch_size, a.stitch_type)
        if not idx_map:                  # nothing on disk was touched
            shutil.rmtree(stitch_dir, ignore_errors=True)
            return 0, False

    stay = {w["n"]: w for w in wins if "made" in w}
    for n in list(clips):
        if n in stay:
            clips[n] = {k: v for k, v in stay[n].items() if k != "n"}
        elif clips[n]["made"] == plan["made_of"](clips[n]["shown"]):     # its moment is not wanted any more
            del clips[n]
            forget_clip(auto_dir, clip_name(stem, n))
    save()

    made = 0
    for wi, w in enumerate(todo):
        if wi not in idx_map:
            continue
        n = w["n"]
        scene = clip_name(stem, n)
        clip = autocut / f"{scene}.mp4"
        window = {k: w[k] for k in ("ts", "view", "score", "instead")}
        idxs = idx_map[wi]
        turns, view, why = attitude(ffmpeg, pair["lrv"], stitch_dir, idxs, fps), None, "too dark or plain to tell where it looks"
        if turns is not None:
            heading, poses = heading_and_poses(mount["axes"], turns)
            # Now that the lean is known for certain: keep the rider out of every frame
            for name in [w["view"], *w["instead"]]:
                if view := bike_view.view(mount["outline"], name, poses[::POSE_STEP]):
                    break
            why = "no view without the rider in it"
        if view is None:
            log(f"! clip {n} left out: {why}")
            forget_clip(auto_dir, scene)
            clips[n] = {**window, "shown": w["view"], "out": True, "made": plan["made_of"](w["view"])}
            save()
            continue
        if name != w["view"]:
            log(f"clip {n}: {name} instead of {w['view']}, the bike leans too far to keep the rider out of it")
        yaws = (heading + view["yaw"]).tolist()
        path, how = None, "locked to the bike"
        if a.track and view["low"] < view["high"]:
            path = track_window(stitch_dir, idxs, fps, view["fov"], yaws, (heading + view["low"]).tolist(),
                                (heading + view["high"]).tolist(), view["pitch"])
            how = "tracked" if path else how
        path = path or [(y, view["pitch"]) for y in yaws]
        fresh = stitch_dir / clip.name
        with enc_sem:
            ok = assemble_clip(ffmpeg, stitch_dir, idxs, fps, path, view["fov"], fresh,
                               pair["vid00"], w["ts"], a.clip_dur, ct, out_w, out_h)
        if not ok:
            continue
        clips.pop(n, None)
        save()
        forget_clip(auto_dir, scene)
        fresh.replace(clip)
        clips[n] = {**window, "shown": name, "out": False, "made": plan["made_of"](name)}
        save()
        made += 1
        first, last = ((path[k][0] - heading[k]) % 360 for k in (0, -1))
        log(f"clip {n}: {name}, {view['fov']:.0f}° wide, {how} (at {first:.0f}→{last:.0f}° to the ride, "
            f"pitch {view['pitch']:+.0f}°)")
    shutil.rmtree(stitch_dir, ignore_errors=True)

    ready = {w["n"] for w in wins if (c := clips.get(w["n"])) and c["made"] == plan["made_of"](c["shown"])}
    complete = len(ready) == len(wins)
    if complete:                         # what is left of an earlier, longer set
        for n in clips.keys() - ready:
            del clips[n]
        save()
        for old in autocut.glob(f"{stem}-clip-*.mp4"):
            if old.stem not in {clip_name(stem, n) for n in clips if not clips[n]["out"]}:
                forget_clip(auto_dir, old.stem)
    for n, c in clips.items():
        scene = clip_name(stem, n)
        if not c["out"] and not (auto_dir / "frames" / f"{scene}.jpg").exists():
            extract_pool_frame(ffmpeg, autocut / f"{scene}.mp4", auto_dir / "frames", scene)
    log(f"clips: {len(wins) - len(todo)} stay, {made} of {len(todo)} made")
    return made, complete


def acquire_lock(auto_dir: Path):
    """Cross-process lock keyed by the resolved project dir (re-audit High
    #2): the manual endpoint's job-based guard never saw the automatic
    analyze-time scan, since that one runs in-process from pipeline.py with
    no Job object. A lock file works for both entry points and the CLI.
    Returns the lock Path on success, None if another live process holds it.

    PID-reuse note: execve (used by hf_policy.retry_online_or_return for an
    offline-cache-miss retry) replaces the program image but KEEPS the PID —
    main() runs from scratch and calls this again. Without recognizing our
    own PID as already-held, the re-exec'd process would read its own lock
    file and refuse to proceed, permanently defeating the retry (re-audit
    High #1, reproduced in production). Self-PID is therefore always a hit.
    """
    lock = auto_dir / "insta360" / ".scan.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _attempt in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                _pid = int(lock.read_text().strip())
            except (ValueError, OSError):
                return None   # unreadable — can't tell, don't guess
            if _pid == os.getpid():
                return lock   # our own lock, surviving an execve re-exec
            try:
                os.kill(_pid, 0)
                return None   # a live process holds it
            except ProcessLookupError:
                pass   # looks dead — fall through to a verified reclaim
            except (PermissionError, OSError):
                return None   # can't tell — treat as held, don't guess
            # TOCTOU guard (re-audit Medium #3): re-read right before
            # unlinking. If the PID changed since the check above, another
            # process already reclaimed or renewed it — don't blindly
            # unlink what might now be someone else's live lock. This
            # narrows, but does not fully eliminate, the race; a kernel
            # advisory lock (fcntl.flock) would close it completely and is
            # a reasonable future upgrade if this ever bites in practice.
            try:
                _pid2 = int(lock.read_text().strip())
            except (ValueError, OSError):
                return None
            if _pid2 != _pid:
                return None
            lock.unlink(missing_ok=True)
            continue
    return None


def release_lock(lock: Path | None) -> None:
    if lock is not None:
        lock.unlink(missing_ok=True)


def _row(scene: str, w: dict) -> dict:
    return {"scene": scene, "score": w["score"], "pos_score": "",
            "neg_score": "", "aesthetic_score": "", "offset_sec": w["ts"],
            "avg_brightness": "", "view": w["view"]}


if __name__ == "__main__":
    sys.exit(main())
