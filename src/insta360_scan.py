#!/usr/bin/env python3
"""insta360_scan.py — 360° footage → auto-reframed clips for the pool.

Pipeline (per project with a 360/ subdir of Insta360 X-series recordings):
  A. scan     LRV (dual-fisheye preview) → equirect → N yaw views every
              --interval s → SigLIP2 scores with [clip_prompts]  (GPU)
  B. select   per file: top windows (score peaks, min time gap), best yaw
  C. stitch   MediaSDKTest: ONE invocation per VID _00_/_10_ pair exporting
              the frames of ALL selected windows as jpg (FlowState,
              optflow). The SDK seeks — cost
              scales with window count, not file length.
  D. assemble per window: the picked direction found again in the stitched
              frames (heading_shift), tracking, flat view → NVENC clip 
              + AAC audio from the source .insv; creation_time metadata
              = source start + window offset.
  E. merge    scene_scores_allcam.csv, camera_sources.csv (camera="360"),
              duration_cache.json, frames/{scene}.jpg.

The Insta360 MediaSDK is a licensed, user-supplied dependency (EULA forbids
redistribution): [paths] insta360_mediasdk in config.ini must point at the
MediaSDKTest binary. Nothing from the SDK ships with this repo.

Caches in _autoframe/insta360/: raw scores per LRV (interval/yaws/prompts
hash) and a done-marker per stitched window set — re-runs are incremental.

Usage:
  python3 insta360_scan.py <work_dir> [--interval 2] [--yaws 8]
      [--clip-dur 6] [--min-gap 30] [--per-file 8]
      [--jobs 2] [--stitch-size 3840x1920] [--clip-size 1920x1080]
  The last three default to [insta360] jobs, stitch_size, clip_size.
"""
import argparse
import configparser
import csv
import functools
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import frame_store
import picture
from cameras import CAMERA_360, SUFFIX_360, source_name
from media_probe import (INSV_EXT, creation_epoch, motion_cache_fingerprint,
                         parse_creation_time)
from scene_id import source_of
from scene_marks import POSITIONS_FILE, RENAMED_FILE, rename_slots

MODEL = "ViT-SO400M-16-SigLIP2-384"
PRETRAINED = "webli"
VIEW_W, VIEW_H = 480, 270
H_FOV = 100
V_FOV = math.degrees(2 * math.atan(math.tan(math.radians(H_FOV / 2)) * VIEW_H / VIEW_W))   # square pixels
LRV_ROLL = 90            # sideways bike mount; SDK output is gyro-levelled,
                         # the roll only matters for the cheap LRV scan
