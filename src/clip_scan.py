#!/usr/bin/env python3
"""
clip_scan.py — CLIP-first scene extraction (Option B)

Instead of scenedetect → split → CLIP, this script:
  1. Extracts frames every SAMPLE_INTERVAL seconds from each source file
     (uses 480p proxy if available for fast decode)
  2. Scores all frames with CLIP (batched, GPU)
  3. Smooths the score timeline and finds local maxima (peaks)
  4. Extracts clips ± CLIP_DUR/2 around each peak from the SOURCE file
  5. Writes one representative frame per clip to frames/ (for gallery)
  6. Writes scene_scores_allcam.csv (same format as clip_score.py)

Output naming: {source_stem}-clip-{N:03d}.mp4 in autocut/
               {source_stem}-clip-{N:03d}_f0.jpg in frames/

Environment variables:
  WORK_DIR                 source files root
  AUTO_DIR                 _autoframe directory
  CAMERAS                  comma-separated camera subfolders (empty = flat layout)
  FFMPEG                   path to ffmpeg
  FFPROBE                  path to ffprobe
  OUTPUT_CSV               main-cam scores CSV path
  OUTPUT_CSV_ALLCAM        all-cam scores CSV path
  CAM_SOURCES              camera_sources.csv path
  AUDIO_CAM                main/audio camera subfolder name
  CLIP_BATCH_SIZE          (default 64)
  CLIP_NUM_WORKERS         (default 4)
  CLIP_SCAN_INTERVAL_SEC   seconds between sampled frames (default 3)
  CLIP_SCAN_CLIP_DUR_SEC   extracted clip duration in seconds (default 8)
  CLIP_SCAN_MIN_GAP_SEC    minimum seconds between clips (default 30)
  CLIP_SCAN_SMOOTH         rolling-average window in frames (default 3)
  CLIP_SCAN_THRESHOLD      minimum score of a peak (default: none, a moment only has to
                           be better than those around it)
  CLIP_SCAN_PHASE          all | reselect | reextract | gravel | events | frames | taste (default: all)
                           frames: only score several frames of every clip in
                           autocut/ → frame_scores.json (cached per clip)
                           gravel: look for the gravel road up to a summit and cut
                           the clips the film needs of it, see gravel.py
"""
import configparser
import csv
import json as _json
import logging
import os
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
os.environ.setdefault("HUGGINGFACE_HUB_VERBOSITY", "error")
# Hub policy: one online check every few days, offline in between
# (src/hf_policy.py; HF_ONLINE=1 forces online, HF_CHECK_DAYS tunes it).
import hf_policy
hf_policy.apply()
logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
logging.getLogger("huggingface_hub.utils._http").setLevel(logging.ERROR)
warnings.filterwarnings("ignore", message="QuickGELU mismatch")

import numpy as np
import torch
import open_clip
from PIL import Image
from torch.utils.data import Dataset, DataLoader
from media_probe import (expr_sum, keyframe_times, nearest_keyframes, picture_and_sound, preview_of,
                         sampled_frame_ts)
from picture import sdr_vf
import frame_store
import day_events
import gravel

# ── Config ────────────────────────────────────────────────────────────────────
_script_dir = Path(__file__).resolve().parent
_cfg = configparser.ConfigParser()
_cfg.read([_script_dir.parent / "config.ini", Path(os.environ.get("WORK_DIR", ".")) / "config.ini"])

def _e(key, default=""): return os.environ.get(key, default)

WORK_DIR     = Path(_e("WORK_DIR", "."))
AUTO_DIR     = Path(_e("AUTO_DIR", str(WORK_DIR / "_autoframe")))
CAMERAS      = [c.strip() for c in _e("CAMERAS").split(",") if c.strip()]
FFMPEG       = _e("FFMPEG", "ffmpeg")
FFPROBE      = _e("FFPROBE", "ffprobe")
OUTPUT_CSV          = _e("OUTPUT_CSV",       str(AUTO_DIR / "scene_scores.csv"))
OUTPUT_CSV_ALLCAM   = _e("OUTPUT_CSV_ALLCAM", str(AUTO_DIR / "scene_scores_allcam.csv"))
CAM_SOURCES  = _e("CAM_SOURCES", str(AUTO_DIR / "camera_sources.csv"))
AUDIO_CAM    = _e("AUDIO_CAM", CAMERAS[0] if CAMERAS else "")

BATCH_SIZE    = int(_e("CLIP_BATCH_SIZE",  _cfg.get("clip_scoring", "batch_size",  fallback="64")))
_default_workers = "0" if __import__("platform").system() == "Darwin" else str(min(4, os.cpu_count() or 1))
NUM_WORKERS   = int(_e("CLIP_NUM_WORKERS", _cfg.get("clip_scoring", "num_workers", fallback=_default_workers)))
INTERVAL_SEC  = float(_e("CLIP_SCAN_INTERVAL_SEC", "3"))
CLIP_DUR_SEC  = float(_e("CLIP_SCAN_CLIP_DUR_SEC",  "8"))
MIN_GAP_SEC   = float(_e("CLIP_SCAN_MIN_GAP_SEC",  "30"))
SMOOTH_WIN    = int(_e("CLIP_SCAN_SMOOTH", "3"))
SCORE_FLOOR   = float(_e("CLIP_SCAN_THRESHOLD") or "-inf")
_OLD_FLOOR    = 0.0      # until 2026-12-30, for peaks saved without "floor"
NEG_WEIGHT    = _cfg.getfloat("clip_scoring", "neg_weight", fallback=0.5)
CLIP_SCAN_PHASE  = _e("CLIP_SCAN_PHASE", "all")   # all | reselect | reextract | gravel | events | frames | taste
GPS_PEAK_WEIGHT  = float(_cfg.get("scene_selection", "gps_weight",               fallback="0.0") or "0.0")
GPS_ALT_THRESH_M = float(_cfg.get("scene_selection", "gps_altitude_threshold_m", fallback="400.0") or "400.0")

# Model: configurable via [clip_scan] model/pretrained in config.ini
# Use hf-hub: prefix in pretrained for models not in open_clip registry
_SCAN_MODEL      = _cfg.get("clip_scan", "model",      fallback="ViT-SO400M-16-SigLIP2-384")
_SCAN_PRETRAINED = _cfg.get("clip_scan", "pretrained", fallback="webli")

# Intermediate cache dirs
_raw_scores_dir = AUTO_DIR / "frame_raw_scores"   # per-source raw CLIP scores
_peaks_dir      = AUTO_DIR / "selected_peaks"     # per-source peak timestamps

def _parse_prompts(raw):
    return [l.strip() for l in raw.strip().splitlines() if l.strip()]

POSITIVE_PROMPTS = _parse_prompts(_cfg.get("clip_prompts", "positive", fallback=""))
NEGATIVE_PROMPTS = _parse_prompts(_cfg.get("clip_prompts", "negative", fallback=""))
import hashlib as _hashlib
# Raw frame scores depend on the prompt text — key the per-file cache on it.
PROMPTS_HASH = _hashlib.sha256(
    ("\n".join(POSITIVE_PROMPTS) + "\n---\n" + "\n".join(NEGATIVE_PROMPTS)).encode()
).hexdigest()

if not POSITIVE_PROMPTS or not NEGATIVE_PROMPTS:
    print("ERROR: CLIP prompts not configured. Run Settings → Describe this ride.", file=sys.stderr)
    sys.exit(1)

VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".mts", ".m2ts", ".ts"}


# ── CLIP model (lazy — skipped for reextract) ─────────────────────────────────
from device_policy import select_torch_device
DEVICE = select_torch_device("clip_scan", allow_mps=True)

print(f"Device: {DEVICE}")
if DEVICE == "cuda":
    print(f"GPU: {torch.cuda.get_device_name(0)}")
print(f"Phase: {CLIP_SCAN_PHASE}  Interval: {INTERVAL_SEC}s  Clip dur: {CLIP_DUR_SEC}s  Min gap: {MIN_GAP_SEC}s")

_model = _preprocess = _tokenizer = _pos_feat = _neg_feat = None
_active_scan_model = _SCAN_MODEL
_active_scan_pretrained = _SCAN_PRETRAINED

def _ensure_model():
    global _model, _preprocess, _tokenizer, _pos_feat, _neg_feat
    global _active_scan_model, _active_scan_pretrained
    if _model is not None:
        return
    _model_name = _SCAN_MODEL
    _model_pt   = _SCAN_PRETRAINED
    print(f"Loading CLIP model ({_model_name} / {_model_pt})...")
    try:
        if _model_pt.startswith("hf-hub:"):
            _model, _preprocess = open_clip.create_model_from_pretrained(_model_pt)
            _tokenizer = hf_policy.get_tokenizer(_model_pt)
        else:
            _model, _, _preprocess = open_clip.create_model_and_transforms(_model_name, pretrained=_model_pt)
            _tokenizer = hf_policy.get_tokenizer(_model_name)
    except Exception as _e:
        # Offline cache miss must NOT silently switch backbones — retry the
        # SAME model online via re-exec (hf_policy). Only a genuine online
        # failure falls through to the ViT-H fallback below.
        hf_policy.retry_online_or_return(f"{_model_name}/{_model_pt}: {_e}")
        _fallback_name, _fallback_pt = "ViT-H-14", "dfn5b"
        print(f"  WARNING: failed to load {_model_name}/{_model_pt} ({_e})")
        print(f"  Falling back to {_fallback_name}/{_fallback_pt}")
        _model, _, _preprocess = open_clip.create_model_and_transforms(_fallback_name, pretrained=_fallback_pt)
        _tokenizer = hf_policy.get_tokenizer(_fallback_name)
        _active_scan_model, _active_scan_pretrained = _fallback_name, _fallback_pt
    # Record the ACTUALLY loaded backbone — pipeline keys its cache hash on
    # it, so a temporary fallback cannot masquerade as the requested model.
    try:
        (AUTO_DIR / "clip_scan_model.actual").write_text(
            f"{_active_scan_model}|{_active_scan_pretrained}")
    except Exception:
        pass
    _model = _model.to(DEVICE).eval()
    with torch.no_grad():
        pos_tok = _tokenizer(POSITIVE_PROMPTS).to(DEVICE)
        neg_tok = _tokenizer(NEGATIVE_PROMPTS).to(DEVICE)
        _pos_feat = _model.encode_text(pos_tok); _pos_feat /= _pos_feat.norm(dim=-1, keepdim=True)
        _neg_feat = _model.encode_text(neg_tok); _neg_feat /= _neg_feat.norm(dim=-1, keepdim=True)


# ── Helpers ───────────────────────────────────────────────────────────────────
class _FrameDS(Dataset):
    def __init__(self, paths, transform):
        self.paths = paths; self.transform = transform
    def __len__(self): return len(self.paths)
    def __getitem__(self, idx):
        p = self.paths[idx]
        try:   img = self.transform(Image.open(p).convert('RGB')); ok = True
        except Exception:
            # Placeholder must match the ACTIVE preprocess size — a fixed
            # 224 tensor cannot be stacked with SigLIP2's 384 batch and one
            # missing file crashed the whole batch (audit #20).
            try:
                _sz = self.transform(Image.new('RGB', (64, 64))).shape
            except Exception:
                _sz = (3, 224, 224)
            img = torch.zeros(*_sz); ok = False
        return img, str(p), ok


def _release_gpu_cache() -> None:
    """Hand PyTorch's cached memory back before NVENC needs it: on an 8 GB card
    the cache of a default-size batch leaves the encoder without memory."""
    if DEVICE != "cuda":
        return
    before = torch.cuda.memory_reserved()
    torch.cuda.empty_cache()
    print(f"    GPU memory held by PyTorch: {before >> 20} → "
          f"{torch.cuda.memory_reserved() >> 20} MiB")


def _score_frames(frame_paths: list[Path], keep: dict[str, np.ndarray] | None = None) -> list[float]:
    """Score a list of frame paths. Returns float list same length.
    keep: receives the normalised embedding of every readable frame."""
    _ensure_model()
    import platform as _plat
    _nw = 0 if _plat.system() == "Darwin" else NUM_WORKERS
    ds = _FrameDS(frame_paths, _preprocess)
    loader = DataLoader(ds, batch_size=BATCH_SIZE, num_workers=_nw,
                        pin_memory=(DEVICE == "cuda"),
                        prefetch_factor=2 if _nw > 0 else None)
    scores_map: dict[str, float] = {}
    for imgs, paths, oks in loader:
        mask = oks.bool()
        if not mask.any(): continue
        t = imgs[mask].to(DEVICE, non_blocking=True)
        vp = [p for p, ok in zip(paths, oks.tolist()) if ok]
        with torch.no_grad(), torch.amp.autocast(
            device_type=DEVICE if DEVICE != "mps" else "cpu",
            enabled=(DEVICE == "cuda"),
        ):
            f = _model.encode_image(t); f /= f.norm(dim=-1, keepdim=True)
            pf = _pos_feat.to(f.dtype); nf = _neg_feat.to(f.dtype)
            s = (f @ pf.T).mean(1) - (f @ nf.T).mean(1) * NEG_WEIGHT
        for path, sc in zip(vp, s.float().cpu().tolist()):
            scores_map[path] = sc
        if keep is not None:
            keep.update(zip(vp, f.float().cpu().numpy().astype(np.float16)))
    return [scores_map.get(str(p), 0.0) for p in frame_paths]


def _release_model() -> None:
    global _model, _preprocess, _tokenizer, _pos_feat, _neg_feat
    if DEVICE != "cuda":
        return
    _model = _preprocess = _tokenizer = _pos_feat = _neg_feat = None
    import gc
    gc.collect()
    torch.cuda.empty_cache()
    print("  Scan model released before aesthetic pass")


def _batches(paths: list[Path], prepare):
    """Prepared images in batches; an unreadable one becomes a blank image."""
    from concurrent.futures import ThreadPoolExecutor
    def load(p):
        try:
            return prepare(Image.open(p).convert("RGB"))
        except Exception:
            return prepare(Image.new("RGB", (224, 224)))
    with ThreadPoolExecutor(max(1, NUM_WORKERS * 2)) as pool:
        for i in range(0, len(paths), BATCH_SIZE):
            yield torch.stack(list(pool.map(load, paths[i:i + BATCH_SIZE]))).to(DEVICE)


def _aesthetic_scores(paths: list[Path], embeddings: dict[str, np.ndarray] | None = None) -> list[float]:
    """Aesthetic score of every image. Predictor V2.5 (SigLIP) when installed,
    else the LAION MLP, which only understands ViT-L-14/openai embeddings: those
    of the scan when it used that model, otherwise from a ViT-L pass of its own."""
    native = (_active_scan_model == "ViT-L-14" and _active_scan_pretrained == "openai"
              and embeddings is not None)
    if not native:
        try:
            from aesthetic_predictor_v2_5 import convert_v2_5_from_siglip
            print(f"  Aesthetic: predictor V2.5 (SigLIP) on {len(paths)} frames")
            model, prep = convert_v2_5_from_siglip(low_cpu_mem_usage=True, trust_remote_code=True)
            model = model.to(DEVICE).eval()
            vals: list[float] = []
            for px in _batches(paths, lambda im: prep(images=im, return_tensors="pt").pixel_values[0]):
                with torch.no_grad(), torch.amp.autocast("cuda", enabled=(DEVICE == "cuda")):
                    vals += model(px).logits.float().reshape(-1).cpu().tolist()
            del model
            if DEVICE == "cuda":
                torch.cuda.empty_cache()
            return vals
        except ImportError:
            pass
        except Exception as e:
            print(f"  Aesthetic V2.5 failed ({e}) — ViT-L fallback")

    import torch.nn as nn
    import urllib.request
    cache = Path.home() / ".cache/aesthetic_predictor/sac+logos+ava1-l14-linearMSE.pth"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(
            "https://github.com/christophschuhmann/improved-aesthetic-predictor"
            "/raw/main/sac%2Blogos%2Bava1-l14-linearMSE.pth", str(cache))
    aes = nn.Sequential(
        nn.Linear(768, 1024), nn.Dropout(0.2), nn.Linear(1024, 128), nn.Dropout(0.2),
        nn.Linear(128, 64), nn.Dropout(0.1), nn.Linear(64, 16), nn.Linear(16, 1))
    state = torch.load(str(cache), map_location="cpu", weights_only=True)
    aes.load_state_dict({k.removeprefix("model.").removeprefix("layers."): v
                         for k, v in state.items()})
    aes = aes.eval().to(DEVICE)
    if native:
        emb = torch.tensor(np.array([embeddings.get(str(p), np.zeros(768, dtype=np.float32))
                                     for p in paths]), dtype=torch.float32)
    else:
        print(f"  Aesthetic: loading ViT-L-14 for {len(paths)} frames")
        clip, _, prep = open_clip.create_model_and_transforms("ViT-L-14", pretrained="openai")
        clip = clip.to(DEVICE).eval()
        with torch.no_grad():
            emb = torch.cat([clip.encode_image(b).float().cpu() for b in _batches(paths, prep)])
        del clip
        if DEVICE == "cuda":
            torch.cuda.empty_cache()
    emb = emb.to(DEVICE)
    with torch.no_grad():
        return aes(emb / emb.norm(dim=-1, keepdim=True)).squeeze(-1).cpu().tolist()


def _smooth(arr: list[float], window: int) -> list[float]:
    if window <= 1: return arr
    out = []
    h = window // 2
    for i in range(len(arr)):
        sl = arr[max(0, i-h): i+h+1]
        out.append(sum(sl) / len(sl))
    return out


def _find_peaks(scores: list[float], min_gap_frames: int, threshold: float,
                floor_scores: list[float] | None = None) -> list[int]:
    """Return indices of local maxima with min-gap enforcement. The threshold
    applies to floor_scores (default: scores)."""
    floor_scores = scores if floor_scores is None else floor_scores
    n = len(scores)
    peaks: list[int] = []
    for i in range(1, n - 1):
        if floor_scores[i] < threshold: continue
        if scores[i] < scores[i-1] or scores[i] < scores[i+1]: continue
        if peaks and (i - peaks[-1]) < min_gap_frames:
            if scores[i] > scores[peaks[-1]]: peaks[-1] = i
        else:
            peaks.append(i)
    return peaks