LRV_EQUIRECT = f"v360=input=dfisheye:output=e:ih_fov=190:iv_fov=190:roll={LRV_ROLL}"
STITCH_SIZE = "3840x1920"
CLIP_SIZE = "1920x1080"
# How a clip gets its view out of the stitched picture. A change here makes every
# clip again: 1 = scan directions taken as they are and a picture 11% too tall,
# 2 = directions through heading_shift(), true proportions.
VIEW = 2
BATCH = 64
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
_FORCE_CPU_ACCEL = threading.Event()   # set after the first auto→cpu fallback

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
    """[insta360] jobs, stitch_size, clip_size, forward_yaw_deg (None = measured)."""
    def size(key: str, default: str, ratio: float) -> str:
        text = cp.get("insta360", key, fallback="").strip().lower() or default
        m = re.fullmatch(r"(\d{3,5})x(\d{3,5})", text)
        if not m or int(m[1]) % 2 or int(m[2]) % 2 or abs(int(m[1]) / int(m[2]) - ratio) > 0.01:
            raise ValueError(f"[insta360] {key} = {text}: expected a size like {default}")
        return text
    jobs = cp.get("insta360", "jobs", fallback="").strip() or "2"
    if not jobs.isdigit() or not 1 <= int(jobs) <= 8:
        raise ValueError(f"[insta360] jobs = {jobs}: expected a number from 1 to 8")
    ahead = cp.get("insta360", "forward_yaw_deg", fallback="").strip().lower()
    try:
        forward = None if ahead in ("", "auto") else float(ahead) % 360
    except ValueError:
        raise ValueError(f"[insta360] forward_yaw_deg = {ahead}: expected degrees or auto") from None
    return {"jobs": int(jobs), "forward": forward, "stitch_size": size("stitch_size", STITCH_SIZE, 2),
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

def cached_views(cache: Path, interval: float, phash: str) -> dict[int, list[tuple]]:
    """{yaw: [(ts, yaw, score)]} of every view already scored with these settings."""
    d = _read_json(cache, {})
    if d.get("interval") != interval or d.get("prompts_hash") != phash:
        return {}
    views: dict[int, list[tuple]] = {y: [] for y in d.get("yaws", [])}
    for row in d["rows"]:
        views[row[1]].append(tuple(row))
    return views


def scan_lrv(lrv: Path, cache: Path, interval: float, wanted: list[int],
             phash: str, ffmpeg: str, scorer, dur: float) -> list[tuple]:
    """[(ts, yaw, score)] of the wanted views; only those not in the cache are made."""
    from media_probe import sampled_frame_ts
    views = cached_views(cache, interval, phash)
    yaws = [y for y in wanted if y not in views]
    if not yaws:
        return [row for y in wanted for row in views[y]]
    log(f"    extracting {len(yaws)} yaw views every {interval:g}s …")
    with tempfile.TemporaryDirectory(prefix="i360scan_") as _td:
        td = Path(_td)
        parts = [f"[0:v]fps=1/{interval},"
                 f"{LRV_EQUIRECT},"
                 f"split={len(yaws)}" + "".join(f"[e{i}]" for i in range(len(yaws)))]
        maps = []
        for i, yaw in enumerate(yaws):
            d = td / f"y{yaw:03d}"
            d.mkdir()
            syaw = yaw - 360 if yaw > 180 else yaw
            parts.append(f"[e{i}]v360=e:flat:h_fov={H_FOV}:v_fov={V_FOV}:"
                         f"yaw={syaw}:w={VIEW_W}:h={VIEW_H}[v{i}]")
            maps += ["-map", f"[v{i}]", "-q:v", "4", str(d / "%05d.jpg")]
        # Decoding takes nearly all the time: on the GPU, or on the CPU without one
        for decoder in (["-hwaccel", "cuda"], []):
            r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *decoder,
                                "-i", str(lrv), "-filter_complex", ";".join(parts),
                                *maps], capture_output=True)
            if r.returncode == 0:
                break
        else:
            log(f"  ! scan extract failed for {lrv.name}: "
                f"{r.stderr.decode()[-200:]}")
            return []
        items = []
        for yaw in yaws:
            for p in sorted((td / f"y{yaw:03d}").glob("*.jpg")):
                items.append((p, sampled_frame_ts(int(p.stem) - 1, interval, dur), yaw))
        rows = scorer(items)
    for y in yaws:
        views[y] = [tuple(r) for r in rows if r[1] == y]
    cache.parent.mkdir(parents=True, exist_ok=True)
    _rewrite(cache, json.dumps({"interval": interval, "yaws": sorted(views), "prompts_hash": phash,
                                "rows": [row for y in sorted(views) for row in views[y]]}))
    return [row for y in wanted for row in views[y]]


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

    def scorer(items):
        rows = []
        for i in range(0, len(items), BATCH):
            if i and (i // BATCH) % 20 == 0:
                log(f"    scored {i}/{len(items)} views")
            chunk = items[i:i + BATCH]
            imgs = _t.stack([preprocess(Image.open(p).convert("RGB"))
                             for p, _, _ in chunk]).to(dev)
            with _t.no_grad(), _t.amp.autocast(
                    device_type=dev, enabled=(dev == "cuda")):
                f = model.encode_image(imgs); f /= f.norm(dim=-1, keepdim=True)
                s = ((f @ pf.T.to(f.dtype)).mean(1)
                     - (f @ nf.T.to(f.dtype)).mean(1) * neg_w)
            for (_, ts, yaw), sc in zip(chunk, s.float().cpu().tolist()):
                rows.append([ts, yaw, sc])
        return rows

    return scorer


# ── phase B: select ──────────────────────────────────────────────────────────

# The front half of the sphere is never used: the helmet camera has it (user policy,
# 2026-10-01). Where "ahead" is depends on how the camera sits, see forward_yaws().
FORWARD_EXCLUDE_HALF_DEG = 90.0


def _is_forward(yaw: float, forward_yaw: float = 0.0) -> bool:
    """True if yaw lies within FORWARD_EXCLUDE_HALF_DEG of the way ahead (both raw)."""
    d = abs(((float(yaw) - forward_yaw + 180) % 360) - 180)  # signed distance, in [0,180]
    return d < FORWARD_EXCLUDE_HALF_DEG


def select_windows(rows, dur_limit: float, clip_dur: float,
                   min_gap: float, per_file: int,
                   forward_yaw: float = 0.0) -> list[dict]:
    """Greedy peaks: [{ts, yaw, score}], ts = window START, clamped to file.
    Forward-hemisphere candidates are dropped before ranking (see
    FORWARD_EXCLUDE_HALF_DEG / forward_yaw) — right/left/back only, same
    coverage the helmet cam doesn't already give us."""
    if dur_limit < clip_dur:
        return []
    rows = [r for r in rows if not _is_forward(r[1], forward_yaw)]
    picked: list[dict] = []
    for ts, yaw, sc in sorted(rows, key=lambda r: -r[2]):
        if any(abs(ts - p["_center"]) < min_gap for p in picked):
            continue
        start = max(0.0, min(ts - clip_dur / 2, dur_limit - clip_dur))
        picked.append({"ts": round(start, 3), "yaw": int(yaw),
                       "score": round(sc, 5), "_center": ts})
        if len(picked) >= per_file:
            break
    for p in picked:
        p.pop("_center")
    return sorted(picked, key=lambda p: p["ts"])


# ── phase C: stitch ──────────────────────────────────────────────────────────

def stitch_windows(sdk: Path, pair: dict, windows: list[dict], fps: float,
                   clip_dur: float, out_dir: Path,
                   stitch_size: str = STITCH_SIZE,
                   stitch_type: str = "optflow") -> dict | None:
    """One MediaSDKTest run for all windows → jpgs in out_dir.
    Returns {window_idx: [frame indices]} or None on failure."""
    frames_per = max(1, round(clip_dur * fps))
    idx_map: dict[int, list[int]] = {}
    all_idx: list[int] = []
    for wi, w in enumerate(windows):
        first = round(w["ts"] * fps)
        idxs = list(range(first, first + frames_per))
        idx_map[wi] = idxs
        all_idx += idxs
    out_dir.mkdir(parents=True, exist_ok=True)
    # A window takes 75-130 s, more with a larger picture and other recordings beside it
    w, h = map(int, stitch_size.split("x"))
    _budget = int(600 + 240 * len(windows) * max(1.0, w * h / (3840 * 1920)))
    _logf = out_dir / "sdk.log"   # inside the per-invocation dir
    # Rendering accel: try auto first; broken GPU paths either segfault or
    # render black frames — the SDK's documented remedy is
    # -image_processing_accel cpu. Once one file needed the cpu retry, the
    # rest of the run skips the doomed auto attempt (same environment).
    _accels = ("cpu",) if _FORCE_CPU_ACCEL.is_set() else ("auto", "cpu")
    for _accel in _accels:
        cmd = [str(sdk),
               "-inputs", str(pair["vid00"]), str(pair["vid10"]),
               "-image_sequence_dir", str(out_dir),
               "-image_type", "jpg",
               "-export_frame_index", "-".join(map(str, all_idx)),
               "-stitch_type", stitch_type,
               "-output_size", stitch_size,
               # FlowState only, no DirectionLock. It levels the horizon, but its
               # yaw 0 is a heading of its own, not the camera's: heading_shift()
               # translates the directions the scan picked.
               "-enable_flowstate",
               "-image_processing_accel", _accel,
               "-model_root_dir", str(sdk.parent / "models") + "/"]
        # SDK stdout goes to a FILE, not a pipe buffer: a misbehaving run
        # can spam progress/errors for minutes and capture_output=True holds
        # all of it in RAM (this OOM-killed the module at 30 GB once).
        try:
            with open(_logf, "w") as _lf:
                r = subprocess.run(cmd, stdout=_lf, stderr=subprocess.STDOUT,
                                   text=True, timeout=_budget)
        except subprocess.TimeoutExpired:
            log(f"  ! stitch timed out (> {_budget}s)")
            return None
        try:
            with open(_logf, errors="replace") as _lf:
                _lf.seek(0, os.SEEK_END)
                _sz = _lf.tell()
                _lf.seek(max(0, _sz - 4000))
                out = _lf.read()
        except OSError:
            out = ""
        # Argument errors DO return non-zero; runtime errors print to stdout
        # and still exit 0 — validate artifacts + feature status instead.
        produced_files = sorted(out_dir.glob("*.jpg"))
        produced = len(produced_files)
        # The SDK's error callback prints lines starting with "error:"; a
        # plain substring match also caught benign "glGetError:" GL spam.
        _err_line = any(l.strip().lower().startswith("error:")
                        for l in out.splitlines())
        # Headless-GL trap: a broken GPU path renders BLACK frames while
        # reporting success — sample a few frames and reject an all-black
        # export so the cpu retry kicks in.
        _black = False
        if produced:
            try:
                from PIL import Image
                import numpy as _np
                _samples = [produced_files[0],
                            produced_files[produced // 2],
                            produced_files[-1]]
                _black = all(
                    _np.asarray(Image.open(p).convert("L")).mean() < 2.0
                    for p in _samples)
            except Exception:
                _black = False
        if _black:
            log(f"  ! stitch produced black frames "
                f"(accel={_accel}) — broken GPU render path")
        if (r.returncode == 0 and produced >= len(all_idx) * 0.98
                and not _err_line and not _black):
            if _accel == "cpu":
                log("    (image processing on CPU — no usable GPU render here)")
                _FORCE_CPU_ACCEL.set()
            if "flowstate: ON" not in out:
                log("  ! warning: FlowState not confirmed "
                    "(gyro missing?) — horizon may roll")
            return idx_map
        log(f"  ! stitch incomplete (accel={_accel}, "
            f"rc={r.returncode}): {produced}/{len(all_idx)} frames; "
            f"tail: {out[-300:]}")
        for _p in out_dir.glob("*.jpg"):
            _p.unlink(missing_ok=True)
    return None


# ── phase D2: object-lock tracking ───────────────────────────────────────────
# Reproject–track–recenter: render a flat view at the current yaw/pitch,
# let a tracker measure the target's offset from centre, convert the offset
# to Δyaw/Δpitch, repeat. Distant landmarks (hills, castles) drift slowly
# across the sphere — the angular-velocity clamp naturally rejects close
# parallax objects the lock cannot follow anyway.

TRACK_W, TRACK_H = 960, 540
MAX_DEG_PER_SEC = 40.0
READ_AHEAD = 5                    # 22 MB each
PITCH_LIMIT = 25.0
TRACK_OK_RATIO = 0.9


def _make_ray_grid(w: int, h: int, h_fov: float, v_fov: float):
    import numpy as np
    xs = np.linspace(-1, 1, w, dtype=np.float32) * np.tan(np.radians(h_fov / 2))
    ys = np.linspace(-1, 1, h, dtype=np.float32) * np.tan(np.radians(v_fov / 2))
    gx, gy = np.meshgrid(xs, ys)
    gz = np.ones_like(gx)
    n = np.sqrt(gx * gx + gy * gy + 1.0)
    return tuple((g / n).astype(np.float32) for g in (gx, gy, gz))


def _view_map(rays, yaw_deg: float, pitch_deg: float, w: int, h: int, lib):
    """Where in a w x h equirect frame each pixel of a gnomonic view comes from.
    Centre pixel looks at lon=yaw (matches ffmpeg v360 yaw), y axis points down.
    lib: numpy or torch, whichever the rays are of."""
    gx, gy, gz = rays
    p, y_ = math.radians(pitch_deg), math.radians(yaw_deg)
    cp, sp, cw, sw = math.cos(p), math.sin(p), math.cos(y_), math.sin(y_)
    ry = gy * cp - gz * sp
    rz1 = gy * sp + gz * cp
    lon = lib.arctan2(gx * cw + rz1 * sw, rz1 * cw - gx * sw)
    lat = lib.arcsin(lib.clip(ry, -1.0, 1.0))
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

    def __init__(self, w: int, h: int, gpu: bool = True):
        self.rays, self.on_gpu = _make_ray_grid(w, h, H_FOV, V_FOV), None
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
        angles(i) gives (yaw, pitch) of frame i when its turn comes. Reading the JPEGs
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
                yield self.view(frame, *angles(i))

    def view(self, frame, yaw: float, pitch: float):
        import cv2
        import numpy as np
        h, w = frame.shape[:2]
        if self.on_gpu:
            import torch
            try:
                eq = torch.from_numpy(frame).cuda().permute(2, 0, 1)
                # One more column, the first again: views may cross the seam
                eq = torch.cat([eq, eq[:, :, :1]], 2)[None].float()
                mx, my = _view_map(self.on_gpu, yaw, pitch, w, h, torch)
                grid = torch.stack([mx * 2 / w - 1, my * 2 / (h - 1) - 1], -1)[None]
                out = torch.nn.functional.grid_sample(eq, grid, mode="bilinear",
                                                      padding_mode="border", align_corners=True)
                return out[0].permute(1, 2, 0).round().byte().cpu().numpy()
            except RuntimeError as e:
                self._cpu(e)
        mx, my = _view_map(self.rays, yaw, pitch, w, h, np)
        return cv2.remap(frame, mx.astype(np.float32), my.astype(np.float32), cv2.INTER_LINEAR,
                         borderMode=cv2.BORDER_WRAP)


def heading_shift(ffmpeg: str, lrv: Path, jpg_dir: Path, idxs: list, fps: float) -> list[float] | None:
    """
    Per frame: degrees to add to a direction in the LRV (where the scan picks yaws, fixed
    to the camera) to get the same direction in the stitched frame, which FlowState turns.
    Found by matching both panoramas at a few moments; None when none of them match.
    """
    import cv2
    import numpy as np
    w, h = 1536, 768

    def features(img):
        band = np.zeros((h, w), np.uint8)
        band[h // 4:h * 2 // 3] = 255                  # no sky above, no bike below
        return cv2.SIFT_create(4000).detectAndCompute(img, band)

    def measure(k: int) -> float | None:
        stitched = cv2.imread(str(jpg_dir / f"{idxs[k]}.jpg"), cv2.IMREAD_GRAYSCALE)
        raw = subprocess.run(
            [ffmpeg, "-v", "error", "-ss", f"{idxs[k] / fps:.3f}", "-i", str(lrv), "-frames:v", "1", "-vf",
             f"{LRV_EQUIRECT}:w={w}:h={h}", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
        if stitched is None or len(raw) != w * h:
            return None
        kp, desc = features(cv2.resize(stitched, (w, h), interpolation=cv2.INTER_AREA))
        kp_lrv, desc_lrv = features(np.frombuffer(raw, np.uint8).reshape(h, w))
        if desc is None or desc_lrv is None or len(kp_lrv) < 2:
            return None
        pairs = cv2.BFMatcher().knnMatch(desc, desc_lrv, k=2)
        turn = np.array([(kp[a.queryIdx].pt[0] - kp_lrv[a.trainIdx].pt[0]) / w * 360
                         for a, b in pairs if a.distance < 0.75 * b.distance])
        if len(turn) < 20:
            return None
        off = np.abs((turn[None] - np.arange(0, 360, 2)[:, None] + 180) % 360 - 180) < 6
        best = int(off.sum(1).argmax())
        if off[best].sum() < len(turn) / 2:
            return None
        return float(best * 2 + np.median((turn[off[best]] - best * 2 + 180) % 360 - 180))

    at = sorted({round(x) for x in np.linspace(0, len(idxs) - 1, 7)})
    with ThreadPoolExecutor(READ_AHEAD) as pool:
        found = [(k, v) for k, v in zip(at, pool.map(measure, at)) if v is not None]
    if not found:
        return None
    k, v = zip(*found)
    return np.interp(range(len(idxs)), k, np.unwrap(v, period=360)).tolist()


def behind_bike(yaw0: float, forward_yaw: float, shift: list[float]) -> list[float]:
    """Per frame: the direction opposite to forward in the stitched frame, on the same turn as yaw0."""
    behind = [forward_yaw + 180 + x for x in shift]
    turns = 360 * round((yaw0 - behind[len(behind) // 2]) / 360)
    return [b + turns for b in behind]


def off_the_front(yaw: float, behind: float) -> float:
    """The nearest direction that is not in the hemisphere ahead."""
    reach = 180 - FORWARD_EXCLUDE_HALF_DEG
    return max(behind - reach, min(behind + reach, yaw))


def _make_tracker():
    import cv2
    for attr in ("TrackerCSRT_create", "TrackerMIL_create"):
        fn = getattr(cv2, attr, None) or getattr(
            getattr(cv2, "legacy", None) or object, attr, None)
        if fn:
            return fn()
    return None


def track_window(jpg_dir: Path, idxs: list, fps: float, yaw0: float, behind: list[float],
                 gpu: bool = True):
    """(trajectory [(yaw,pitch)] aligned with idxs) or None when tracking
    is unavailable/unreliable — caller falls back to a fixed yaw.
    behind: behind_bike(); the view never turns into the hemisphere ahead of it."""
    try:
        import cv2  # noqa: F401
        import numpy as np  # noqa: F401
    except ImportError:
        return None
    if _make_tracker() is None:
        return None
    reframer = Reframer(TRACK_W, TRACK_H, gpu)
    max_step = MAX_DEG_PER_SEC / fps

    def _run(order):                  # positions in idxs
        yawp, pitchp = float(yaw0), 0.0
        tracker, out, ok_ct = None, [], 0
        views = reframer.views([jpg_dir / f"{idxs[k]}.jpg" for k in order], lambda _: (yawp, pitchp))
        for k, view in zip(order, views):
            if view is None:
                return None, 0
            if tracker is None:
                bw, bh = int(TRACK_W * 0.3), int(TRACK_H * 0.3)
                tracker = _make_tracker()
                tracker.init(view, (TRACK_W // 2 - bw // 2,
                                    TRACK_H // 2 - bh // 2, bw, bh))
                out.append((yawp, pitchp))
                ok_ct += 1
                continue
            ok, box = tracker.update(view)
            if ok and box[2] > 4 and box[3] > 4:
                cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
                dyaw = (cx - TRACK_W / 2) / TRACK_W * H_FOV
                dpitch = -(cy - TRACK_H / 2) / TRACK_H * V_FOV
                yawp += max(-max_step, min(max_step, dyaw))
                pitchp = max(-PITCH_LIMIT,
                             min(PITCH_LIMIT,
                                 pitchp + max(-max_step, min(max_step, dpitch))))
                ok_ct += 1
            yawp = off_the_front(yawp, behind[k])
            out.append((yawp, pitchp))
        return out, ok_ct

    mid = len(idxs) // 2          # window is centred on the scan peak
    fwd, fwd_ok = _run(range(mid, len(idxs)))
    bwd, bwd_ok = _run(range(mid, -1, -1))
    if fwd is None or bwd is None:
        return None
    if (fwd_ok + bwd_ok - 2) / max(1, len(idxs)) < TRACK_OK_RATIO:
        return None
    traj = list(reversed(bwd))[:-1] + fwd
    # Runaway guard: a tracker sliding off the subject reports "ok" while
    # panning 100°+ across a 6s window (seen in production logs). A genuine
    # landmark pass stays well under this; reject and fall back to fixed yaw.
    _yaws_all = [t[0] for t in traj]
    if max(_yaws_all) - min(_yaws_all) > 90.0:
        return None

    def _smooth(vals, w=7):
        return [sum(vals[max(0, i - w // 2):i + w // 2 + 1])
                / (min(len(vals), i + w // 2 + 1) - max(0, i - w // 2))
                for i in range(len(vals))]

    return list(zip(map(off_the_front, _smooth([t[0] for t in traj]), behind),
                    _smooth([t[1] for t in traj])))


def assemble_clip(ffmpeg: str, jpg_dir: Path, idxs: list, fps: float,
                     path: list, out: Path, src: Path, ts: float, dur: float,
                     ct_epoch, out_w: int, out_h: int, gpu: bool = True) -> bool:
    """path: (yaw, pitch) of every frame → rawvideo pipe → NVENC, sound of the recording."""
    meta = []
    if ct_epoch is not None:
        iso = datetime.fromtimestamp(ct_epoch + ts, tz=timezone.utc)\
            .strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        meta = ["-metadata", f"creation_time={iso}"]
    reframer = Reframer(out_w, out_h, gpu)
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
            "gps_turn_max", "gps_altitude_avg", "gps_alt_change_max"]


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
    p.write_text(json.dumps({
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
    """Scene names owned by the 360 scan — pipeline cleanup must skip them."""
    p = _manifest_path(auto_dir)
    if not p.exists():
        return set()
    try:
        return {r["scene"] for r in json.loads(p.read_text()).get("rows", [])}
    except Exception:
        return set()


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
                  ffmpeg: str = "ffmpeg") -> None:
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
            cols = rd.fieldnames or cols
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

    if new_rows:
        _write_motion_cache(auto_dir, [r["scene"] for r in new_rows], durations, ffmpeg)


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("work_dir")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--yaws", type=int, default=8)
    ap.add_argument("--clip-dur", type=float, default=6.0)
    ap.add_argument("--min-gap", type=float, default=30.0)
    ap.add_argument("--per-file", type=int, default=8)
    ap.add_argument("--dir360", default="360",
                    help="subdir of work_dir with the .insv recordings")
    ap.add_argument("--no-track", dest="track", action="store_false",
                    default=True,
                    help="disable object-lock tracking (fixed yaw per clip)")
    ap.add_argument("--jobs", type=int, help="recordings stitched at once")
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
    for key in ("jobs", "stitch_size", "clip_size"):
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

    # ── Pass 1: scan + select every pair (holds the CUDA model) ─────────────
    scorer = None
    plans: list[dict] = []
    for pi, pair in enumerate(pairs):
        stem = pair["stem"]
        log(f"[{pi + 1:2d}/{len(pairs)}] {stem}")
        if pair["lrv"] is None:
            log("  ! no LRV preview — skipped (scan needs the LRV)")
            continue
        forward, origin = ahead[pi]
        log(f"  ahead is at {forward:.0f}° of the camera ({origin})")
        yaws = [y for i in range(a.yaws) if not _is_forward(y := round(i * 360 / a.yaws), forward)]
        fps, dur, ct = probe_fps_dur_ct(ffprobe, pair["vid00"])
        if dur < a.clip_dur:
            log(f"  · too short or damaged ({dur:.1f}s) — skipped")
            continue

        # A: scan (lazy model load — cache hits need no GPU)
        cache = i360_dir / "raw" / f"{pair['lrv'].stem}.json"
        if scorer is None and not set(yaws) <= cached_views(cache, a.interval, phash).keys():
            log("  loading SigLIP2 …")
            scorer = make_scorer(pos, neg, neg_w)
        rows = scan_lrv(pair["lrv"], cache, a.interval, yaws, phash,
                        ffmpeg, scorer or (lambda items: []), dur)
        if not rows:
            continue

        # B: select
        wins = select_windows(rows, dur, a.clip_dur, a.min_gap, a.per_file,
                              forward)
        if not wins:
            log("  · no windows selected")
            continue
        log(f"  windows: {len(wins)}  "
            + " ".join(f"{w['ts']:.0f}s/y{w['yaw']}" for w in wins))
        plans.append({"pair": pair, "wins": wins, "fps": fps, "ct": ct, "forward": forward,
                      "made": {"windows": wins, "clip length": a.clip_dur, "clip size": a.clip_size,
                               "stitch size": a.stitch_size, "stitch type": a.stitch_type,
                               "tracking": a.track, "direction ahead": round(forward),
                               "view": VIEW}})

    # Free the SigLIP model BEFORE stitching — it would otherwise hold VRAM
    # while the SDK (Vulkan) and NVENC need the same GPU.
    if scorer is not None:
        scorer = None
        try:
            import gc
            import torch
            gc.collect()
            torch.cuda.empty_cache()
            log("Scan model released")
        except Exception:
            pass

    done_dir = i360_dir / "done"
    todo: dict[str, list[int]] = {}
    for p in plans:
        why = why_again(done_dir, autocut, p)
        if why:
            todo.setdefault(why, []).append(len(p["wins"]))
    for why, counts in todo.items():
        log(f"  {sum(counts)} clip(s) of {len(counts)} recording(s) to make: {why}")

    # ── Pass 2: stitch + assemble (optionally N pairs in parallel) ──────────
    # NVENC sessions are the scarce resource (consumer GPUs allow ~5):
    # bound them separately from SDK job count.
    enc_sem = threading.Semaphore(2)
    ctx = {"a": a, "ffmpeg": ffmpeg, "sdk": sdk, "auto_dir": auto_dir,
           "autocut": autocut, "i360_dir": i360_dir, "enc_sem": enc_sem,
           "out_w": out_w, "out_h": out_h}
    results, failed = [], []
    log(f"[ 0/{len(plans)}] recordings ready, {a.jobs} at once")
    with ThreadPoolExecutor(max_workers=a.jobs) as ex:
        running = {ex.submit(_process_pair, p, ctx): p for p in plans}
        for i, fut in enumerate(as_completed(running), 1):
            results.append(fut.result())
            if results[-1][3] is None:
                failed.append(running[fut]["pair"]["stem"])
            log(f"[{i:2d}/{len(plans)}] recordings ready"
                + (f", {len(failed)} failed" if failed else ""))
    if failed:
        log(f"! Not all clips made, the next scan will try again: {', '.join(sorted(failed))}")

    new_rows: list[dict] = []
    cam_sources: list[str] = []
    durations: dict = {}
    n_clips = 0
    for rows_r, stem_r, durs_r, n_r in sorted(results, key=lambda x: x[1] or ""):
        new_rows += rows_r
        durations.update(durs_r)
        n_clips += n_r or 0
        if stem_r:
            cam_sources.append(stem_r)

    if new_rows:
        merge_outputs(auto_dir, new_rows, cam_sources, durations, ffmpeg=ffmpeg)
        save_manifest(auto_dir, new_rows, cam_sources, durations)
        log(f"Done: {n_clips} new clip(s), {len(new_rows)} pool entries "
            f"({len(cam_sources)} source file(s), camera=360)")
    else:
        log("Done: nothing new")
    return 0


def _process_pair(plan: dict, ctx: dict):
    """Phases C+D for one pair (thread-safe: writes only its own stitch dir,
    marker and clip files; shared CSV/manifest merging stays in main).
    Returns (rows, source_stem_or_None, durations, n_new_clips; None = some failed).
    Never raises: one worker's crash must not abort the whole ex.map — the
    other workers' clips would then miss the manifest and later be deleted
    by pipeline cleanup (audit TS#1)."""
    _recording.stem = plan["pair"]["stem"]
    try:
        return _process_pair_inner(plan, ctx)
    except Exception as _e:
        log(f"! failed: {_e}")
        return [], None, {}, None
    finally:
        _recording.stem = ""


def marker_of(done_dir: Path, plan: dict) -> Path:
    sig = hashlib.sha256(json.dumps(plan["made"], sort_keys=True).encode()).hexdigest()[:16]
    return done_dir / f"{plan['pair']['stem']}.{sig}"


def why_again(done_dir: Path, autocut: Path, plan: dict) -> str:
    """Why the clips of a recording have to be made, '' when they are ready."""
    stem = plan["pair"]["stem"]
    if marker_of(done_dir, plan).exists():
        lost = [i for i in range(len(plan["wins"])) if not (autocut / f"{stem}-clip-{i + 1:03d}.mp4").exists()]
        return "some of the files are gone" if lost else ""
    for old in done_dir.glob(f"{stem}.*"):
        made = _read_json(old, None)
        if not made:                # the marker was an empty file then
            return "made before the view direction and proportions were corrected"
        return "changed: " + ", ".join(k for k in plan["made"] if made.get(k) != plan["made"][k])
    return "new"


def _drop_stale_markers(marker_dir: Path, stem: str, keep: Path) -> None:
    """Remove every done-marker for `stem` other than `keep`. Must run as
    soon as we're committed to overwriting this stem's clip files — not
    only after the new attempt fully succeeds — or a stale marker can go on
    validating files a failed newer attempt partially overwrote
    (2026-10-06 audit)."""
    marker_dir.mkdir(parents=True, exist_ok=True)
    for _old in marker_dir.glob(f"{stem}.*"):
        if _old != keep:
            _old.unlink(missing_ok=True)


def forget_clip(auto_dir: Path, scene: str) -> None:
    """Remove a clip this scan made, with the pictures and cuts made of it."""
    for old in (auto_dir / "autocut" / f"{scene}.mp4", auto_dir / "frames" / f"{scene}.jpg",
                auto_dir / "frames_cc" / f"{scene}.jpg", *(auto_dir / "trimmed").glob(f"{scene}_*")):
        old.unlink(missing_ok=True)


def _process_pair_inner(plan: dict, ctx: dict):
    a, ffmpeg, sdk = ctx["a"], ctx["ffmpeg"], ctx["sdk"]
    auto_dir, autocut, i360_dir = ctx["auto_dir"], ctx["autocut"], ctx["i360_dir"]
    enc_sem, out_w, out_h = ctx["enc_sem"], ctx["out_w"], ctx["out_h"]
    pair, wins, fps, ct = plan["pair"], plan["wins"], plan["fps"], plan["ct"]
    stem = pair["stem"]
    marker = marker_of(i360_dir / "done", plan)

    rows: list[dict] = []
    durs: dict = {}
    # Marker hit counts only when EVERY clip of the set exists — a partial
    # set (corrupt-clip pruning, manual deletion) must regenerate, not be
    # silently accepted with holes (audit #4).
    if marker.exists():
        if all((autocut / f"{stem}-clip-{wi + 1:03d}.mp4").exists()
               for wi in range(len(wins))):
            log("cached (clips already assembled)")
            _repaired = 0
            for wi, w in enumerate(wins):
                scene = f"{stem}-clip-{wi + 1:03d}"
                # Re-audit #2: a thumbnail-extraction failure was discarded
                # on the FRESH-stitch path too, but there it could at least
                # self-heal on the next analyze — the cached-hit path only
                # ever checked clip existence, so a missing preview (seen
                # in production: 32/120) stayed a permanent grey square
                # until someone noticed and repaired it by hand. Repair here.
                if not (auto_dir / "frames" / f"{scene}.jpg").exists():
                    if extract_pool_frame(ffmpeg, autocut / f"{scene}.mp4",
                                          auto_dir / "frames", scene):
                        _repaired += 1
                rows.append(_row(scene, w))
                durs[scene] = a.clip_dur
            if _repaired:
                log(f"repaired {_repaired} missing thumbnail(s)")
            return rows, stem, durs, 0
        marker.unlink(missing_ok=True)

    # Unique per invocation: overlapping scans of one project must not
    # delete each other's frames or interleave SDK logs (audit TS#2).
    stitch_dir = i360_dir / "tmp" / f"{stem}.{os.getpid()}"
    if stitch_dir.exists():
        shutil.rmtree(stitch_dir)
    log(f"stitching {len(wins)} window(s) via MediaSDK …")
    idx_map = stitch_windows(sdk, pair, wins, fps, a.clip_dur, stitch_dir,
                             a.stitch_size, a.stitch_type)
    if idx_map is None:
        # Nothing on disk was touched — an old marker, if any, is still
        # accurate. Invalidating it here (rather than only below) would
        # punish a transient stitch failure for no reason.
        shutil.rmtree(stitch_dir, ignore_errors=True)
        return [], None, {}, None

    # From here on we're about to overwrite autocut/{stem}-clip-NNN.mp4.
    _drop_stale_markers(marker.parent, stem, marker)

    ok = 0
    for wi, w in enumerate(wins):
        scene = f"{stem}-clip-{wi + 1:03d}"
        clip = autocut / f"{scene}.mp4"
        idxs = idx_map[wi]
        shift = heading_shift(ffmpeg, pair["lrv"], stitch_dir, idxs, fps)
        if shift is None:
            log(f"! clip {wi + 1}: its direction could not be checked against the preview")
            shift = [0.0] * len(idxs)
        yaw0 = w["yaw"] + shift[len(idxs) // 2]
        behind = behind_bike(yaw0, plan["forward"], shift)
        path = track_window(stitch_dir, idxs, fps, yaw0, behind) if a.track else None
        how = "tracked" if path else "fixed view"
        path = path or [(off_the_front(yaw0, b), 0.0) for b in behind]
        fresh = stitch_dir / clip.name
        with enc_sem:
            made = assemble_clip(ffmpeg, stitch_dir, idxs, fps, path, fresh,
                                 pair["vid00"], w["ts"], a.clip_dur, ct, out_w, out_h)
        if made:
            forget_clip(auto_dir, scene)
            fresh.replace(clip)
            first, last = ((path[k][0] - shift[k]) % 360 for k in (0, -1))
            log(f"clip {wi + 1}: {how} (yaw {first:.0f}→{last:.0f}°, "
                f"pitch {path[0][1]:+.0f}→{path[-1][1]:+.0f}°)")
            extract_pool_frame(ffmpeg, clip, auto_dir / "frames", scene)
            rows.append(_row(scene, w))
            durs[scene] = a.clip_dur
            ok += 1
    shutil.rmtree(stitch_dir, ignore_errors=True)
    # What is left of an earlier, longer set
    for old in autocut.glob(f"{stem}-clip-*.mp4"):
        if old.stem not in durs:
            forget_clip(auto_dir, old.stem)
    # All-or-nothing: a partial window set must NOT be marked done, or the
    # cache would forever hide the failed clips. Older markers for this stem
    # were already dropped upfront, before any clip file was touched (see
    # above) — nothing more to clean up here, just record this attempt.
    if ok == len(wins):
        _rewrite(marker, json.dumps(plan["made"]))
    log(f"clips: {ok}/{len(wins)}")
    return rows, (stem if ok else None), durs, ok if ok == len(wins) else None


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
            "avg_brightness": ""}


if __name__ == "__main__":
    sys.exit(main())