_gps_idx: dict | None = None

def _gps_excitement(stem: str, timestamps: list[float]) -> list[float] | None:
    """GPS excitement (0-1) per frame, or None when GPS is off or the file has
    no track."""
    global _gps_idx
    if GPS_PEAK_WEIGHT <= 0:
        return None
    try:
        from gps_index import build_gps_index, gps_excitement_series
        if _gps_idx is None:
            _gps_idx = build_gps_index(WORK_DIR, ffprobe=FFPROBE)
        gps = _gps_idx.get(stem)
        if not gps:
            return None
        exc = gps_excitement_series(gps["track"], timestamps, GPS_ALT_THRESH_M,
                                    start=gps["start"])
    except Exception as e:
        print(f"    GPS boost skipped: {e}")
        return None
    print(f"    GPS boost: {sum(1 for g in exc if g > 0.1)}/{len(exc)} frames above 0.1")
    return exc


def _pick_peaks(stem: str, raw_scores: list[float], timestamps: list[float],
                min_gap_frames: int) -> tuple[list[float], list[float], list[int]]:
    """Return (smoothed CLIP, ranking series, peak indices).

    With GPS the ranking series is per-file 0-1 CLIP + weighted excitement; it
    only decides WHERE the peaks are. SCORE_FLOOR and every stored score stay
    on the raw CLIP scale. Without GPS both series are the same.
    A file with at least one scored frame always gets a peak."""
    smoothed = _smooth(raw_scores, SMOOTH_WIN)
    ranking = smoothed
    exc = _gps_excitement(stem, timestamps)
    if exc is not None:
        lo = min(raw_scores)
        span = max(raw_scores) - lo
        norm = [(s - lo) / span if span >= 1e-4 else 0.5 for s in raw_scores]
        ranking = _smooth([c + GPS_PEAK_WEIGHT * g for c, g in zip(norm, exc)], SMOOTH_WIN)
    peaks = _find_peaks(ranking, min_gap_frames, SCORE_FLOOR, smoothed)
    if not peaks and ranking:
        # Low scores only, or a very short file.
        peaks = [max(range(len(ranking)), key=ranking.__getitem__)]
        print(f"    No peaks above floor — fallback to best frame (score={smoothed[peaks[0]]:.3f})")
    return smoothed, ranking, peaks


def _save_peaks(stem: str, peaks: list[dict]) -> None:
    _peaks_dir.mkdir(parents=True, exist_ok=True)
    (_peaks_dir / f"{stem}.json").write_text(_json.dumps({
        "min_gap": MIN_GAP_SEC, "clip_dur": CLIP_DUR_SEC, "interval": INTERVAL_SEC,
        "floor": SCORE_FLOOR, "peaks": peaks}))


def _add_left_out(stem: str, saved: dict, raw: dict, file_dur: float) -> int:
    """Add the peaks that a higher floor once kept out of a saved choice, under new
    numbers: the clips chosen then stay as they are. Returns how many."""
    floor, saved["floor"] = saved.get("floor", _OLD_FLOOR), SCORE_FLOOR
    if floor <= SCORE_FLOOR or not raw.get("scores") or min(raw["scores"]) >= floor:
        return 0
    smoothed, _, found = _pick_peaks(stem, raw["scores"], raw["timestamps"],
                                     max(1, int(MIN_GAP_SEC / INTERVAL_SEC)))
    old = [p["ts"] for p in saved["peaks"]]
    new = [i for i in found if smoothed[i] < floor
           and all(abs(raw["timestamps"][i] - ts) >= MIN_GAP_SEC for ts in old)]
    last = max((int(p["clip_name"].rsplit("-", 1)[1]) for p in saved["peaks"]), default=0)
    saved["peaks"] += [{"ts": raw["timestamps"][i], "score": smoothed[i], "clip_name": f"{stem}-clip-{n:03d}",
                        "clip_start": _clip_window_start(raw["timestamps"][i], file_dur)}
                       for n, i in enumerate(new, last + 1)]
    return len(new)


def _clip_window_start(ts: float, file_dur: float) -> float:
    """Start of a CLIP_DUR_SEC window centred on ts and kept inside the file.
    file_dur <= 0 means the probe failed: only the lower bound applies."""
    start = max(0.0, ts - CLIP_DUR_SEC / 2)
    if file_dur > 0:
        start = min(start, max(0.0, file_dur - CLIP_DUR_SEC))
    return round(start, 3)


def _peak_clip_start(peak: dict) -> float:
    """Start of an already extracted clip. Peaks saved before clip_start
    existed were cut with the unclamped formula."""
    if peak.get("clip_start") is not None:
        return float(peak["clip_start"])
    return max(0.0, peak["ts"] - CLIP_DUR_SEC / 2)


def _probe_duration(path: Path) -> float:
    r = subprocess.run(
        [FFPROBE, "-v", "quiet", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try: return float(r.stdout.strip())
    except: return 0.0


_codec_cache: dict[Path, str] = {}

def _video_codec(src: Path) -> str:
    """Return video codec name ('hevc', 'h264', …), cached per path."""
    if src not in _codec_cache:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(src)],
            capture_output=True, text=True,
        )
        _codec_cache[src] = r.stdout.strip().lower()
    return _codec_cache[src]


def _hw(src: Path) -> list[str]:
    """Return -hwaccel cuda args only when NVDEC actually helps (HEVC sources)."""
    return ["-hwaccel", "cuda"] if _video_codec(src) == "hevc" else []


def _frame_vf(src: Path, vf: str) -> str:
    """Filters of a frame to score: in the colours the film shows."""
    return ",".join(p for p in (vf, sdr_vf(str(src), FFPROBE)) if p)


def _extract_keyframes_to_dir(src: Path, out_dir: Path, interval: float,
                              dur: float) -> tuple[list[Path], list[float]] | None:
    """One keyframe per interval, decoding nothing else. None when keyframes are
    too sparse or the decoder did not return every one of them."""
    times = nearest_keyframes(keyframe_times(src, FFMPEG), interval, dur)
    if not times:
        return None
    wanted = expr_sum([f"between(t,{t - 0.002:.4f},{t + 0.002:.4f})" for t in times])
    out_dir.mkdir(parents=True, exist_ok=True)
    script = out_dir / "select.txt"
    script.write_text(_frame_vf(src, f"select='{wanted}',scale=trunc(iw/4)*2:trunc(ih/4)*2"))
    r = subprocess.run([
        FFMPEG, "-y", "-discard", "nokey", "-skip_frame", "nokey", *_hw(src), "-i", str(src),
        "-filter_script:v", str(script), "-fps_mode", "passthrough",
        "-q:v", "5", str(out_dir / "%06d.jpg"),
    ], capture_output=True)
    frames = sorted(out_dir.glob("*.jpg"))
    if r.returncode == 0 and len(frames) == len(times):
        return frames, times
    for f in frames:
        f.unlink()
    return None


def _extract_frames_to_dir(src: Path, out_dir: Path, interval: float,
                           dur: float) -> tuple[list[Path], list[float]]:
    """Extract 1 frame per interval sec → out_dir/000001.jpg, 000002.jpg, …
    and their times in the file. Uses keyframes only when they are dense enough.
    Returns whatever frames actually landed — a nonzero ffmpeg exit still
    returns the (possibly partial) list rather than raising, so callers must
    decide for themselves whether a short list means "short video" or
    "extraction failed partway"; this logs which it was."""
    quick = _extract_keyframes_to_dir(src, out_dir, interval, dur)
    if quick:
        return quick
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-y", *_hw(src), "-i", str(src),
        "-vf", _frame_vf(src, f"fps=1/{interval},scale=trunc(iw/4)*2:trunc(ih/4)*2"),
        "-q:v", "5", str(out_dir / "%06d.jpg"),
    ]
    r = subprocess.run(cmd, capture_output=True)
    frames = sorted(out_dir.glob("*.jpg"))
    if r.returncode != 0:
        print(f"  ! frame extraction failed for {src.name} (rc={r.returncode}, "
              f"{len(frames)} frame(s) landed before failure): "
              f"{r.stderr.decode(errors='replace').strip()[-300:]}", flush=True)
    return frames, [sampled_frame_ts(i, interval, dur) for i in range(len(frames))]


def _extract_single_frame(src: Path, ts: float, out: Path, file_dur: float) -> bool:
    """Extract one frame at timestamp ts from src. Returns True only if
    ffmpeg exited 0 AND the output file actually exists with content —
    callers must check this before treating `out` as valid."""
    if file_dur > 0:
        ts = max(0.0, min(ts, file_dur - 0.1))   # seeking to EOF yields no frame
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-y", *_hw(src),
        "-ss", f"{ts:.3f}", "-i", str(src),
        "-vframes", "1", "-vf", _frame_vf(src, "null"), "-q:v", "5", str(out), "-loglevel", "error",
    ]
    r = subprocess.run(cmd, capture_output=True)
    ok = r.returncode == 0 and out.exists() and out.stat().st_size > 0
    if not ok:
        out.unlink(missing_ok=True)
        print(f"  ! frame extraction failed for {out.name} (rc={r.returncode}): "
              f"{r.stderr.decode(errors='replace').strip()[-300:]}", flush=True)
    return ok


_NVENC_CQ     = str(_cfg.getint("video", "x264_crf", fallback=15))
_NVENC_PRESET = "p4"


_failed_clips = 0


def _report_failed_clips() -> None:
    if _failed_clips:
        print(f"! {_failed_clips} clip(s) failed to extract in this scan", flush=True)


def _extract_clip(src: Path, start: float, duration: float, out: Path) -> bool:
    """Extract clip from source, re-encode to H264 (NVENC) for uniform codec
    in concat. Returns True only if ffmpeg exited 0 AND the output file
    actually exists with content — callers must check this before recording
    `out` as a usable scene (2026-10-06 audit: callers previously recorded
    every attempted clip regardless of outcome, including failed NVENC
    encodes that left a missing or truncated file on disk)."""
    start = max(0.0, start)
    cmd = [
        FFMPEG, "-y",
        "-hwaccel", "cuda",
        "-ss", f"{start:.3f}", "-i", str(src),
        *picture_and_sound(src, FFPROBE),
        "-t", f"{duration:.3f}",
        "-c:v", "h264_nvenc", "-cq:v", _NVENC_CQ, "-preset", _NVENC_PRESET,
        "-bf", "0", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
        "-avoid_negative_ts", "make_zero",
        str(out), "-loglevel", "error",
    ]
    r = subprocess.run(cmd, capture_output=True)
    ok = r.returncode == 0 and out.exists() and out.stat().st_size > 0
    if not ok:
        global _failed_clips
        _failed_clips += 1
        out.unlink(missing_ok=True)
        print(f"  ! clip extraction failed for {out.name} (rc={r.returncode}): "
              f"{r.stderr.decode(errors='replace').strip()[-300:]}", flush=True)
    return ok


def _write_motion_cache(auto_dir: Path, autocut_dir: Path, clips: list[dict],
                        ffmpeg_bin: str, workers: int = 4) -> None:
    """Pre-populate motion_cache.json at extraction time (2026-10-07) so
    Build Timeline (music_driven.py --dry-run) can read real per-clip motion
    instead of fabricating zero — see CLAUDE.md "Wada music-driven". Cheap:
    same ffmpeg frame-diff analyse_clips() already runs for a real render,
    just moved earlier so it's warmed before the 180s dry-run timeout."""
    from media_probe import (motion_profile, motion_cache_fingerprint,
                             load_motion_cache, motion_cache_lookup, save_motion_cache)
    from concurrent.futures import ThreadPoolExecutor, as_completed
    _mc_path = auto_dir / "motion_cache.json"
    _mcache = load_motion_cache(_mc_path)

    def _measure(c):
        scene = c["scene"]
        clip_path = autocut_dir / f"{scene}.mp4"
        if motion_cache_lookup(_mcache, scene, clip_path):
            return None  # already cached and fresh
        fp = motion_cache_fingerprint(clip_path)
        if fp is None:
            return None
        dur = c.get("dur") or CLIP_DUR_SEC
        peak_t, lvl = motion_profile(clip_path, duration=dur, ffmpeg_bin=ffmpeg_bin)
        return scene, {"mtime": fp[0], "size": fp[1], "dur": dur, "peak": peak_t, "lvl": lvl}

    _new = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in as_completed([pool.submit(_measure, c) for c in clips]):
            res = fut.result()
            if res:
                _mcache[res[0]] = res[1]
                _new += 1
    _valid = {n for n in _mcache if (autocut_dir / f"{n}.mp4").exists()}
    save_motion_cache(_mc_path, _mcache, _valid)
    print(f"  Motion cache: {_new} new, {len(clips) - _new} reused ({len(clips)} clips)")


# ── Phase: frames — quality along every clip ─────────────────────────────────
FRAME_STEP_SEC = 1.5


def _sharpness(path: Path) -> float:
    """Variance of the Laplacian over the upper part, where the view is."""
    import cv2
    img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return 0.0
    img = cv2.resize(img[:int(img.shape[0] * 0.65)], (640, 234), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(img, cv2.CV_64F).var())


def _event_texts() -> None:
    """event_texts.npz: day_events.HINTS as embeddings, for events_scan.py."""
    import torch
    out, texts = AUTO_DIR / day_events.HINT_TEXTS, {**day_events.HINTS, "": day_events.PLAIN}
    key = _json.dumps([_SCAN_MODEL, _SCAN_PRETRAINED, texts])
    try:
        with np.load(out) as z:
            if str(z["key"]) == key:
                return
    except (OSError, ValueError, KeyError):
        pass
    if not _cfg.getboolean("events", "enabled", fallback=True):
        return
    _ensure_model()
    with torch.no_grad():
        rows = {k: _model.encode_text(_tokenizer(list(v)).to(DEVICE)) for k, v in texts.items()}
        rows = {f"text {k}": (x / x.norm(dim=-1, keepdim=True)).float().cpu().numpy() for k, x in rows.items()}
    np.savez(out, key=key, model=f"{_active_scan_model}|{_active_scan_pretrained}", **rows)


def _score_clip_frames() -> None:
    """frame_scores.json: CLIP, aesthetics and sharpness every FRAME_STEP_SEC of
    each clip in autocut/, and of every photo; frame_embeddings.npz: the embeddings
    of the same frames. Only new and changed clips are scored."""
    from concurrent.futures import ThreadPoolExecutor
    from media_probe import motion_cache_fingerprint
    from scene_id import is_photo
    out = AUTO_DIR / "frame_scores.json"
    key = f"{_SCAN_MODEL}|{_SCAN_PRETRAINED}|{PROMPTS_HASH}|{FRAME_STEP_SEC}"
    try:
        old = _json.loads(out.read_text())
        known = old["clips"] if old["key"] == key else {}
    except (OSError, ValueError, KeyError, TypeError):
        known = {}
    embeddings = frame_store.load(AUTO_DIR) if known else {}
    clips, todo = {}, []
    names = {f: f.stem for f in sorted((AUTO_DIR / "autocut").glob("*.mp4")) if not is_photo(f.stem)}
    names |= {f: f.stem.removesuffix("_f0") for f in sorted((AUTO_DIR / "frames").glob("*-photo-*_f0.jpg"))}
    for f, name in names.items():
        if not (fp := motion_cache_fingerprint(f)):
            continue
        entry = known.get(name)
        if (entry and (entry["mtime"], entry["size"]) == fp
                and len(embeddings.get(name, ())) == len(entry["t"])):
            clips[name] = entry
        else:
            todo.append((f, {"mtime": fp[0], "size": fp[1]}))
    print(f"Frame scores: {len(todo)} clip(s) to score, {len(clips)} cached")

    with tempfile.TemporaryDirectory(prefix="clip_frames_") as tmp:
        def extract(n: int):
            f, entry = todo[n]
            if f.suffix == ".jpg":
                entry |= {"dur": 0.0, "t": [0.0], "sharp": [round(_sharpness(f), 1)]}
                return [f]
            d = Path(tmp) / str(n)
            d.mkdir()
            entry["dur"] = round(_probe_duration(f), 3)
            subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-threads", "2", "-i", str(f),
                            "-vf", _frame_vf(f, f"fps=1/{FRAME_STEP_SEC},scale=960:-2"), "-q:v", "4",
                            str(d / "%05d.jpg")], capture_output=True)
            frames = sorted(d.glob("*.jpg"))
            entry["t"] = [round(sampled_frame_ts(i, FRAME_STEP_SEC, entry["dur"]), 3)
                          for i in range(len(frames))]
            entry["sharp"] = [round(_sharpness(p), 1) for p in frames]
            return frames

        t0 = time.time()
        with ThreadPoolExecutor(max(2, min(12, (os.cpu_count() or 4) // 2))) as pool:
            paths = list(pool.map(extract, range(len(todo))))
        flat = [p for ps in paths for p in ps]
        print(f"  {len(flat)} frames extracted in {time.time() - t0:.0f}s")
        if flat:
            t0 = time.time()
            seen: dict[str, np.ndarray] = {}
            clip_vals = iter(_score_frames(flat, seen))
            blank = np.zeros_like(next(iter(seen.values()), np.zeros(1, np.float16)))
            _release_model()
            try:
                aes_vals = iter(_aesthetic_scores(flat))
            except Exception as e:
                print(f"  Aesthetic scoring skipped: {e}")
                aes_vals = iter([float("nan")] * len(flat))
            for (f, entry), ps in zip(todo, paths):
                entry["clip"] = [round(next(clip_vals), 5) for _ in ps]
                entry["aes"] = [round(next(aes_vals), 4) for _ in ps]
                if ps:
                    clips[names[f]] = entry
                    embeddings[names[f]] = np.stack([seen.get(str(p), blank) for p in ps])
            print(f"  scored in {time.time() - t0:.0f}s")
    if _active_scan_model != _SCAN_MODEL:
        key = "fallback model"          # score again once the right one loads
    frame_store.save(AUTO_DIR, {n: embeddings[n] for n in clips},
                     f"{_active_scan_model}|{_active_scan_pretrained}")
    part = out.with_suffix(".tmp")
    part.write_text(_json.dumps({"key": key, "clips": clips}, separators=(",", ":")))
    part.replace(out)
    if clips:
        _write_motion_cache(AUTO_DIR, AUTO_DIR / "autocut",
                            [{"scene": s, "dur": e["dur"]} for s, e in clips.items() if not is_photo(s)], FFMPEG)


def _score_taste_clips() -> None:
    """features.npz of taste_model.py: what frame_scores.json and frame_embeddings.npz
    hold, for the clips in to_score.json, each with the prompts of its project."""
    from concurrent.futures import ThreadPoolExecutor
    todo = _json.loads((AUTO_DIR / "to_score.json").read_text())
    flat = [Path(f) for c in todo["clips"] for f in c["frames"]]
    print(f"Taste: scoring {len(flat)} frames of {len(todo['clips'])} clips", flush=True)
    seen: dict[str, np.ndarray] = {}
    _score_frames(flat, seen)
    if _active_scan_model != _SCAN_MODEL:
        sys.exit("ERROR: the scan model did not load")
    texts = {}
    with torch.no_grad():
        for project, both in todo["prompts"].items():
            f = [_model.encode_text(_tokenizer(_parse_prompts(p)).to(DEVICE)) for p in both]
            texts[project] = [(x / x.norm(dim=-1, keepdim=True)).float().cpu().numpy() for x in f]
    _release_model()
    aes = dict(zip(map(str, flat), _aesthetic_scores(flat)))
    with ThreadPoolExecutor(8) as pool:
        sharp = dict(zip(map(str, flat), pool.map(_sharpness, flat)))
    out, backbone = AUTO_DIR / "features.npz", f"{_active_scan_model}|{_active_scan_pretrained}"
    new: dict[str, list] = {k: [] for k in ("names", "counts", "emb", "clip", "aes", "sharp")}
    for c in todo["clips"]:
        frames = [f for f in c["frames"] if f in seen]
        if not frames:
            continue
        emb = np.stack([seen[f] for f in frames])
        pos, neg = texts[c["project"]]
        new["names"].append([c["id"]])
        new["counts"].append([len(frames)])
        new["emb"].append(emb)
        new["clip"].append((emb @ pos.T).mean(1) - (emb @ neg.T).mean(1) * NEG_WEIGHT)
        new["aes"].append([aes[f] for f in frames])
        new["sharp"].append([sharp[f] for f in frames])
    try:
        with np.load(out) as z:
            if str(z["backbone"]) == backbone:
                new = {k: [z[k], *v] for k, v in new.items()}
    except (OSError, KeyError, ValueError):
        pass
    with open(part := out.with_suffix(".tmp"), "wb") as f:
        np.savez(f, backbone=backbone, **{k: np.concatenate(v) for k, v in new.items() if v})
    part.replace(out)


if CLIP_SCAN_PHASE in ("frames", "taste"):
    if CLIP_SCAN_PHASE == "frames":
        _event_texts()
        _score_clip_frames()
    else:
        _score_taste_clips()
    sys.exit(0)


# ── Source files ──────────────────────────────────────────────────────────────
def _find_videos(directory):
    seen = set()
    for ext in VIDEO_EXT:
        for f in directory.glob(f"*{ext}"):
            if f not in seen:
                seen.add(f); yield f
        for f in directory.glob(f"*{ext.upper()}"):
            if f not in seen:
                seen.add(f); yield f

if CAMERAS:
    source_files = sorted(
        f for cam in CAMERAS
        for f in _find_videos(WORK_DIR / cam)
        if not f.name.lower().startswith("highlight")
    )
else:
    source_files = sorted(
        f for f in _find_videos(WORK_DIR)
        if not f.name.lower().startswith("highlight")
    )

print(f"Source files: {len(source_files)}")

# Write camera_sources.csv
if CAMERAS and CLIP_SCAN_PHASE not in ("gravel", "events"):
    with open(CAM_SOURCES, "w", newline="") as fh:
        w = csv.writer(fh); w.writerow(["source", "camera"])
        for sf in source_files:
            cam = next((c for c in CAMERAS if f"/{c}/" in str(sf)), CAMERAS[-1])
            w.writerow([sf.stem, cam])

autocut_dir = AUTO_DIR / "autocut"
frames_dir  = AUTO_DIR / "frames"
autocut_dir.mkdir(parents=True, exist_ok=True)
frames_dir.mkdir(parents=True, exist_ok=True)

all_clips: list[dict] = []


# ── Phase: gravel ────────────────────────────────────────────────────────────

def _measure_road(road: list[Path], saved: dict, key: str) -> dict[str, dict]:
    """{recording: {"t", "gravel", "riding", …}} of the camera that looks ahead; only new and
    changed recordings are looked at."""
    from concurrent.futures import ThreadPoolExecutor
    from media_probe import motion_cache_fingerprint
    prints = {src.stem: list(motion_cache_fingerprint(src) or (0, 0)) for src in road}
    known = saved.get("files", {}) if saved.get("key") == key else {}
    files = {n: f for n, f in known.items() if f["file"] == prints.get(n)}
    todo = [src for src in road if src.stem not in files]
    if not todo:
        return files

    def pictures(src: Path, folder: Path) -> tuple[list[Path], float]:
        folder.mkdir()
        small = preview_of(src)
        subprocess.run([FFMPEG, "-v", "error", *_hw(small), "-threads", "2", "-skip_frame", "nokey", "-i", str(small),
                        "-an", "-vf", f"fps=1/{gravel.STEP_SEC},scale=960:-2", "-q:v", "4", f"{folder}/%05d.jpg"],
                       capture_output=True)
        return sorted(folder.glob("*.jpg")), _probe_duration(src)

    texts, t0 = None, time.time()
    with tempfile.TemporaryDirectory(prefix="gravel_") as tmp, ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(pictures, src, Path(tmp) / src.stem) for src in todo]
        for n, (src, job) in enumerate(zip(todo, jobs), 1):
            (found, dur), seen = job.result(), {}
            _score_frames(found, seen)
            if not seen:
                print(f"  ! {src.name}: no pictures, the road cannot be told")
                continue
            if texts is None:
                with torch.no_grad():
                    rows = {k: _model.encode_text(_tokenizer(list(v)).to(DEVICE)) for k, v in gravel.TEXTS.items()}
                texts = {k: (r / r.norm(dim=-1, keepdim=True)).float().cpu().numpy() for k, r in rows.items()}
            like_gravel, riding = gravel.measures(np.stack(list(seen.values())).astype(np.float32), texts)
            times = [round(sampled_frame_ts(int(Path(p).stem) - 1, gravel.STEP_SEC, dur), 1) for p in seen]
            files[src.stem] = {"file": prints[src.stem], "t": times, "gravel": like_gravel, "riding": riding}
            print(f"  [{n}/{len(todo)}] {src.name}: {len(times)} pictures of the road, {time.time() - t0:.0f}s so far", flush=True)
    return files


def _cut_for_the_story(ride: dict, epochs: dict[str, float]) -> dict[str, dict]:
    """{scene: {"start", "dur", "score"}} of the clips every camera lacks to tell the ride;
    those that are not there yet are cut."""
    by_camera: dict[str, list[Path]] = {}
    for src in source_files:
        if src.stem in epochs:
            by_camera.setdefault(src.parent.name, []).append(src)
    extra = {}
    for files in by_camera.values():
        scored, have, of = [], [], {}
        for src in files:
            begun = epochs[src.stem]
            try:
                raw = _json.loads((_raw_scores_dir / f"{src.stem}.json").read_text())
                peaks = _json.loads((_peaks_dir / f"{src.stem}.json").read_text())["peaks"]
            except (OSError, ValueError, KeyError):
                continue
            last = max(raw["timestamps"], default=0) - CLIP_DUR_SEC / 2
            for t, score in zip(raw["timestamps"], _smooth(raw["scores"], SMOOTH_WIN)):
                if CLIP_DUR_SEC / 2 <= t <= last:
                    scored.append((begun + t, score))
                    of[begun + t] = (src, t, score)
            have += [begun + _peak_clip_start(p) + CLIP_DUR_SEC / 2 for p in peaks]
        numbers: dict[str, int] = {}
        for at in gravel.more_moments(ride, scored, have, CLIP_DUR_SEC):
            src, t, score = of[at]
            n = numbers[src.stem] = numbers.get(src.stem, gravel.FIRST_NUMBER - 1) + 1
            extra[f"{src.stem}-clip-{n:03d}"] = {"src": src, "ts": t, "score": score, "dur": CLIP_DUR_SEC,
                                                 "start": round(t - CLIP_DUR_SEC / 2, 3)}
    return extra


def _gravel_road() -> None:
    print("Gravel road up to a summit:")
    saved = gravel.read(AUTO_DIR)
    key = f"{_SCAN_MODEL}|{_SCAN_PRETRAINED}|{gravel.STEP_SEC}|{_json.dumps(gravel.TEXTS, sort_keys=True)}"
    epochs = gravel.clock(WORK_DIR, FFPROBE)
    road = [f for f in source_files if f.stem in epochs and (not CAMERAS or f.parent.name == AUDIO_CAM)]
    files = saved.get("files", {})
    if not _cfg.getboolean("music_driven", "climb_story", fallback=True):
        ride = {"why": "climb_story is off"}
    elif not road:
        ride = {"why": "no camera looks at the road"}
    else:
        files = _measure_road(road, saved, key)
        if _active_scan_model != _SCAN_MODEL:
            key = "fallback model"
        rows = sorted((epochs[stem] + t, g, r) for stem, f in files.items()
                      for t, g, r in zip(f["t"], f["gravel"], f["riding"]))
        times = [r[0] for r in rows]
        stands = gravel.stands_in([r[2] for r in rows])
        for i, known in gravel.standing(WORK_DIR, times, epochs).items():
            stands[i] |= known
        ride = gravel.find(times, [r[1] for r in rows], stands)
    before = saved.get("extra", {})
    made = _cut_extra({} if "why" in ride else _cut_for_the_story(ride, epochs), before)

    part = (AUTO_DIR / gravel.FILE).with_suffix(".tmp")
    part.write_text(_json.dumps({
        "key": key, "files": files, "extra": made,
        "ride": ride if "why" in ride else gravel.anchored(ride, epochs, {n: f["t"] for n, f in files.items()})}))
    part.replace(AUTO_DIR / gravel.FILE)
    if "why" in ride:
        print(f"  none: {ride['why']}")
    else:
        clock = {k: time.strftime("%H:%M", time.localtime(v)) for k, v in ride.items()}
        print(f"  {clock['start']}-{clock['end']}, at the summit {clock['stop']}-{clock['go']}; "
              f"{len(made)} more clip(s) of it ({len(made.keys() - before.keys())} new)")


def _cut_extra(extra: dict[str, dict], before: dict[str, dict]) -> dict[str, dict]:
    """Cut the clips of extra ("src", "ts", "start", "dur", "score") that are not there yet,
    remove those of before that are not in it, and list them. Returns what was made."""
    from media_probe import motion_cache_fingerprint
    made = {}
    for scene, e in extra.items():
        clip, src = autocut_dir / f"{scene}.mp4", e.pop("src")
        old = before.get(scene, {})
        if (all(old.get(k) == e[k] for k in ("ts", "start", "dur"))
                and old.get("file") == list(motion_cache_fingerprint(clip) or ())
                and (frames_dir / f"{scene}_f0.jpg").exists()):
            made[scene] = old
        elif _extract_clip(src, e["start"], e["dur"], clip):
            _extract_single_frame(src, e["ts"], frames_dir / f"{scene}_f0.jpg", _probe_duration(src))
            made[scene] = {**e, "file": list(motion_cache_fingerprint(clip))}
    for scene in before.keys() - made.keys():
        for f in (autocut_dir / f"{scene}.mp4", frames_dir / f"{scene}_f0.jpg"):
            f.unlink(missing_ok=True)
    _list_clips(made, before.keys() | made.keys())
    _write_motion_cache(AUTO_DIR, autocut_dir, [{"scene": n, "dur": c["dur"]} for n, c in made.items()], FFMPEG)

    return made


def _event_clips() -> None:
    """The clips events_scan.py asks for, and the frame scores of the new ones."""
    made_file = AUTO_DIR / "event_clips.json"
    before = _json.loads(made_file.read_text()) if made_file.exists() else {}
    by_name, extra = {f.stem: f for f in source_files}, {}
    for scene, c in day_events.read(AUTO_DIR).get("cut", {}).items():
        if (src := by_name.get(c["source"])) is None:
            continue
        start = max(0.0, min(c["ts"] - c["dur"] / 2, _probe_duration(src) - c["dur"]))
        try:
            raw = _json.loads((_raw_scores_dir / f"{src.stem}.json").read_text())
            score = min(zip(raw["timestamps"], raw["scores"]), key=lambda x: abs(x[0] - c["ts"]))[1]
        except (OSError, ValueError, KeyError):
            score = 0.0
        extra[scene] = {"src": src, "ts": c["ts"], "start": round(start, 3), "dur": c["dur"], "score": score}
    if not extra and not before:
        return
    made = _cut_extra(extra, before)
    made_file.write_text(_json.dumps(made))
    print(f"Clips cut for events: {len(made)} ({len(made.keys() - before.keys())} new)")
    _score_clip_frames()


def _list_clips(clips: dict[str, dict], replace) -> None:
    """Put the clips cut for a purpose into the scores of all cameras and the length cache."""
    import cv2
    path = Path(OUTPUT_CSV_ALLCAM)
    if not path.exists() or not replace:
        return
    with open(path) as f:
        reader = csv.DictReader(f)
        cols, rows = reader.fieldnames or [], [r for r in reader if r["scene"] not in replace]
    for scene, c in clips.items():
        picture = cv2.imread(str(frames_dir / f"{scene}_f0.jpg"))
        light = "" if picture is None else round(float(np.median(cv2.cvtColor(picture, cv2.COLOR_BGR2YUV)[:, :, 0])), 1)
        rows.append({"scene": scene, "score": c["score"], "offset_sec": c["start"], "avg_brightness": light})
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows(rows)
    lengths = AUTO_DIR / "duration_cache.json"
    known = _json.loads(lengths.read_text()) if lengths.exists() else {}
    known = {k: v for k, v in known.items() if k.removesuffix(".mp4") not in replace}
    lengths.write_text(_json.dumps(known | {f"{s}.mp4": c["dur"] for s, c in clips.items()}))


if CLIP_SCAN_PHASE in ("gravel", "events"):
    _gravel_road() if CLIP_SCAN_PHASE == "gravel" else _event_clips()
    sys.exit(0)


# ── Phase: reextract — re-cut clips only, keep frames + CSVs ─────────────────
if CLIP_SCAN_PHASE == "reextract":
    for sf_idx, sf in enumerate(source_files, 1):
        peaks_path = _peaks_dir / f"{sf.stem}.json"
        if not peaks_path.exists():
            print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: no cached peaks — skipping")
            continue
        pd = _json.loads(peaks_path.read_text())
        cam = next((c for c in CAMERAS if f"/{c}/" in str(sf)), CAMERAS[0] if CAMERAS else "")
        is_main = (cam == AUDIO_CAM or not CAMERAS)
        for old in autocut_dir.glob(f"{sf.stem}-clip-*.mp4"):
            old.unlink()
        file_dur = _probe_duration(sf)
        frames_missing = 0
        clips_failed = 0
        for i, peak in enumerate(pd["peaks"], 1):
            clip_start = peak["clip_start"] = _clip_window_start(peak["ts"], file_dur)
            scene_name = f"{sf.stem}-clip-{i:03d}"
            if not _extract_clip(sf, clip_start, CLIP_DUR_SEC, autocut_dir / f"{scene_name}.mp4"):
                clips_failed += 1
                continue
            frame_path = frames_dir / f"{scene_name}_f0.jpg"
            if not frame_path.exists():
                _extract_single_frame(sf, peak["ts"], frame_path, file_dur)
                frames_missing += 1
            all_clips.append({"scene": scene_name, "score": peak["score"],
                               "pos_score": 0.0, "neg_score": 0.0,
                               "is_main": is_main, "offset_sec": clip_start})
        pd["clip_dur"] = CLIP_DUR_SEC
        # reextract only runs when the interval is unchanged — backfill it for
        # peaks files written before interval was part of the cache key.
        pd.setdefault("interval", INTERVAL_SEC)
        (_peaks_dir / f"{sf.stem}.json").write_text(_json.dumps(pd))
        extra = f" +{frames_missing} frames" if frames_missing else ""
        if clips_failed:
            extra += f" ({clips_failed} failed, excluded)"
        print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: {len(pd['peaks'])} clips re-extracted{extra}")

    _dur_cache = {f"{c['scene']}.mp4": CLIP_DUR_SEC for c in all_clips}
    (AUTO_DIR / "duration_cache.json").write_text(_json.dumps(_dur_cache))
    if all_clips:
        _write_motion_cache(AUTO_DIR, autocut_dir, all_clips, FFMPEG)
    # clip_start moved with the new duration — refresh offset_sec in both
    # score CSVs or downstream sync (sync-bans, gallery timestamps) keeps
    # using the OLD starts (audit #7).
    _off_map = {c["scene"]: f"{c['offset_sec']:.1f}" for c in all_clips}
    for _csvp in (OUTPUT_CSV, OUTPUT_CSV_ALLCAM):
        _csvp = Path(_csvp)
        if not _csvp.exists():
            continue
        with open(_csvp) as _fh:
            _rd = csv.DictReader(_fh)
            _cols = _rd.fieldnames or []
            _rows = list(_rd)
        if "offset_sec" not in _cols:
            continue
        for _r in _rows:
            if _r.get("scene") in _off_map:
                _r["offset_sec"] = _off_map[_r["scene"]]
        with open(_csvp, "w", newline="") as _fh:
            _w = csv.DictWriter(_fh, fieldnames=_cols)
            _w.writeheader()
            _w.writerows(_rows)
    print("  offset_sec refreshed in score CSVs")
    print(f"\nRe-extracted: {len(all_clips)} clips with dur={CLIP_DUR_SEC}s")
    _report_failed_clips()
    sys.exit(0)


# ── Phase: reselect — reload raw scores, re-pick peaks, re-extract ────────────
if CLIP_SCAN_PHASE == "reselect":
    _ensure_model()
    min_gap_frames = max(1, int(MIN_GAP_SEC / INTERVAL_SEC))
    for sf_idx, sf in enumerate(source_files, 1):
        raw_path = _raw_scores_dir / f"{sf.stem}.json"
        if not raw_path.exists():
            print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: no cached raw scores — skipping")
            continue
        raw_data   = _json.loads(raw_path.read_text())
        # Raw cache written under different sampling/prompts is not reusable.
        if (raw_data.get("interval") not in (None, INTERVAL_SEC)
                or (raw_data.get("prompts") or PROMPTS_HASH) != PROMPTS_HASH):
            print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: raw cache stale (interval/prompts) — skipping")
            continue
        raw_scores = raw_data["scores"]
        timestamps = raw_data["timestamps"]
        if not raw_scores:
            # Short/empty file — keep coverage complete with empty peaks.
            _save_peaks(sf.stem, [])
            continue
        cam = next((c for c in CAMERAS if f"/{c}/" in str(sf)), CAMERAS[0] if CAMERAS else "")
        is_main = (cam == AUDIO_CAM or not CAMERAS)
        for old in autocut_dir.glob(f"{sf.stem}-clip-*.mp4"):
            old.unlink()
        for old in frames_dir.glob(f"{sf.stem}-clip-*_f0.jpg"):
            old.unlink()
        smoothed, _, peak_idxs = _pick_peaks(sf.stem, raw_scores, timestamps, min_gap_frames)
        _peaks_list = []
        file_dur = _probe_duration(sf)
        for i, peak_i in enumerate(peak_idxs, 1):
            peak_ts    = timestamps[peak_i]
            clip_start = _clip_window_start(peak_ts, file_dur)
            scene_name = f"{sf.stem}-clip-{i:03d}"
            # Keep the peak in _peaks_list regardless (so a future reextract
            # can retry it) but only publish a scene record on real success.
            if _extract_clip(sf, clip_start, CLIP_DUR_SEC, autocut_dir / f"{scene_name}.mp4"):
                _extract_single_frame(sf, peak_ts, frames_dir / f"{scene_name}_f0.jpg", file_dur)
                all_clips.append({"scene": scene_name, "score": raw_scores[peak_i],
                                   "pos_score": 0.0, "neg_score": 0.0,
                                   "is_main": is_main, "offset_sec": clip_start})
            _peaks_list.append({"ts": peak_ts, "score": smoothed[peak_i],
                                "clip_name": scene_name, "clip_start": clip_start})
        _peaks_dir.mkdir(parents=True, exist_ok=True)
        _save_peaks(sf.stem, _peaks_list)
        print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: {len(peak_idxs)} peaks")


# ── Phase: all — full scan → score → peaks → extract ─────────────────────────
if CLIP_SCAN_PHASE == "all":
    _ensure_model()
    min_gap_frames = max(1, int(MIN_GAP_SEC / INTERVAL_SEC))
    _raw_scores_dir.mkdir(parents=True, exist_ok=True)
    _peaks_dir.mkdir(parents=True, exist_ok=True)

    for sf_idx, sf in enumerate(source_files, 1):
        cam = next((c for c in CAMERAS if f"/{c}/" in str(sf)), CAMERAS[0] if CAMERAS else "")
        is_main = (cam == AUDIO_CAM or not CAMERAS)

        # Resume support: skip files fully processed in a prior interrupted run.
        # Only skip if frame thumbnails also exist — if frames/ was cleared, reprocess.
        _cached_peaks_path = _peaks_dir / f"{sf.stem}.json"
        if _cached_peaks_path.exists():
            try:
                _cp = _json.loads(_cached_peaks_path.read_text())
                if (_cp.get("min_gap") == MIN_GAP_SEC and _cp.get("clip_dur") == CLIP_DUR_SEC
                        and _cp.get("interval") == INTERVAL_SEC):
                    _raw_there = _raw_scores_dir / f"{sf.stem}.json"
                    _added = _add_left_out(sf.stem, _cp, _json.loads(_raw_there.read_text()) if _raw_there.exists() else {},
                                           _probe_duration(sf))
                    _cached_peaks_path.write_text(_json.dumps(_cp))
                    if _added:
                        print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: {_added} more moment(s), the old score floor had left them out")
                    _pk = _cp.get("peaks", [])
                    # ALL clips + ALL thumbnails, not "any" — a single
                    # survivor was blessing an incomplete set and later
                    # crashing scoring on the missing files (audit #21).
                    _frames_ok = _pk and all(
                        (AUTO_DIR / "frames" / (_p["clip_name"] + "_f0.jpg")).exists()
                        and (AUTO_DIR / "autocut" / (_p["clip_name"] + ".mp4")).exists()
                        for _p in _pk
                    )
                    if _frames_ok:
                        print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: cached ({len(_pk)} peaks), skipping")
                        for _p in _pk:
                            all_clips.append({
                                "scene":      _p["clip_name"],
                                "score":      _p["score"],
                                "pos_score":  0.0,
                                "neg_score":  0.0,
                                "is_main":    is_main,
                                "offset_sec": _peak_clip_start(_p),
                            })
                        continue
                    elif _pk:
                        # Peaks cached but clips/frames missing — cut only those, without GPU
                        _gone = [_p for _p in _pk if not (autocut_dir / f"{_p['clip_name']}.mp4").exists()]
                        print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: cutting {len(_gone)} of {len(_pk)} clips")
                        _n_failed = 0
                        _file_dur = _probe_duration(sf)
                        for _p in _pk:
                            _clip_start = _p["clip_start"] = _peak_clip_start(_p)
                            _sname = _p["clip_name"]
                            if _p in _gone and not _extract_clip(sf, _clip_start, CLIP_DUR_SEC, autocut_dir / f"{_sname}.mp4"):
                                _n_failed += 1
                                continue
                            if not (frames_dir / f"{_sname}_f0.jpg").exists():
                                _extract_single_frame(sf, _p["ts"], frames_dir / f"{_sname}_f0.jpg", _file_dur)
                            all_clips.append({
                                "scene":      _sname,
                                "score":      _p["score"],
                                "pos_score":  0.0,
                                "neg_score":  0.0,
                                "is_main":    is_main,
                                "offset_sec": _clip_start,
                            })
                        _cached_peaks_path.write_text(_json.dumps(_cp))
                        _ok_n = len(_pk) - _n_failed
                        print(f"    → {_ok_n} clips" + (f" ({_n_failed} failed)" if _n_failed else ""))
                        continue
                    else:
                        print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: peaks empty — reprocessing")
            except Exception:
                pass

        # Raw scores cached at matching interval? Skip GPU, re-pick peaks directly.
        _raw_path = _raw_scores_dir / f"{sf.stem}.json"
        if _raw_path.exists():
            try:
                _rd = _json.loads(_raw_path.read_text())
                # Legacy files without the prompts field stay reusable; a
                # mismatching hash means the scores answer different prompts.
                if (_rd.get("interval") == INTERVAL_SEC and _rd.get("scores")
                        and (_rd.get("prompts") or PROMPTS_HASH) == PROMPTS_HASH):
                    _rs = _rd["scores"]
                    _ts = _rd.get("timestamps", [i * INTERVAL_SEC for i in range(len(_rs))])
                    print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: scores cached — re-picking peaks")
                    _smoothed, _, _peak_idxs = _pick_peaks(sf.stem, _rs, _ts, min_gap_frames)
                    cam_clip_n = sum(1 for c in all_clips if c["scene"].startswith(sf.stem + "-clip-"))
                    _peaks_list = []
                    for _old in autocut_dir.glob(f"{sf.stem}-clip-*.mp4"):
                        _old.unlink()
                    _file_dur = _probe_duration(sf)
                    for _pi in _peak_idxs:
                        _peak_ts = _ts[_pi]
                        _clip_start = _clip_window_start(_peak_ts, _file_dur)
                        cam_clip_n += 1
                        _sname = f"{sf.stem}-clip-{cam_clip_n:03d}"
                        if _extract_clip(sf, _clip_start, CLIP_DUR_SEC, autocut_dir / f"{_sname}.mp4"):
                            _extract_single_frame(sf, _peak_ts, frames_dir / f"{_sname}_f0.jpg", _file_dur)
                            all_clips.append({"scene": _sname, "score": _rs[_pi],
                                              "pos_score": 0.0, "neg_score": 0.0,
                                              "is_main": is_main, "offset_sec": _clip_start})
                        _peaks_list.append({"ts": _peak_ts, "score": _smoothed[_pi],
                                            "clip_name": _sname, "clip_start": _clip_start})
                    _save_peaks(sf.stem, _peaks_list)
                    print(f"    → {len(_peak_idxs)} peaks (no GPU)")
                    continue
            except Exception:
                pass

        dur = _probe_duration(sf)
        if dur < INTERVAL_SEC:
            print(f"  [{sf_idx}/{len(source_files)}] {sf.name}: too short ({dur:.1f}s), skipped")
            # Write empty cache entries so this file counts as COVERED — one
            # short GoPro fragment must not force full "all" rescans forever.
            _raw_scores_dir.mkdir(parents=True, exist_ok=True)
            (_raw_scores_dir / f"{sf.stem}.json").write_text(
                _json.dumps({"interval": INTERVAL_SEC, "prompts": PROMPTS_HASH,
                             "timestamps": [], "scores": []}))
            _peaks_dir.mkdir(parents=True, exist_ok=True)
            _save_peaks(sf.stem, [])
            continue

        n_frames_expected = max(1, int(dur / INTERVAL_SEC))
        print(f"  [{sf_idx}/{len(source_files)}] {sf.name} ({dur:.0f}s, ~{n_frames_expected} frames)...")

        with tempfile.TemporaryDirectory(prefix="clip_scan_") as tmp:
            tmp_dir = Path(tmp)
            frame_paths, _timestamps = _extract_frames_to_dir(sf, tmp_dir, INTERVAL_SEC, dur)
            if not frame_paths:
                print(f"    WARNING: no frames extracted — skipping")
                continue

            t0 = time.time()
            raw_scores = _score_frames(frame_paths)
            elapsed = time.time() - t0
            print(f"    Scored {len(raw_scores)} frames in {elapsed:.1f}s")
            _release_gpu_cache()

            # Save raw scores for future reselect
            (_raw_scores_dir / f"{sf.stem}.json").write_text(
                _json.dumps({"interval": INTERVAL_SEC, "prompts": PROMPTS_HASH,
                             "timestamps": _timestamps, "scores": raw_scores})
            )

            smoothed, _, peak_idxs = _pick_peaks(
                sf.stem, raw_scores, _timestamps, min_gap_frames)
            print(f"    Peaks: {len(peak_idxs)}  (scores: {[round(smoothed[i],3) for i in peak_idxs[:8]]})")

            cam_clip_n  = sum(1 for c in all_clips if c["scene"].startswith(sf.stem + "-clip-"))
            _peaks_list = []
            for peak_i in peak_idxs:
                peak_ts    = _timestamps[peak_i]
                clip_start = _clip_window_start(peak_ts, dur)
                cam_clip_n += 1
                scene_name  = f"{sf.stem}-clip-{cam_clip_n:03d}"

                clip_out = autocut_dir / f"{scene_name}.mp4"
                clip_newly_created = not clip_out.exists()
                if clip_newly_created and not _extract_clip(sf, clip_start, CLIP_DUR_SEC, clip_out):
                    # Keep the peak for a future reextract retry, but don't
                    # publish a scene record for a clip that doesn't exist.
                    _peaks_list.append({"ts": peak_ts, "score": smoothed[peak_i],
                                        "clip_name": scene_name, "clip_start": clip_start})
                    continue

                peak_frame_src = frame_paths[peak_i]
                peak_frame_dst = frames_dir / f"{scene_name}_f0.jpg"
                if clip_newly_created or not peak_frame_dst.exists():
                    import shutil
                    peak_frame_dst.unlink(missing_ok=True)
                    shutil.copy2(peak_frame_src, peak_frame_dst)

                all_clips.append({
                    "scene":      scene_name,
                    "score":      raw_scores[peak_i],
                    "pos_score":  0.0,
                    "neg_score":  0.0,
                    "is_main":    is_main,
                    "offset_sec": clip_start,
                })
                _peaks_list.append({"ts": peak_ts, "score": smoothed[peak_i],
                                    "clip_name": scene_name, "clip_start": clip_start})

            # Save selected peaks for future reextract
            _save_peaks(sf.stem, _peaks_list)


# ── Re-score peak frames for accurate pos/neg columns ─────────────────────────
if all_clips:
    peak_frame_paths = [frames_dir / f"{c['scene']}_f0.jpg" for c in all_clips]
    print(f"\nRe-scoring {len(peak_frame_paths)} peak frames for CSV...")

    _ensure_model()
    import platform as _plat
    _nw = 0 if _plat.system() == "Darwin" else NUM_WORKERS
    ds = _FrameDS(peak_frame_paths, _preprocess)
    loader = DataLoader(ds, batch_size=BATCH_SIZE, num_workers=_nw,
                        pin_memory=(DEVICE == "cuda"),
                        prefetch_factor=2 if _nw > 0 else None)
    path_to_scores: dict[str, tuple] = {}
    path_to_emb:    dict[str, np.ndarray] = {}

    for imgs, paths, oks in loader:
        mask = oks.bool()
        if not mask.any(): continue
        t = imgs[mask].to(DEVICE, non_blocking=True)
        vp = [p for p, ok in zip(paths, oks.tolist()) if ok]
        with torch.no_grad(), torch.amp.autocast(
            device_type=DEVICE if DEVICE != "mps" else "cpu",
            enabled=(DEVICE == "cuda"),
        ):
            f = _model.encode_image(t); f /= f.norm(dim=-1, keepdim=True)
            pf = _pos_feat.to(f.dtype); nf = _neg_feat.to(f.dtype)
            ps = (f @ pf.T).mean(1); ns = (f @ nf.T).mean(1)
            fs = ps - ns * NEG_WEIGHT
        embs = f.float().cpu().numpy()
        for path, p_s, n_s, f_s, emb in zip(vp, ps.float().cpu().tolist(),
                                              ns.float().cpu().tolist(),
                                              fs.float().cpu().tolist(), embs):
            path_to_scores[path] = (f_s, p_s, n_s)
            path_to_emb[path] = emb

    for clip, fp in zip(all_clips, peak_frame_paths):
        sc = path_to_scores.get(str(fp))
        if sc:
            clip["score"], clip["pos_score"], clip["neg_score"] = sc

    # Peak re-scoring was the LAST use of the scan model — free it BEFORE
    # the aesthetic pass. On an 8 GB card the resident SO400M (+ allocator
    # cache) left no room: V2.5 OOMed and even the ViT-L fallback died.
    _release_model()

    try:
        aes_vals = _aesthetic_scores([frames_dir / f"{c['scene']}_f0.jpg" for c in all_clips],
                                     path_to_emb)
        for clip, av in zip(all_clips, aes_vals):
            clip["aesthetic_score"] = round(av, 4)
        print(f"Aesthetic: {min(aes_vals):.2f}–{max(aes_vals):.2f}  mean={sum(aes_vals)/len(aes_vals):.2f}")
    except Exception as e:
        print(f"Aesthetic scoring skipped: {e}")
        for clip in all_clips: clip.setdefault("aesthetic_score", float("nan"))

    # Persist embeddings for mood_score.py (same npz format as clip_score.py)
    try:
        _emb_names = [c["scene"] for c in all_clips]
        _emb_dim = next((v.shape[0] for v in path_to_emb.values()), 768)
        _emb_mat = np.array(
            [path_to_emb.get(str(frames_dir / f"{s}_f0.jpg"),
                             np.zeros(_emb_dim, dtype=np.float32))
             for s in _emb_names], dtype=np.float32)
        np.savez(str(AUTO_DIR / "scene_embeddings.npz"),
                 names=np.array(_emb_names), embeddings=_emb_mat,
                 model=np.array(_active_scan_model),
                 pretrained=np.array(_active_scan_pretrained))
        print(f"Embeddings saved: {len(_emb_names)} × {_emb_dim} → scene_embeddings.npz")
    except Exception as e:
        print(f"Embeddings save skipped: {e}")

    # Brightness (median Y-channel)
    try:
        import cv2 as _cv2
        for clip in all_clips:
            _fp = frames_dir / f"{clip['scene']}_f0.jpg"
            try:
                _img = _cv2.imread(str(_fp))
                if _img is not None:
                    _y = _cv2.cvtColor(_img, _cv2.COLOR_BGR2YUV)[:, :, 0]
                    clip["avg_brightness"] = round(float(np.median(_y)), 1)
                else:
                    clip["avg_brightness"] = float("nan")
            except Exception:
                clip["avg_brightness"] = float("nan")
    except ImportError:
        for clip in all_clips:
            clip.setdefault("avg_brightness", float("nan"))

    # Write CSVs
    fieldnames = ["scene", "score", "pos_score", "neg_score", "aesthetic_score", "offset_sec", "avg_brightness"]
    main_clips = [c for c in all_clips if c["is_main"]]
    all_clips_sorted  = sorted(all_clips, key=lambda c: c["score"], reverse=True)
    main_clips_sorted = sorted(main_clips, key=lambda c: c["score"], reverse=True)

    with open(OUTPUT_CSV_ALLCAM, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader(); w.writerows(all_clips_sorted)
    with open(OUTPUT_CSV, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader(); w.writerows(main_clips_sorted)

    # Write duration_cache.json
    _dur_cache = {f"{c['scene']}.mp4": CLIP_DUR_SEC for c in all_clips}
    (AUTO_DIR / "duration_cache.json").write_text(_json.dumps(_dur_cache))
    if all_clips:
        _write_motion_cache(AUTO_DIR, autocut_dir, all_clips, FFMPEG)

    print(f"\nScored: {len(main_clips_sorted)} main-cam clips"
          + (f" + {len(all_clips)-len(main_clips)} back-cam" if len(all_clips) > len(main_clips) else ""))
    if main_clips_sorted:
        sc = [c["score"] for c in main_clips_sorted]
        print(f"Score range: {min(sc):.3f} – {max(sc):.3f}")
    print(f"\nTop 10:")
    for c in main_clips_sorted[:10]:
        print(f"  {c['scene']:50s} {c['score']:.4f}")
    _report_failed_clips()
else:
    print("No clips extracted.")
    _report_failed_clips()
    sys.exit(1)
