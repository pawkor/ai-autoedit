#!/usr/bin/env python3
"""
music_driven.py — Music-to-Motion Alignment highlight assembler.

The music decides where the cuts are, edit_plan.py decides what plays there:
  1. Analyses the music track → beats, bars, loudness, structure
  2. Places photos and phone clips, cuts the rest into shots on the beats
  3. Rates every clip from its scored frames (Analyze → frame_scores.json)
  4. Plans the whole film at once and renders it

Inputs:
  _autoframe/autocut/*.mp4     — clips from clip_scan
  _autoframe/scene_scores*.csv — CLIP scores
  _autoframe/frame_scores.json — quality along every clip
  <music_file>                 — track to drive the edit

Output:
  _autoframe/highlight_music_driven.mp4
"""
from __future__ import annotations

import csv
import functools
from collections import Counter
from datetime import datetime
import json as _json
import os
import random
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import day_events
import edit_plan
import frame_store
import gravel
import insta360_scan
import taste_model

_WORKERS = min(os.cpu_count() or 4, 12)

def _ts() -> str:
    return datetime.now().strftime("[%H:%M:%S]")


# ── Music analysis ────────────────────────────────────────────────────────────

def _get_chorus_whisperx(music_path: Path) -> list[tuple[float, float]]:
    """
    Use WhisperX forced alignment to find chorus regions via repeated lyrics.
    Returns list of (start, end) timestamp pairs.
    Returns [] if WhisperX unavailable, transcription fails, or music is instrumental.
    Cache: .chorus_{stem}.json next to music file.
    """
    cache = music_path.parent / f".chorus_{music_path.stem}.json"
    if cache.exists():
        try:
            return [tuple(x) for x in _json.loads(cache.read_text())]
        except Exception:
            pass

    try:
        # torchaudio ≥2.1 removed AudioMetaData; patch before importing whisperx
        import torchaudio as _ta
        if not hasattr(_ta, "AudioMetaData"):
            _ta.AudioMetaData = type("AudioMetaData", (), {})
        import whisperx as _wx
    except (ImportError, Exception):
        return []

    try:
        from device_policy import select_torch_device
        # float16 compute_type — CPU isn't a sane fallback here, so require
        # CUDA; the enclosing except already logs this as "skipped" (an
        # intentional, pre-existing degrade-gracefully path, not a new one).
        _device = select_torch_device("WhisperX", require_cuda=True)
        _model = _wx.load_model("large-v3", _device, compute_type="float16")
        _audio = _wx.load_audio(str(music_path))
        _res   = _model.transcribe(_audio, batch_size=16)
        del _model  # free VRAM before alignment model loads

        _lang = _res.get("language", "en") or "en"
        _ma, _meta = _wx.load_align_model(language_code=_lang, device=_device)
        _res = _wx.align(_res["segments"], _ma, _meta, _audio, _device,
                          return_char_alignments=False)
        del _ma

        words = [
            {"word": w["word"].lower().strip("'\".,!? "), "start": w["start"]}
            for w in _res.get("word_segments", [])
            if w.get("word") and w.get("start") is not None
        ]
        if len(words) < 20:
            return []  # instrumental / too sparse to detect structure

        # Sliding 4-second windows; signature = first 5 non-empty words
        WIN, STEP = 4.0, 2.0
        duration = float(_audio.shape[-1]) / 16000
        fingerprints: dict[str, list[float]] = {}
        t = 0.0
        while t < duration:
            bucket = [w["word"] for w in words if t <= w["start"] < t + WIN][:5]
            sig = " ".join(w for w in bucket if w)
            if len(sig.split()) >= 3:
                fingerprints.setdefault(sig, []).append(t)
            t += STEP

        # Repeated fingerprints (≥3 occurrences) mark chorus
        chorus_ts: list[float] = sorted({
            ts for sig, times in fingerprints.items()
            if len(times) >= 3
            for ts in times
        })
        if not chorus_ts:
            return []

        # Merge overlapping windows into contiguous regions
        regions: list[tuple[float, float]] = []
        r_start = chorus_ts[0]
        r_end   = chorus_ts[0] + WIN
        for t in chorus_ts[1:]:
            if t <= r_end + STEP:
                r_end = t + WIN
            else:
                regions.append((r_start, r_end))
                r_start, r_end = t, t + WIN
        regions.append((r_start, r_end))

        cache.write_text(_json.dumps(regions))
        print(f"  [WhisperX] {len(regions)} chorus region(s) detected  lang={_lang}")
        return regions

    except Exception as _e:
        print(f"  [WhisperX] skipped: {_e}")
        return []


def analyze_music(music_path: Path) -> dict:
    """
    Returns: duration, tempo, beat_times[], downbeat_times[], section_energy[]
    (loudness per beat, 0-1), segments[] (structure with loudness, 0-1).
    """
    import warnings
    warnings.filterwarnings("ignore", message=".*PySoundFile.*")
    warnings.filterwarnings("ignore", message=".*audioread.*")
    import librosa

    print(f"  Music: {music_path.name} …", end="", flush=True)
    # Decode via ffmpeg → temp WAV so PySoundFile handles it (avoids audioread deprecation)
    ffmpeg = "ffmpeg"
    _tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    _tmp.close()
    _beatthis_beats: list[float] | None = None
    _beatthis_downbeats: list[float] | None = None
    _beatnet_beats: list[float] | None = None
    try:
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(music_path),
             "-ar", "22050", "-ac", "1", _tmp.name],
            check=True,
        )
        y, sr = librosa.load(_tmp.name, sr=None, mono=True)
        # Beat This! (ISMIR 2024) is the preferred detector when installed.
        # It predicts beat times directly, without the librosa DBN/grid
        # approximation.  Keep this optional so existing images can still
        # analyze music while dependencies are being rebuilt.
        try:
            import torch as _torch
            from beat_this.inference import File2Beats as _File2Beats
            from device_policy import select_torch_device
            _bt_device = select_torch_device("Beat This!")
            _bt = _File2Beats(checkpoint_path="final0", device=_bt_device, dbn=False)
            _bt_out = _bt(_tmp.name)
            # File2Beats always returns (beats, downbeats) — Postprocessor.__call__
            # (beat_this/inference.py) documents this tuple unconditionally,
            # regardless of dbn=True/False. Only `[0]` (beats) was used before
            # (2026-10-06: downbeats now extracted too, for section-cut snapping).
            if isinstance(_bt_out, tuple):
                _bt_raw, _bt_db_raw = _bt_out[0], _bt_out[1]
            else:
                _bt_raw, _bt_db_raw = _bt_out, None
            if hasattr(_bt_raw, "detach"):
                _bt_raw = _bt_raw.detach().cpu().numpy()
            _bt_arr = np.asarray(_bt_raw, dtype=float)
            if _bt_arr.ndim > 1:
                _bt_arr = _bt_arr[:, 0]
            _beatthis_beats = sorted({float(t) for t in _bt_arr.ravel()
                                      if np.isfinite(t) and 0.0 <= t < len(y) / sr})
            if _bt_db_raw is not None:
                if hasattr(_bt_db_raw, "detach"):
                    _bt_db_raw = _bt_db_raw.detach().cpu().numpy()
                _bt_db_arr = np.asarray(_bt_db_raw, dtype=float)
                if _bt_db_arr.ndim > 1:
                    _bt_db_arr = _bt_db_arr[:, 0]
                _beatthis_downbeats = sorted({float(t) for t in _bt_db_arr.ravel()
                                              if np.isfinite(t) and 0.0 <= t < len(y) / sr})
            del _bt
            if _bt_device == "cuda":
                _torch.cuda.empty_cache()
            if len(_beatthis_beats) < 4:
                _beatthis_beats = None
                _beatthis_downbeats = None
        except Exception as _bt_err:
            print(f"  [Beat This!] unavailable — falling back ({_bt_err})")
        try:
            if _beatthis_beats is not None:
                raise ImportError("Beat This! succeeded — BeatNet not needed")
            from beatnet import BeatNet as _BeatNet
            _bn_out = np.array(
                _BeatNet(1, mode="offline", inference_model="DBN",
                         plot=[], thread=False).process(_tmp.name)
            )
            if _bn_out.ndim == 2 and len(_bn_out) > 4:
                _beatnet_beats = _bn_out[:, 0].tolist()
        except Exception:
            pass
    finally:
        Path(_tmp.name).unlink(missing_ok=True)
    duration = len(y) / sr

    hop = 512
    # Onset strength as input to beat_track → more accurate beat timestamps
    onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    tempo, beat_frames = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, hop_length=hop)
    tempo = float(np.squeeze(tempo))  # librosa ≥0.10 returns 0-dim array
    beat_times = librosa.frames_to_time(beat_frames, sr=sr, hop_length=hop).tolist()

    # Downbeats (bar-start beats) — only Beat This! provides them; BeatNet and
    # the librosa fallback have no downbeat concept, so they get none.
    downbeat_times: list[float] = []

    if _beatthis_beats:
        beat_times = _beatthis_beats
        downbeat_times = _beatthis_downbeats or []
        _ivals = np.diff(beat_times)
        tempo = 60.0 / float(np.median(_ivals)) if len(_ivals) > 0 else tempo
        print(f"  [Beat This!] {len(beat_times)} beats  {tempo:.0f} BPM")
    elif _beatnet_beats:
        beat_times = _beatnet_beats
        _ivals = np.diff(beat_times)
        tempo = 60.0 / float(np.median(_ivals)) if len(_ivals) > 0 else tempo
        print(f"  [BeatNet] {len(beat_times)} beats  {tempo:.0f} BPM")

    # Section-level energy: RMS smoothed over ~4s windows.
    # This captures intro/verse/chorus/outro dynamics rather than per-beat pulse.
    _sec_hop = int(sr * 0.1)   # 100ms hop for fine resolution
    _sec_win = int(sr * 4.0)   # 4-second window — section granularity
    rms = librosa.feature.rms(y=y, frame_length=_sec_win, hop_length=_sec_hop)[0]
    rms_times = librosa.times_like(rms, sr=sr, hop_length=_sec_hop)
    # Additional smoothing: running average of 2s to remove transients
    _smooth_win = max(1, int(2.0 / 0.1))
    try:
        from scipy.ndimage import uniform_filter1d as _uf1d
        rms_smooth = _uf1d(rms.astype(float), size=_smooth_win)
    except ImportError:
        rms_smooth = rms.astype(float)
    section_energy = np.interp(beat_times, rms_times, rms_smooth)
    s_min, s_max = section_energy.min(), section_energy.max()
    if s_max > s_min:
        section_energy = (section_energy - s_min) / (s_max - s_min)
    else:
        section_energy = np.ones(len(beat_times)) * 0.5

    # Structural segmentation: agglomerative clustering on chroma+MFCC.
    # Identifies verse/chorus/bridge boundaries; each segment gets an RMS energy level.
    try:
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=hop)
        mfcc   = librosa.feature.mfcc(y=y, sr=sr, hop_length=hop, n_mfcc=13)
        feat   = np.vstack([chroma, mfcc])
        k      = max(4, min(12, int(duration / 30)))  # ~1 boundary per 30s
        bound_frames = librosa.segment.agglomerative(feat, k=k)
        bound_times  = librosa.frames_to_time(bound_frames, sr=sr, hop_length=hop)
        seg_bounds   = np.concatenate([[0.0], bound_times, [float(duration)]])
        _segs: list[dict] = []
        for _si in range(len(seg_bounds) - 1):
            _ts, _te = float(seg_bounds[_si]), float(seg_bounds[_si + 1])
            _mask    = (rms_times >= _ts) & (rms_times < _te)
            _segs.append({"start": _ts, "end": _te,
                          "rms": float(rms_smooth[_mask].mean()) if _mask.any() else 0.0})
        _rms_v = np.array([s["rms"] for s in _segs])
        if _rms_v.max() > _rms_v.min():
            _rms_v = (_rms_v - _rms_v.min()) / (_rms_v.max() - _rms_v.min())
        for _si, _seg in enumerate(_segs):
            _seg["energy"] = float(_rms_v[_si])
        segments = _segs
    except Exception:
        segments = []

    # Boost segment energy at chorus regions detected via WhisperX repeated lyrics.
    # Additive+multiplicative so even low-RMS choruses (e.g. soft intro chorus) pull up.
    _chorus_regions = _get_chorus_whisperx(music_path)
    if _chorus_regions and segments:
        _boosted = 0
        for seg in segments:
            seg_mid = (seg["start"] + seg["end"]) / 2
            for c_start, c_end in _chorus_regions:
                if c_start <= seg_mid < c_end:
                    seg["energy"] = min(1.0, seg["energy"] * 1.3 + 0.25)
                    _boosted += 1
                    break
        if _boosted:
            print(f"  [WhisperX] boosted {_boosted}/{len(segments)} segments")

    print(f" {duration:.1f}s  {tempo:.0f} BPM  {len(beat_times)} beats  "
          f"{len(downbeat_times)} downbeats  "
          f"section_e=[{section_energy.min():.2f}..{section_energy.max():.2f}]"
          f"  segs={len(segments)}")
    return {
        "duration":         duration,
        "tempo":            tempo,
        "beat_times":       beat_times,
        "downbeat_times":   downbeat_times,
        "section_energy":   section_energy.tolist(),
        "segments":         segments,
    }


# ── End of the film ──────────────────────────────────────────────────────────────

_AUDIBLE_DB   = 30.0    # below the typical loudness of the track = not heard
_FADE_MAX_SEC = 8.0     # the fade starts at most this long before the audible end


def measure_music_end(music_path: Path, ffmpeg: str = "ffmpeg") -> tuple[float, float, float] | None:
    """(fade start, audible end, decoded length) in seconds, None when it cannot
    be measured. All three are equal when the track plays up to the end of the file."""
    sr, hop = 8000, 800                                   # 0.1 s steps
    try:
        r = subprocess.run([ffmpeg, "-v", "error", "-i", str(music_path), "-map", "0:a:0",
                            "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"], capture_output=True)
    except OSError:
        return None
    y = np.frombuffer(r.stdout[:len(r.stdout) // 4 * 4], np.float32).astype(float)
    n = len(y) // hop
    if r.returncode != 0 or n < 100:
        return None
    power = (y[:n * hop].reshape(-1, hop) ** 2).mean(axis=1)
    total = np.concatenate([[0.0], np.cumsum(power)])
    lo, hi = np.maximum(np.arange(n) - 5, 0), np.minimum(np.arange(n) + 5, n)
    short = 10 * np.log10(np.maximum(power, 1e-12))
    level = 10 * np.log10(np.maximum((total[hi] - total[lo]) / (hi - lo), 1e-12))   # 1 s
    if not (level > -60).any():
        return None
    end = int(np.nonzero(short > np.median(level[level > -60]) - _AUDIBLE_DB)[0][-1]) + 1
    # Back from the end for as long as the last 2 s kept getting quieter; a
    # quiet passage that holds its level stops it.
    fade = min(end, n - 1)
    while fade > max(20, end - _FADE_MAX_SEC * 10) and level[fade - 20] - level[fade] >= 1.5:
        fade -= 1
    length = len(y) / sr
    if length - end / 10 < 0.3 and level[fade] - level[-1] < 6:
        return length, length, length
    return fade / 10, end / 10, length


def last_shot_end(music_path: Path, duration: float, card: float,
                  beat_times: list[float], ffmpeg: str = "ffmpeg") -> float:
    """Where in the track the last shot ends: at the start of the fade, on a beat
    when one is near, with the end card over before the music is. card: length of
    the end card, 0 without cards."""
    measured = measure_music_end(music_path, ffmpeg)
    if measured is None:
        print(f"  Music end: could not be measured, using the file length {duration:.1f}s", flush=True)
        return duration - card
    fade, audible, length = measured
    if audible >= length:
        fade = audible = duration
        end = duration - card
    else:
        audible = min(audible, duration)
        end = latest = audible - card
        if card > 0:
            end = min(fade, latest)
            near = [b for b in beat_times if abs(b - end) <= 1.0 and b <= latest]
            end = min(near, key=lambda b: abs(b - end), default=end)
    print(f"  Music end: file {duration:.1f}s  fade from {fade:.1f}s  "
          f"audible to {audible:.1f}s  last shot to {end:.1f}s", flush=True)
    return end


from cameras import CAMERA_360, film_roles, recordings
from picture import camera_looks, picture_info, shot_vf
from media_probe import (exact_frames, snap_frames, title_card_sec,
                         load_motion_cache, motion_cache_lookup)


def _probe_clip_duration(clip_path: Path, ffprobe: str) -> float:
    """Clip duration in seconds, 0.0 when it cannot be read."""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(clip_path)],
            capture_output=True, text=True, timeout=5
        )
        return float(r.stdout.strip())
    except Exception:
        return 0.0



from scene_id import is_photo, source_of as _clip_source


def _parse_cam_pattern(pattern: str, cameras: list[str]) -> list[str] | None:
    """
    Parse a camera pattern string like "aabaab" into a list of camera names.
    Letters mapped in order of first appearance to cameras list (as provided — respects cam_a/cam_b order).
    e.g. pattern="aabaab", cameras=["helmet","back"] → ["helmet","helmet","back","helmet","helmet","back"]
         (a=helmet=cam_a, b=back=cam_b)
    Returns None if pattern is empty or fewer than 2 cameras available.
    """
    pattern = pattern.strip().lower()
    if not pattern or len(cameras) < 2:
        return None
    # Build letter→camera mapping: first unique letter = cameras[0], second = cameras[1], etc.
    letter_order: list[str] = []
    for ch in pattern:
        if ch not in letter_order:
            letter_order.append(ch)
    letter_to_cam = {letter_order[i]: cameras[i]
                     for i in range(min(len(letter_order), len(cameras)))}
    resolved = [letter_to_cam.get(ch) for ch in pattern]
    if any(r is None for r in resolved):
        return None
    return resolved  # type: ignore[return-value]


# ── Rendering ────────────────────────────────────────────────────────────────

def _picture_start(clip_path: str) -> float:
    """Seconds from the start of a file to its first frame; sound may start earlier."""
    r = subprocess.run(
        ["ffprobe", "-v", "quiet", "-select_streams", "v:0", "-show_entries",
         "stream=start_time:format=start_time", "-of", "json", clip_path],
        capture_output=True, text=True)
    try:
        d = _json.loads(r.stdout)
        return max(0.0, float(d["streams"][0]["start_time"]) - float(d["format"]["start_time"]))
    except (ValueError, LookupError):
        return 0.0


def render(edit: list[dict], music_path: Path, music_ss: float,
           output: Path, ffmpeg: str, nvenc: bool = True,
           resolution: str = "1920:1080", framerate: str = "60",
           color_correct: str = "",
           cam_crop: dict | None = None, looks: dict | None = None) -> None:
    """
    Trim each clip to its slot duration, concat, overlay music.
    Uses NVENC if available (detected by nvenc flag).
    resolution: e.g. "3840:2160" — all clips are scaled to this.
    looks: {camera: look} of picture.camera_looks(); color_correct: the sliders, on top.
    """
    enc_v = (
        ["-c:v", "h264_nvenc", "-rc", "constqp", "-qp", "18", "-preset", "p4",
         "-profile:v", "high", "-pix_fmt", "yuv420p", "-bf", "0"]
        if nvenc else
        ["-c:v", "libx264", "-crf", "18", "-preset", "fast", "-pix_fmt", "yuv420p", "-bf", "0"]
    )

    w, h = map(int, resolution.split(":"))
    crops = cam_crop or {}

    def _build_vf(entry: dict, frames: int) -> str:
        """Filter chain of one shot."""
        exact = exact_frames(framerate, frames)
        if entry.get("type") == "photo":
            return shot_vf(entry["path"], w, h, exact=exact)
        camera = entry.get("camera", "")
        crop = crops.get(camera)
        if not crop and camera in ("", "unknown") and len(crops) == 1:
            crop = next(iter(crops.values()))
        return shot_vf(entry["clip_path"], w, h, look=(looks or {}).get(camera), crop=bool(crop),
                       sliders=color_correct, exact=exact)

    with tempfile.TemporaryDirectory() as _tmp:
        tmp = Path(_tmp)

        _fps_int = int(framerate) if framerate else 60

        _frames = snap_frames([_e["duration"] for _e in edit], _fps_int)

        # Parallel encode slots — NVENC session cap ~3-5; shorts may hold 1-3 slots concurrently
        trim_workers = 2 if nvenc else _WORKERS
        total_clips = len(edit)
        import queue as _trim_q, threading as _thr
        _slot_pool = _trim_q.Queue()
        for _s in range(trim_workers):
            _slot_pool.put(_s)
        _done_lock = _thr.Lock()
        _done_count = [0]

        def _trim_one(args):
            i, entry = args
            out = tmp / f"s{i:04d}.mp4"
            n_frames = _frames[i]
            dur = n_frames / _fps_int
            # Uncompressed and cut to the sample: AAC per shot is longer than the
            # picture, and joined shots would overlap.
            wav = out.with_suffix(".wav")
            samples = round(dur * 48000)
            sound = ["-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(wav)]
            silence = [ffmpeg, "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                       "-af", f"atrim=end_sample={samples}", *sound]

            # Photo slot: still image → video with fade in/out
            if entry.get("type") == "photo":
                fade_dur = min(0.4, dur * 0.2)
                _photo_vf = (f"{_build_vf(entry, n_frames)},"
                             f"fade=t=in:st=0:d={fade_dur},"
                             f"fade=t=out:st={dur - fade_dur:.3f}:d={fade_dur}")
                cmd = [
                    ffmpeg, "-y",
                    "-i", entry["path"],       # one frame, held by exact_frames()
                    "-vf", _photo_vf,
                    *enc_v,
                    "-map", "0:v",
                    "-map_metadata", "-1",
                    str(out)
                ]
                subprocess.run(silence, capture_output=True)
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0 or not out.exists():
                    print(f"  WARN: photo encode failed for {entry['path']}\n{r.stderr}", flush=True)
                    return (i, None, 0.0)
                return (i, out, dur)

            ss = max(float(entry["clip_ss"]), _picture_start(entry["clip_path"]))
            source = ["-ss", f"{ss:.4f}", "-t", str(dur + 0.1), "-i", entry["clip_path"]]
            # Sound that starts and stops at full level clicks at the cut.
            r = subprocess.run([
                ffmpeg, "-y", *source, "-map", "0:a:0",
                "-af", (f"aresample=48000:first_pts=0,apad=whole_len={samples},atrim=end_sample={samples},"
                        f"afade=t=in:d=0.01,afade=t=out:st={max(0.0, dur - 0.01):.3f}:d=0.01"),
                *sound], capture_output=True)
            if r.returncode != 0:
                subprocess.run(silence, capture_output=True)

            cmd = [
                ffmpeg, "-y", *source, "-map", "0:v:0",
                *enc_v, "-vf", _build_vf(entry, n_frames),
                "-map_metadata", "-1",
                str(out)
            ]
            slot = _slot_pool.get()
            try:
                print(f"WORKER_START {slot} {i + 1}/{total_clips}", flush=True)
                cmd_p = cmd[:-1] + ["-progress", "pipe:1", "-loglevel", "error", cmd[-1]]
                proc = subprocess.Popen(cmd_p, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
                # Drain stderr concurrently in a background thread — reading
                # stdout to EOF before touching stderr (the old code) risks a
                # real deadlock if ffmpeg fills the stderr OS pipe buffer
                # while blocked on a full stdout buffer too (2026-10-06 audit).
                _stderr_lines: list[str] = []
                def _drain_stderr(_p=proc, _buf=_stderr_lines):
                    try:
                        for _line in _p.stderr:
                            _buf.append(_line)
                    except Exception:
                        pass
                _stderr_thread = _thr.Thread(target=_drain_stderr, daemon=True)
                _stderr_thread.start()
                last_pct = -1
                try:
                    for _pl in proc.stdout:
                        _pl = _pl.strip()
                        if _pl.startswith("frame="):
                            try:
                                frame = int(_pl.split("=")[1].strip())
                                pct = min(99, round(frame / n_frames * 100))
                                if pct != last_pct:
                                    last_pct = pct
                                    print(f"WORKER_PROGRESS {slot} {pct} {i + 1}/{total_clips}",
                                          flush=True)
                            except ValueError:
                                pass
                    proc.wait()
                finally:
                    _stderr_thread.join(timeout=5)
                _stderr = "".join(_stderr_lines)
                print(f"WORKER_DONE {slot}", flush=True)
                if proc.returncode != 0 or not out.exists():
                    print(f"  WARN: trim failed for {entry['scene']}\n{_stderr}", flush=True)
                    return (i, None, 0.0)
                with _done_lock:
                    _done_count[0] += 1
                    _dc = _done_count[0]
                print(f"  [{_dc}/{total_clips}] Clip encoding", flush=True)
                return (i, out, dur)
            finally:
                _slot_pool.put(slot)

        results = {}
        with ThreadPoolExecutor(max_workers=trim_workers) as pool:
            for i, out, actual_dur in pool.map(_trim_one, list(enumerate(edit))):
                results[i] = (out, actual_dur)

        trimmed: list[tuple[Path, float]] = []
        for i in range(len(edit)):
            out, actual_dur = results.get(i, (None, 0.0))
            if out:
                trimmed.append((out, actual_dur))
            else:
                print(f"  WARN: trim failed for {edit[i].get('scene', edit[i].get('path', '?'))}")

        if not trimmed:
            raise RuntimeError("All clip trims failed")

        print(f"{_ts()}  Trimmed {len(trimmed)}/{len(edit)} clips")

        join = [ffmpeg, "-y"]
        for suffix in (".mp4", ".wav"):
            clist = tmp / f"list{suffix}.txt"
            clist.write_text("\n".join(
                f"file '{p.with_suffix(suffix)}'\nduration {_dur:.6f}" for p, _dur in trimmed))
            join += ["-f", "concat", "-safe", "0", "-i", str(clist)]
        join += ["-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k"]
        vid = tmp / "vid.mp4"
        _cr = subprocess.run(
            [*join, "-c:v", "copy", str(vid)],
            capture_output=True, text=True
        )
        if _cr.returncode != 0:
            print(f"  WARN: concat copy failed (rc={_cr.returncode}), retrying with re-encode\n{_cr.stderr[-2000:]}", flush=True)
            _cr2 = subprocess.run(
                [*join, "-c:v", "libx264", "-preset", "fast", "-crf", "18", str(vid)],
                capture_output=True, text=True
            )
            if _cr2.returncode != 0:
                raise RuntimeError(f"concat failed (rc={_cr2.returncode}):\n{_cr2.stderr[-2000:]}")

        # Probe actual duration
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(vid)],
            capture_output=True, text=True
        )
        video_dur = float(r.stdout.strip()) if r.stdout.strip() else sum(e["duration"] for e in edit)

        # Output the concatenated video as is (now contains audio)
        shutil.move(str(vid), str(output))

    print(f"{_ts()}  → {output.name}  ({video_dur:.1f}s  {len(trimmed)} shots)")


def _set_music_starts(edit: list[dict]) -> None:
    """Clips play back to back, so each one starts where the previous ends."""
    t = 0.0
    for slot in edit:
        slot["music_start"] = round(t, 3)
        t += float(slot.get("duration", 0))


def main_session(starts: dict[str, float], duration_of, max_gap: float = 86400.0) -> set[str]:
    """Sources recorded together: split where the gap between recordings exceeds
    max_gap and keep the group with the most files (tie: the most footage)."""
    groups: list[list[str]] = []
    for name in sorted(starts, key=starts.get):
        if groups and starts[name] - starts[groups[-1][-1]] <= max_gap:
            groups[-1].append(name)
        else:
            groups.append([name])
    if not groups:
        return set()
    size = max(map(len, groups))
    top = [g for g in groups if len(g) == size]
    return set(top[0] if len(top) == 1 else
               max(top, key=lambda g: sum(duration_of(n) for n in g)))

# ── Entry point ───────────────────────────────────────────────────────────────

def ways_of_360(edit: list[dict]) -> str:
    """How many shots look which way, '' when no 360 clip knows its view."""
    ways = [e["clip"].get("way_360") for e in edit if e.get("camera") == CAMERA_360]
    return ", ".join(f"{n} {way or 'of no known view'}" for way, n in Counter(ways).most_common()) if any(ways) else ""


def _close_with(ride: dict, there: list[dict], points: list, loud, downbeats: list[float], min_shot: float, longest: tuple,
                pattern: list | None, photo: dict | None, starred: set[str], worst_share: float, film_sec: float) -> tuple[list[dict], int, dict]:
    """
    The slots that close a film with the ride up to a summit, see gravel.tell(): as many shots
    as make it best, a photo of the summit before the last one. Returns (slots with "clip" or
    "photo", which letter of the pattern the first one takes, ride); without slots the ride
    says why.
    """
    window = functools.cache(lambda i, dur: edit_plan.best_window(there[i], dur, worst_share))
    at = {id(c): i for i, c in enumerate(there)}
    letters = pattern or [None]
    best: tuple[tuple, list, int] = ((-1, 0.0), [], 0)
    for n in range(gravel.SHOTS[0], gravel.SHOTS[1] + 1):
        for phase in range(len(letters)):
            turns = [(phase + i) % len(letters) for i in range(n)]
            limits = [longest[k] for k in turns]
            if photo:
                limits.insert(n - 1, max(edit_plan.PHOTO_SEC[2], min_shot + 1))
            slots = edit_plan.closing_schedule(points, loud, downbeats, min_shot, tuple(limits), gravel.FILM_SHARE * film_sec)
            if not slots:
                continue
            slots = [{**s, "story": True} for s in slots]
            filmed = [s for i, s in enumerate(slots) if not (photo and i == n - 1)]
            shots = gravel.tell(ride, there, [s["duration"] for s in filmed], [letters[k] for k in turns],
                                lambda c, dur: window(at[id(c)], dur), starred)
            worth = (sum(s["clip"]["scene"] in starred for s in shots),
                     float(np.mean([s["quality"] for s in shots])) + gravel.SHOT_MORE * n) if shots else (-1, 0.0)
            if worth > best[0]:
                for slot, shot in zip(filmed, shots):
                    slot |= shot
                if photo:
                    slots[n - 1]["photo"] = photo
                best = (worth, slots, phase)
    if best[1]:
        return best[1], best[2], ride
    begun = datetime.fromtimestamp(ride["start"])
    return [], 0, {"why": f"the one from {begun:%H:%M} has too few clips to tell it ({len(there)} there)"}


def assemble(
    work_dir:       Path,
    music_path:     Path,
    output:         Path | None    = None,
    ffmpeg:         str            = "ffmpeg",
    ffprobe:        str            = "ffprobe",
    nvenc:          bool           = True,
    dry_run:        bool           = False,
    use_saved_sequence: bool       = False,
) -> Path:
    import configparser as _cp_mod
    _cp = _cp_mod.ConfigParser()
    _cp.read([
        str(Path(__file__).parent.parent / "config.ini"),
        str(work_dir / "config.ini"),
        str(Path(__file__).parent.parent / "webapp" / "config.ini"),
    ])
    # Auto-detect resolution from first clip in autocut/ — avoids unnecessary upscaling
    # when source footage is 1080p. Config override still works when set explicitly.
    _resolution_cfg = _cp.get("video", "resolution", fallback="")
    if _resolution_cfg:
        _resolution = _resolution_cfg
    else:
        _autocut_dir_probe = work_dir / "_autoframe" / "autocut"
        _resolution = "1920:1080"  # safe default
        _probe_clip = next(iter(sorted(_autocut_dir_probe.glob("*.mp4"))), None) if _autocut_dir_probe.exists() else None
        if _probe_clip:
            try:
                import subprocess as _sp2
                _pr = _sp2.run([ffprobe, "-v", "quiet", "-show_entries", "stream=width,height",
                                "-of", "csv=p=0", str(_probe_clip)],
                               capture_output=True, text=True, timeout=5)
                _dims = [l for l in _pr.stdout.strip().splitlines() if l.strip()]
                if _dims:
                    _w, _h = _dims[0].split(",")[:2]
                    _resolution = f"{_w.strip()}:{_h.strip()}"
            except Exception:
                pass
    _framerate   = _cp.get("video",        "framerate",   fallback="60")
    _cam_pattern        = _cp.get("music_driven", "cam_pattern",         fallback="")
    # Per-camera 4:3→16:9 center-crop map.
    _cam_crop_16x9: dict = {}
    if _cp.has_section("cam_crop_16x9"):
        _cam_crop_16x9 = {k: v.strip() in ("1", "true", "yes")
                          for k, v in _cp.items("cam_crop_16x9") if v.strip()}
    # Per-project color correction (applied during per-clip re-encode).
    # Built from [color_correct] sliders (brightness/gamma/contrast/saturation/temperature),
    # with legacy vf_chain= still honoured as a manual override.
    from color_correct import chain_from_cp as _cc_chain
    _color_correct   = _cc_chain(_cp)
    _looks = camera_looks(work_dir, lambda line: print(line, flush=True))
    # Camera order from config: cam_a = 'a', cam_b = 'b' in pattern.
    # Falls back to alphabetical if not configured.
    _cam_a = _cp.get("job", "cam_a", fallback="")
    _cam_b = _cp.get("job", "cam_b", fallback="")
    _cameras_raw = _cp.get("job", "cameras", fallback="")
    _cam_order: list[str] = []
    if _cameras_raw:
        _cam_order = [c.strip() for c in _cameras_raw.split(",") if c.strip()]
    elif _cam_a:
        _cam_order = [c for c in [_cam_a, _cam_b] if c]

    auto_dir    = work_dir / "_autoframe"
    autocut_dir = auto_dir / "autocut"

    # ── Saved-sequence path: skip analyse/match, render the manual timeline ──
    # Used when the UI persists user-edited timeline (drag/drop/photos) and the
    # webapp wants the final render to honour that exact ordering.
    if use_saved_sequence:
        seq_path = auto_dir / "preview_sequence.json"
        if not seq_path.exists():
            raise FileNotFoundError(f"--use-saved-sequence: {seq_path} missing")
        seq_data = _json.loads(seq_path.read_text())
        edit = seq_data.get("sequence", [])
        if not edit:
            raise RuntimeError("--use-saved-sequence: empty sequence")

        # Drop photo slots the UI saved without a source path — the renderer
        # cannot encode them and would KeyError mid-render.
        _valid = [s for s in edit
                  if not (s.get("type") == "photo" and not s.get("path"))]
        if len(_valid) < len(edit):
            print(f"  WARN: dropped {len(edit) - len(_valid)} photo slot(s) "
                  f"without 'path'", flush=True)
            edit = _valid
        if not edit:
            raise RuntimeError("--use-saved-sequence: no renderable slots")

        # Drag-drop in the UI does not refresh per-slot music_start. Reset them
        # cumulatively from 0 so audio aligns with the rendered video.
        # The beat-aligned track offset is kept separately in music_ss.
        _set_music_starts(edit)
        music_ss = float(seq_data.get("music_ss") or 0.0)

        # Cap the sequence at the same point of the track as the dry-run does.
        _music_dur = _probe_clip_duration(music_path, ffprobe)
        if _music_dur > 0:
            _card_dur_cfg = title_card_sec(_cp)
            # Beats are known only to the dry-run, so it leaves the one it chose.
            _built = seq_data.get("last_shot") or {}
            _beat = [float(_built["end"])] if _built.get("music") == str(music_path) else []
            _end = last_shot_end(music_path, _music_dur, _card_dur_cfg, _beat, ffmpeg)
            _cap_dur = _end - music_ss - _card_dur_cfg
            _total = sum(float(s.get("duration", 0)) for s in edit)
            if _total - _cap_dur < 0.1:      # slots are saved rounded to 0.01 s
                _cap_dur = max(_cap_dur, _total)
            _accum = 0.0
            _capped = []
            for slot in edit:
                d = float(slot.get("duration", 0))
                if _accum + d > _cap_dur:
                    _last = _cap_dur - _accum
                    if _last > 0.5:
                        _capped.append({**slot, "duration": round(_last, 3)})
                    break
                _capped.append(slot)
                _accum += d
            # Slot-count comparison missed the case where only the LAST slot
            # was shortened ([6s,6s] with a 10s cap stayed [6s,6s] — audit
            # #13); compare total duration instead.
            _cap_total = sum(float(s.get("duration", 0)) for s in _capped)
            _orig_total = sum(float(s.get("duration", 0)) for s in edit)
            if _cap_total < _orig_total - 1e-6:
                print(f"  Capped sequence {len(edit)} → {len(_capped)} slots "
                      f"({_cap_total:.1f}s clips + {_card_dur_cfg*2:.0f}s cards "
                      f"of {_music_dur:.1f}s music)", flush=True)
                edit = _capped

        print(f"  Saved sequence: {len(edit)} slots — bypassing analyse/match", flush=True)
        if output is None:
            output = auto_dir / "highlight_music_driven.mp4"
        render(edit, music_path, music_ss, output, ffmpeg=ffmpeg, nvenc=nvenc,
               resolution=_resolution, framerate=_framerate,
               color_correct=_color_correct, cam_crop=_cam_crop_16x9, looks=_looks)
        _music_vol = _cp.getfloat("music", "music_volume", fallback=0.7)
        (auto_dir / "music_info.json").write_text(
            _json.dumps({"music_path": str(music_path), "music_ss": music_ss, "music_vol": _music_vol})
        )
        return output

    # Multicam: use all-cam scores when available
    allcam_csv = auto_dir / "scene_scores_allcam.csv"
    scores_csv = allcam_csv if allcam_csv.exists() else auto_dir / "scene_scores.csv"

    if not scores_csv.exists():
        raise FileNotFoundError("scene_scores.csv not found — run Analyze first")

    # Load manual overrides from gallery UI
    # States: "include" = force-include, "ban" = hard-exclude (never, not even fallback),
    #         "exclude" treated as "ban" for backwards compatibility
    _overrides_path = auto_dir / "manual_overrides.json"
    _manual_banned: set[str] = set()   # never use, hard exclude
    _manual_included: set[str] = set() # force include regardless of threshold
    if _overrides_path.exists():
        try:
            _ov = _json.loads(_overrides_path.read_text())
            _manual_banned   = {k for k, v in _ov.items() if v in ("ban", "ban-new", "exclude")}
            _manual_included = {k for k, v in _ov.items() if v == "include"}
            if _manual_banned:
                print(f"  Banned: {len(_manual_banned)} scene(s) — hard excluded from pool")
        except Exception:
            pass

    # Precompute source→camera and source→absolute epoch (used for exclusion propagation
    # and back-cam filtering below). Done once here, reused in stem_to_time later.
    _interval_s  = float(_cp.get("clip_scan", "interval_sec", fallback="3.0"))
    _clip_dur_s  = float(_cp.get("clip_scan", "clip_dur_sec", fallback="10.0"))
    _src_cam_off: dict[str, float] = {}
    if _cp.has_section("cam_offsets"):
        for _ko, _vo in _cp.items("cam_offsets"):
            try: _src_cam_off[_ko] = float(_vo)
            except ValueError: pass
    _src_cam_map: dict[str, str] = {}
    _cam_src_path = auto_dir / "camera_sources.csv"
    _sources = recordings(work_dir)
    if _cam_src_path.exists():
        with open(_cam_src_path) as _csf:
            for _csr in csv.DictReader(_csf):
                if "source" in _csr and "camera" in _csr:
                    _src_cam_map[_csr["source"]] = _csr["camera"]
    else:
        _src_cam_map = {stem: f.parent.name for stem, f in _sources.items()
                        if f.parent != work_dir}
    from gps_index import recording_times
    _src_epoch = recording_times(work_dir, _src_cam_map, _src_cam_off, ffprobe)

    # Load per-clip offsets from CSV (offset_sec = actual start within source file).
    # Produced by clip_scan.py; absent in older CSVs → fallback to clip_N * interval (buggy).
    _clip_offset: dict[str, float] = {}
    with open(scores_csv) as _foff:
        for _roff in csv.DictReader(_foff):
            _os = _roff.get("offset_sec", "")
            if _os:
                try: _clip_offset[_roff["scene"]] = float(_os)
                except ValueError: pass

    # Per-clip durations: 360 clips (and any future producer) may differ from
    # the global [clip_scan] clip_dur_sec — a fixed range length mis-sizes
    # sync-ban windows and source_start/source_end.
    _dur_map: dict[str, float] = {}
    _dcp = auto_dir / "duration_cache.json"
    if _dcp.exists():
        try:
            for _dk, _dv in _json.loads(_dcp.read_text()).items():
                _dur_map[_dk.removesuffix(".mp4")] = float(_dv)
        except Exception:
            pass

    import re as _re3
    def _clip_range(scene_key: str):
        src = _clip_source(scene_key)
        epoch = _src_epoch.get(src)
        if epoch is None: return None
        if scene_key in _clip_offset:
            t0 = epoch + _clip_offset[scene_key]
        else:
            # Fallback for CSVs without offset_sec (pre-fix analyze)
            m = _re3.search(r'-clip-(\d+)$', scene_key)
            if not m: return None
            t0 = epoch + int(m.group(1)) * _interval_s
        return (t0, t0 + _dur_map.get(scene_key, _clip_dur_s))

    # Propagate bans to other cameras: banned cam-A clip → ban all cam-B clips
    # overlapping the same absolute time window.
    if _manual_banned and _src_epoch:
        _ban_ranges = [r for s in _manual_banned if (r := _clip_range(s))]
        if _ban_ranges:
            _sync_banned: set[str] = set()
            with open(scores_csv) as _f4:
                for _r4 in csv.DictReader(_f4):
                    _sc4 = _r4.get("scene", "")
                    if _sc4 in _manual_banned or _sc4 in _manual_included: continue
                    _rng4 = _clip_range(_sc4)
                    if not _rng4: continue
                    for (ban_s, ban_e) in _ban_ranges:
                        if _rng4[0] < ban_e and _rng4[1] > ban_s:
                            _sync_banned.add(_sc4)
                            break
            if _sync_banned:
                print(f"  Sync-banned: {len(_sync_banned)} scene(s) from other cameras "
                      f"in banned time windows")
                _manual_banned.update(_sync_banned)

    def _cpfloat(key: str, default: float) -> float:
        v = _cp.get("music_driven", key, fallback="").strip()
        return float(v) if v else float(default)

    # Phone clips get places of their own, unless the phone is the only camera.
    _phones = {c.strip().lower() for c in
               _cp.get("music_driven", "phone_cameras", fallback="phone").split(",") if c.strip()}
    _phones = {c for c in set(_src_cam_map.values()) if c.lower() in _phones}
    if _phones >= set(_src_cam_map.values()):
        _phones = set()
    # 360 footage counts as the second camera: pattern, runs and limits go by role
    _roles = film_roles(_cam_order + sorted(set(_src_cam_map.values()) - set(_cam_order)), _phones)
    _own_cp = _cp_mod.ConfigParser()
    _own_cp.read(str(work_dir / "config.ini"))
    _chronology = edit_plan.follows_the_day(_own_cp, _cp)
    print(f"  Chronology: {'on' if _chronology else 'off, shots go where they suit the music best'}")

    _weights = {k: _cpfloat(k, v) for k, v in edit_plan.WEIGHTS.items()}
    _min_shot = _cpfloat("min_shot_sec", 3.0)
    _BRIGHTNESS_BAN = _cpfloat("brightness_ban", 25.0)
    _min_clip = _cpfloat("min_clip_score", float("-inf"))

    # Clips that may play: bans, darkness and the score floor set by hand are decided here.
    clips: list[dict] = []
    _dark_excluded = _low_excluded = 0
    _why: dict[str, str] = {s: "no usable entry in the scores CSV" for s in _manual_included - _manual_banned}
    _mcache = load_motion_cache(auto_dir / "motion_cache.json")
    _fcache: dict = {}
    try:
        _fcache = _json.loads((auto_dir / "frame_scores.json").read_text())["clips"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    _frames: dict[str, dict] = {}

    def _num(row: dict, key: str) -> float:
        try:
            return float(row.get(key) or "nan")
        except ValueError:
            return float("nan")

    with open(scores_csv) as f:
        for row in csv.DictReader(f):
            scene, score = row.get("scene", ""), _num(row, "score")
            if not scene or score != score or scene in _manual_banned or is_photo(scene):
                continue
            _forced = scene in _manual_included
            _cam = _src_cam_map.get(_clip_source(scene), "unknown")
            if not _forced:
                if _num(row, "avg_brightness") < _BRIGHTNESS_BAN:
                    _dark_excluded += 1
                    continue
                # The prompts describe riding: their score says nothing about a phone clip.
                if _cam not in _phones and score < _min_clip:
                    _low_excluded += 1
                    continue
            path = autocut_dir / f"{scene}.mp4"
            if not path.exists():
                _why[scene] = "clip file missing"
                continue
            measured = motion_cache_lookup(_fcache, scene, path)
            if measured and measured.get("t"):
                _frames[scene] = measured
            motion = motion_cache_lookup(_mcache, scene, path)
            dur = (measured or {}).get("dur") or _dur_map.get(scene) or _probe_clip_duration(path, ffprobe)
            if dur < _min_shot:
                _why[scene] = f"shorter than the shortest shot ({dur:.1f}s < {_min_shot:g}s)"
                continue
            _rng = _clip_range(scene)
            clips.append({
                "scene": scene, "score": score, "path": path, "duration": dur, "camera": _cam, "role": _roles.get(_cam, _cam), "way_360": row.get("view") or "",
                "source": _clip_source(scene), "aesthetic": _num(row, "aesthetic_score"),
                "motion_peak": motion["peak"] if motion else dur / 2,
                "motion_level": motion["lvl"] if motion else float("nan"),
                "action_score": _num(row, "action_score"), "scenic_score": _num(row, "scenic_score"),
                "gps_speed": _num(row, "gps_speed_max"), "gps_turn": _num(row, "gps_turn_max"),
                "time": _rng[0] if _rng else None, "end": _rng[0] + dur if _rng else None})
    if _dark_excluded:
        print(f"  Brightness filter: excluded {_dark_excluded} dark scenes (< {_BRIGHTNESS_BAN})")
    if _low_excluded:
        print(f"  Score filter: excluded {_low_excluded} scene(s) below min_clip_score = {_min_clip:g}")
    for _scene in sorted(_manual_included - {c["scene"] for c in clips}):
        if _scene in _why:
            print(f"  ! Include skipped: {_scene} — {_why[_scene]}")
    if not clips:
        raise RuntimeError("No usable clips — run Analyze, or loosen bans and filters")

    # Recordings from another time stay in the pool, but outside the chronology.
    _in_chron = main_session(
        {n: t for n, t in _src_epoch.items() if n in _sources},
        lambda n: _probe_clip_duration(_sources[n], ffprobe))
    for _n in sorted(set(_src_epoch) - _in_chron, key=_src_epoch.get):
        print(f"  ! Outside the chronology: {_sources[_n].name} "
              f"({datetime.fromtimestamp(_src_epoch[_n]):%Y-%m-%d %H:%M}) — "
              f"more than 24h from the other recordings")
    for c in clips:
        if c["source"] not in _in_chron:
            c["time"] = c["end"] = None

    # The ride up to a summit; clips cut only for it play nowhere else, unless starred
    _ride = (gravel.ride_of(gravel.read(auto_dir), _src_epoch)
             if _cp.getboolean("music_driven", "climb_story", fallback=True) else {"why": "climb_story is off"})
    _extra = [c for c in clips if gravel.is_extra(c["scene"]) and c["scene"] not in _manual_included]
    clips = [c for c in clips if not any(c is x for x in _extra)]
    if not clips:
        raise RuntimeError("No usable clips — run Analyze, or loosen bans and filters")

    # The events of the day; clips that would not be here without one play only for it
    _day = day_events.for_film(auto_dir) if _cp.getboolean("events", "enabled", fallback=True) else []
    day_events.link(_day, [*clips, *_extra], _clip_offset)
    _of_event = {s for e in _day for s in e["shown_by"]}
    _spare = [c for c in _extra if c["scene"] in _of_event]

    # How good and what kind each clip is
    _by_frame = frame_store.load(auto_dir)
    _taste_share = min(1.0, max(0.0, _cpfloat("taste_share", 0.5)))
    _taste, _why_not = taste_model.in_use(frame_store.backbone(auto_dir))
    if _taste and not _taste_share:
        _taste, _why_not = None, "taste_share = 0"

    def _liking(scene: str, rated: dict | None, motion: float | None) -> dict[str, np.ndarray]:
        emb = _by_frame.get(scene)
        if not _taste or not rated or emb is None or len(emb) != len(rated["t"]):
            return {}
        return {scene: taste_model.rate_with(_taste, {**rated, "emb": emb, "motion": motion})}

    _liked: dict[str, np.ndarray] = {}
    for c in [*clips, *_extra]:
        _liked |= _liking(c["scene"], _frames.get(c["scene"]), c["motion_level"])
    if _taste and not _liked:
        _taste, _why_not = None, "no clip has frame embeddings, run Analyze"
    print(f"  Taste: used, share {_taste_share:.0%}, {sum(c['scene'] in _liked for c in clips)} of {len(clips)} clips rated" if _taste
          else f"  Taste: not used — {_why_not}")
    # Static clips: >1.0 = absolute frame difference, up to 1.0 = relative.
    # Clips without a measurement are never treated as static.
    _min_motion = _cpfloat("min_motion_score", 5.0)

    def _rate(group: list[dict]) -> tuple[dict, int]:
        """What sets the clips of a group apart from each other; (values of the taste model, clips without frame scores)."""
        liked: dict[str, np.ndarray] = {}
        if _liked:
            liked = {c["scene"]: _liked[c["scene"]] for c in group if c["scene"] in _liked}
            for n, r in _fcache.items():
                if is_photo(n):
                    liked |= _liking(n, r, None)
            ends = np.cumsum([len(v) for v in liked.values()])[:-1]
            liked = dict(zip(liked, np.split(edit_plan._scale(np.concatenate(list(liked.values()))), ends)))
        unscored = edit_plan.rate_frames(group, _frames, _phones, _weights["aesthetic_share"], liked, _taste_share)
        speed = edit_plan._scale(np.array([c["gps_speed"] for c in group]))
        turn = edit_plan._scale(np.array([c["gps_turn"] for c in group]))
        for key, src in (("action_n", "action_score"), ("scenic_n", "scenic_score"), ("motion_n", "motion_level")):
            for c, v in zip(group, edit_plan._scale(np.array([c[src] for c in group]))):
                c[key] = v
        for c, sp, tu in zip(group, speed, turn):
            c["gps_n"] = 0.7 * sp + 0.3 * tu
            c["static"] = c["motion_n" if _min_motion <= 1.0 else "motion_level"] < _min_motion
        return liked, unscored

    if _extra:
        _rate([*clips, *_extra])
    _liked, _unscored = _rate(clips)       # the others are rated as if there were no extra ones
    if _unscored:
        print(f"  ! {_unscored} of {len(clips)} clips have one score for the whole clip — "
              f"run Analyze to rate them along their length")
    _gps_weight = float(_cp.get("scene_selection", "gps_weight", fallback="0.0") or "0.0")

    print(f"\n[music-driven] {len(clips)} clips  music={music_path.name}  "
          f"scores={scores_csv.name}  res={_resolution}@{_framerate}fps")

    # 1. The music: where the film starts and ends in it
    music_info = analyze_music(music_path)
    beat_times, downbeat_times = music_info["beat_times"], music_info["downbeat_times"]
    _card_dur = title_card_sec(_cp)
    # [title card][shot 1][shot 2]… — the music plays from music_ss, so the first
    # shot starts at music_ss + card, which has to be a beat.
    _first_beat = beat_times[0]
    _start = min(beat_times, key=lambda b: abs(b - _first_beat - _card_dur))
    music_ss = max(0.0, _start - _card_dur)
    _start = music_ss + _card_dur
    _last_shot = last_shot_end(music_path, music_info["duration"], _card_dur, beat_times, ffmpeg)
    _film_sec = _last_shot - _start
    if _film_sec < _min_shot:
        raise RuntimeError(f"The track is too short for a film ({_film_sec:.1f}s left for shots)")

    _rough = lambda c: edit_plan.best_window(c, _min_shot, _weights["worst_frame_share"])[0]
    clips.sort(key=lambda c: (c["scene"] not in _manual_included, -_rough(c), c["scene"]))
    _needed = int(_film_sec / (_min_shot + 1) * 1.5) + 5       # never leave fewer clips than the film takes

    # What is far worse than the rest of the day
    _weak = [c for c in edit_plan.weakest([c for c in clips if c["camera"] not in _phones], _rough)
             if c["scene"] not in _manual_included]
    _weak = sorted(_weak, key=_rough)[:max(0, len(clips) - _needed)]
    _spare += [c for c in _weak if c["scene"] in _of_event]
    if _weak:
        _n = Counter(" ".join(filter(None, edit_plan.eye(c))) for c in _weak)
        clips = [c for c in clips if not any(c is x for x in _weak)]
        print("  Weakest left out, far below the rest of their camera: " + ", ".join(f"{k} {v}" for k, v in sorted(_n.items())))

    # Peaks of one source often show the same stretch of road: keep the best of
    # each group of near-duplicates (cosine similarity within a source).
    # dedup_similarity: numeric = explicit; "auto"/empty = derive per pool, because
    # cosine ranges differ per embedding model; 0 = off.
    try:
        _npz = np.load(str(auto_dir / "scene_embeddings.npz"))
        _emb_map = dict(zip(_npz["names"].tolist(), _npz["embeddings"]))
        # 360 clips are not in that file: their frames, if the same model saw them
        if "model" in _npz.files and frame_store.backbone(auto_dir) == f"{_npz['model']}|{_npz['pretrained']}":
            _emb_map = {n: np.mean(v.astype(np.float32), 0) for n, v in _by_frame.items()} | _emb_map
    except (OSError, ValueError, KeyError) as _de:
        print(f"  Embeddings not loaded, similar shots are not told apart: {_de}")
        _emb_map = {}
    for c in [*clips, *_extra, *_spare]:
        _e = _emb_map.get(c["scene"])
        _norm = float(np.linalg.norm(_e)) if _e is not None else 0.0
        c["emb"] = _e / _norm if np.isfinite(_norm) and _norm > 1e-6 else None
    _on_climb = [c for c in [*clips, *_extra] if "why" not in _ride and c["camera"] not in _phones
                 and not day_events.is_cut(c["scene"])]
    _dedup_raw = _cp.get("music_driven", "dedup_similarity", fallback="auto").strip().lower()
    try:
        _dedup_thr = float(_dedup_raw)
    except ValueError:
        _by_src: dict[str, list[dict]] = {}
        for c in sorted(clips, key=lambda c: c["scene"]):
            if c["emb"] is not None:
                _by_src.setdefault(c["source"], []).append(c)
        _sims = [float(np.dot(a["emb"], b["emb"])) for g in _by_src.values() for a, b in zip(g, g[1:61])]
        _dedup_thr = float(np.clip(np.quantile(_sims, 0.90), 0.88, 0.985)) if len(_sims) >= 20 else 0.93
    if _dedup_thr > 0:
        _kept: list[dict] = []
        _twins: list[dict] = []
        _kept_emb: dict[str, list] = {}
        for c in clips:
            seen = _kept_emb.setdefault(c["source"], [])
            if (c["emb"] is not None and c["scene"] not in _manual_included
                    and any(float(np.dot(c["emb"], p)) > _dedup_thr for p in seen)):
                _twins.append(c)
                continue
            if c["emb"] is not None:
                seen.append(c["emb"])
            _kept.append(c)
        _short = max(0, _needed - len(_kept))
        clips = _kept + _twins[:_short]
        _spare += [c for c in _twins[_short:] if c["scene"] in _of_event]
        if len(_twins) > _short:
            print(f"  Dedup: {len(_twins) - _short} near-duplicate clip(s) removed "
                  f"(cos>{_dedup_thr:.2f} within source)")

    for c in _spare:
        c["only_event"] = True
    clips += _spare

    # 2. The opening, then photos, phone clips and includes too short for an ordinary shot
    _loud = edit_plan.Loudness(beat_times, music_info["section_energy"], music_info["segments"])
    _points = edit_plan.cut_points(beat_times, _start, _last_shot)
    _riding = [c for c in clips if c["camera"] not in _phones]
    _part_of_day = edit_plan.day_position([c["time"] for c in _riding])

    def _where(t: float) -> float:
        return _body + _part_of_day(t) * (_body_end - _body)

    _photo_paths: list[str] = []
    try:
        _photo_paths = [p for p in _json.loads(
            (auto_dir / "photo_selection.json").read_text()).get("photos", []) if Path(p).exists()]
    except FileNotFoundError:
        pass
    except Exception as _pe:
        print(f"  Photos: failed to load selection — {_pe}", flush=True)
    from media_probe import photo_epoch
    _photos = []
    for p in _photo_paths:
        _w, _h, _ = picture_info(p)
        _rated = motion_cache_lookup(_fcache, f"{Path(p).stem}-photo-001", Path(p))
        _photos.append({"name": Path(p).name, "scene": f"{Path(p).stem}-photo-001", "path": p, "time": photo_epoch(Path(p)), "upright": _h > _w,
                        "aes": _rated["aes"][0] if _rated else float("nan")})
    _by_file: dict[str, bool] = {}      # clips of one recording share the shape
    for c in clips:
        if c["source"] not in _by_file:
            _w, _h, _ = picture_info(str(c["path"]), ffprobe)
            _by_file[c["source"]] = _h > _w
        c["upright"] = _by_file[c["source"]]

    # Where each of them was taken and what it shows
    from gps_index import build_gps_index, position_at
    _pos_at = position_at(build_gps_index(work_dir, ffprobe=ffprobe, read_new=False, log=lambda line: None))
    _seen_in = {k: np.mean(v.astype(np.float32), 0) for k, v in _by_frame.items()}
    if not _seen_in:
        print("  ! No frame embeddings — run Analyze; places are told apart by one frame per clip")
    for c in clips:
        c["look"] = _seen_in.get(c["scene"]) if _seen_in else c["emb"]
        c["pos"] = _pos_at(c["time"] + c["duration"] / 2) if c["time"] is not None else None
    for p in _photos:
        p["camera"], p["pos"] = None, _pos_at(p["time"])
        p["look"] = _seen_in.get(f"{Path(p['path']).stem}-photo-001")
    edit_plan.set_views([*clips, *_photos], _phones)
    _uniform = edit_plan.uniform_cameras(clips, _phones)
    _all_photos = list(_photos)

    def _photos_there(shots: list[dict]) -> np.ndarray:
        """How many photos are from the place of each shot."""
        return edit_plan.same_place([*shots, *_all_photos], _phones)[:len(shots), len(shots):].sum(1)

    for c, n in zip(clips, _photos_there(clips)):
        c["crowded"] = n >= edit_plan.PLACE_SHOTS

    if _liked:
        edit_plan.rate_opening(clips, _photos, _liked, _taste_share)

    _ride_roles = [r for r in dict.fromkeys(_roles[c] for c in _roles if c not in _phones)
                   if any(c["role"] == r for c in clips)]
    _pattern = _parse_cam_pattern(_cam_pattern, list(dict.fromkeys(_roles.values())))
    if _pattern:
        # A letter that stands for the phone or an empty camera leaves the choice open.
        _pattern = [c if c in _ride_roles else None for c in _pattern]
        print(f"  Camera pattern: '{_cam_pattern}' → {_pattern[:8]}")
        # Its shortest period: "ababab" asks for the same turns as "ab"
        _pattern = next(_pattern[:k] for k in range(1, len(_pattern) + 1)
                        if all(c == _pattern[i % k] for i, c in enumerate(_pattern)))

    # The ride up to a summit closes the film; what is recorded there plays nowhere else
    _length = lambda pool: float(np.percentile([c["duration"] for c in pool], 40))
    _longest = tuple(_length([c for c in _riding if c["role"] == x] or _riding or clips) for x in _pattern or [None])
    _summit_photos = [p for p in _photos if "why" not in _ride and p["time"] is not None
                      and _ride["stop"] <= p["time"] <= _ride["go"]]
    _story, _phase, _summit_photo = [], 0, None
    if "why" not in _ride:
        _summit_photo = max(_summit_photos, default=None,
                            key=lambda p: (not p["upright"], np.nan_to_num(p.get("open", p["aes"]), nan=-1.0)))
        _story, _phase, _ride = _close_with(_ride, gravel.climb_of(_ride, _on_climb), _points, _loud, downbeat_times, _min_shot, _longest,
                                     _pattern, _summit_photo, _manual_included, _weights["worst_frame_share"], _film_sec)
    if _story and sum(gravel.leaves(_ride, c) for c in _riding) < (_story[0]["start"] - _start) / (_min_shot + 1):
        _story, _ride = [], {"why": "without its clips there would be too few for the rest of the film"}
    _body_end = _story[0]["start"] if _story else _last_shot
    if _story:
        for s in _story:
            if "clip" in s:
                s["clip"]["reserved"] = True
        for c in clips:
            c["on_climb"] = not gravel.leaves(_ride, c)
            if c["on_climb"] and c["scene"] not in _manual_included:
                c["reserved"] = True
        _photos = [p for p in _photos if gravel.leaves(_ride, p) and p is not _summit_photo]

    # Its slots are those of the whole film cut in one go, before anything has a place
    # and none is longer than most clips of the camera whose turn it is
    _first = edit_plan.build_schedule(_points, _loud, downbeat_times, _min_shot, (min(_longest),))
    _first = _first[:min(edit_plan.OPENING_SHOTS, max(1, len(_first) // 4))]
    _for_opening = [c for c in clips if not c.get("only_event")]
    _for_opening = [c for c in _for_opening if not _story or not (
        gravel.shows_summit(_ride, c) or any(gravel.one_moment(c, s["clip"]) for s in _story if "clip" in s))]
    _opening = edit_plan.choose_opening([s["duration"] for s in _first], _for_opening, _photos, _phones,
                                        _manual_included, _weights["worst_frame_share"], _pattern)
    _first = _first[:len(_opening)]
    for s, o in zip(_first, _opening):
        s["opening"] = o
        if "clip" in o:
            o["clip"]["reserved"] = True
    _body = _first[-1]["end"] if _first else _start
    _seen = [o["clip" if "clip" in o else "photo"] for o in _opening]
    _photos = [p for p in _photos if not any(p is x for x in _seen)]

    events: list[dict] = []
    _lo, _ideal, _hi = edit_plan.PHOTO_SEC
    for i, p in enumerate(_photos):
        t = p["time"]
        part = (_body_end - _body) / len(_photos)
        events.append({"kind": "photo", **p, "photo": p, "calm": 1.0,
                       "want": _where(t) if t else _body + (i + 0.5) * part,
                       "radius": 15.0 if t else part / 2,
                       "lo": _min_shot, "ideal": max(_ideal, _min_shot), "hi": max(_hi, _min_shot + 1)})

    def _own_place(c: dict, kind: str) -> dict:
        return {"kind": kind, "name": c["scene"], "clip": c, "time": c["time"], "calm": 0.1,
                "score": _rough(c), "radius": 10.0,
                "want": _where(c["time"]) if c["time"] else (_body + _body_end) / 2,
                "lo": _min_shot, "ideal": min(_min_shot + 1, c["duration"]),
                "hi": min(_min_shot + 2, c["duration"])}

    _taken = [c for c in _seen if c.get("camera") in _phones]
    _on_phone = []
    # An event that only the phone saw gets its best clip of it
    _must = set(_manual_included)
    for e in _day:
        seen_by = [c for c in clips if c["scene"] in e["shown_by"] and (not c.get("reserved") or any(c is x for x in _seen))]
        if seen_by and not e["photos"] and all(c["camera"] in _phones for c in seen_by) and not any(c is x for c in seen_by for x in _seen):
            _must.add(max(seen_by, key=lambda c: (e["shown_by"][c["scene"]]["shows"], _rough(c)))["scene"])
    for c in clips:                     # best first, includes before the others
        if c.get("reserved"):
            continue
        _forced = c["scene"] in _must
        if c.get("only_event") and c["camera"] in _phones and not _forced:
            continue
        if c["camera"] in _phones or (_forced and c["duration"] < _min_shot + (0.5 if _pattern else 2.5)):
            c["reserved"] = True
            if _forced:
                events.append(_own_place(c, "include"))
            if c["camera"] in _phones and (_forced or _rough(c) > 0):   # blurred ones only fill the quota
                (_taken if _forced else _on_phone).append(c)
    # Photos and what is in the film anyway come first in every place
    _given = [*_all_photos, *(x for x in _seen if x["camera"]),
              *(e["clip"] for e in events if e["kind"] == "include")]
    _full = edit_plan.same_place([*_on_phone, *_given], _phones)[:len(_on_phone), len(_on_phone):]
    _on_phone = [c for c, n in zip(_on_phone, _full.sum(1)) if n < edit_plan.PLACE_SHOTS]
    events += [_own_place(c, "phone") for c in
               edit_plan.pick_phone_clips(_on_phone, _taken, round(_film_sec / 35))]
    # One moment shown twice the same way: only the prettier one
    _by_look = "open_t" if _liked else "aes_t"

    def _to_compare(x: dict, keep: bool) -> dict:
        return {**x, "of": x, "keep": keep, "pretty": x.get("open", x["aes"]) if x["camera"] is None else
                edit_plan.best_window(x, _min_shot, _weights["worst_frame_share"], _by_look)[0]}

    _twins_out = edit_plan.drop_twins(
        [_to_compare(e.get("clip") or e["photo"], e["kind"] == "include") for e in events]
        + [_to_compare(x, True) for x in _seen if x["camera"] is None or x["camera"] in _phones])
    _dropped = [a["of"] for a, _ in _twins_out]
    events = [e for e in events if not any((e.get("clip") or e["photo"]) is x for x in _dropped)]
    _name_of = lambda x: x.get("name") or x["scene"]
    _twin_log = [f"  Left out: {_name_of(a)} ({datetime.fromtimestamp(a['time']):%H:%M}) shows nearly the same as "
                 f"{_name_of(b)}, which looks better" for a, b in _twins_out]
    # Before the story there has to be room to end on the right camera of the pattern
    _event_end = _body_end - (2 * _min_shot + 1 if _story else 0)
    if not _chronology:
        # Any place will do: spread them out, a calm passage decides the rest
        random.Random(0).shuffle(events)
        _part = (_body_end - _body) / max(len(events), 1)
        for i, e in enumerate(events):
            e |= {"want": _body + (i + 0.5) * _part, "radius": _part, "calm": 1.0}
        _shown = edit_plan.same_place([e.get("clip") or e["photo"] for e in events] + _seen, _phones)
        edit_plan.spread_places(events, _shown[:len(events), :len(events)],
                                *edit_plan.event_range(_start, _event_end, _min_shot, _body),
                                {i: _first[int(np.flatnonzero(row)[-1])]["start"]
                                 for i, row in enumerate(_shown[:len(events), len(events):]) if row.any()})
    events, _event_log = edit_plan.place_events(events, [t for t, _ in _points if t <= _event_end + 1e-6], _loud, _min_shot, _body)
    _event_log = _twin_log + _event_log

    # 3. Everything between them is cut into shots
    slots: list[dict] = list(_first)
    _letter = lambda c: c["camera"] is not None and c["role"] in _pattern      # takes a turn in the pattern
    _turn = sum(_letter(x) for x in _seen) if _pattern else 0
    _at = _body
    for ev in [*events, {"start": _body_end, "end": None}]:
        _between = edit_plan.build_schedule([p for p in _points if _at - 1e-6 <= p[0] <= ev["start"] + 1e-6],
                                            _loud, downbeat_times, _min_shot, _longest, _turn,
                                            _phase if _story and ev["end"] is None else None)
        slots += _between
        _turn += len(_between)
        if ev["end"] is not None:
            _turn += bool(_pattern and "clip" in ev and _letter(ev["clip"]))
            slots.append({**edit_plan._slot(ev["start"], ev["end"], _loud), "event": ev})
            _at = ev["end"]
    slots += _story

    def _ordinary() -> int:
        return sum(not {"event", "opening", "story"} & s.keys() for s in slots)

    _free = _ordinary()
    _moments: dict[str, float] = {}
    _missed: dict[str, str] = {}
    if _day:
        _shown = _seen + [e.get("clip") or e["photo"] for e in events]
        _per_role = {r: -(-_free * _pattern.count(r) // len(_pattern)) if _pattern and None not in _pattern else _free for r in _ride_roles}
        _starred = sum(c["scene"] in _manual_included and not c.get("reserved") for c in clips)
        _moments, _missed = day_events.reserve(
            _day, [c for c in clips if not c.get("reserved") and c["camera"] not in _phones],
            {x.get("path") if x["camera"] is None else x["scene"] for x in _shown},
            min(int(len(slots) * day_events.FILM_SHARE), _free - _starred), _per_role, _rough,
            lambda c, chosen: edit_plan.same_place([c, *_shown, *chosen], _phones)[0].sum() >= edit_plan.PLACE_SHOTS)
        clips = [c for c in clips if not c.get("only_event") or c["scene"] in _moments or c.get("reserved")]
    _usable = [c for c in clips if not c.get("reserved")]
    _low_pool = None
    _opened = sum("clip" in o for o in _opening)
    _avail = sum(not c["static"] for c in _usable) + _opened
    if _avail < 2 * (_free + _opened):
        _low_pool = {"clips": _avail, "slots": _free + _opened}
        print(f"  ! Little to choose from: {_avail} clips for {_free + _opened} slots "
              f"({_avail / (_free + _opened):.1f} per slot). Lower Min gap in Analyze to get more")
    if len(_usable) < _free:
        print(f"  ⚠ Only {len(_usable)} unique clips for {_free} slots — film shortened (no reuse)")
        while _ordinary() > len(_usable):
            slots.pop(len(slots) - 1 - len(_story))
        if not slots:
            raise RuntimeError("No clips left for ordinary shots")
    _inc = [c for c in _usable if c["scene"] in _manual_included]
    _free = _ordinary()
    for c in _inc[_free:]:
        print(f"  ! Include skipped: {c['scene']} — more includes than slots "
              f"({len(_inc)} > {_free}), lower quality")
        clips = [x for x in clips if x is not c]
    _durs = [s["duration"] for s in slots]
    _on_bar = sum(any(abs(s["start"] - d) < 0.08 for d in downbeat_times) for s in slots)
    print(f"  Schedule: {len(slots)} slots  min={min(_durs):.1f}s  avg={np.mean(_durs):.1f}s  "
          f"max={max(_durs):.1f}s  " + "  ".join(
              f"{lv}={sum(s['level'] == lv for s in slots)}" for lv in ("loud", "mid", "calm"))
          + f"  on the bar: {_on_bar}")

    # 4. One plan for the whole film
    pool = clips + [s["clip"] for s in _story if "clip" in s and not any(s["clip"] is c for c in clips)]
    for s in slots:
        own = s.get("event") or s.get("opening") or s.get("story") and s
        if own and "clip" in own:
            s["fixed"] = next(i for i, c in enumerate(pool) if c is own["clip"])
        elif own:
            ph = own.get("photo") or own
            s["fixed"] = len(pool)
            pool.append({"scene": ph["name"], "camera": None, "source": ph["name"], "duration": 1e9,
                         "time": ph["time"], "end": ph["time"], "reserved": True, "emb": None,
                         "path": ph["path"], "pos": ph["pos"], "view": ph["view"]})
    # adjacent_time_gap_sec: "auto"/empty = longer than the usual distance between
    # recordings, or neighbours would just walk through the chapters of one.
    try:
        _adjacent_gap = float(_cp.get("music_driven", "adjacent_time_gap_sec", fallback="auto"))
    except ValueError:
        _file_starts = sorted(_src_epoch[n] for n in _in_chron)
        _gaps = [b - a for a, b in zip(_file_starts, _file_starts[1:]) if b - a > 1.0]
        _adjacent_gap = float(np.clip(np.median(_gaps) * 1.2, 120, 900)) if len(_gaps) >= 3 else 180.0
    _departures: list[dict] = []
    # The 360 scan makes its clips in this proportion, the film shows them in it too
    _views = insta360_scan.settings(_cp)["clips"] if any(c.get("way_360") for c in pool) else None
    _same = edit_plan.same_place(pool, _phones)
    _told = [s["fixed"] for s in _story]
    _same[_told] = _same[:, _told] = False      # the story stays in one place on purpose
    plan = edit_plan.plan_film(
        slots, pool, _weights, included=_manual_included | _moments.keys(),
        max_cam_run=int(_cpfloat("max_consecutive_cam", 2)), cam_pattern=_pattern,
        same_moment_sec=_cpfloat("temporal_exclusion_sec", 15), neighbour_gap_sec=_adjacent_gap,
        gps_weight=_gps_weight, n_open=len(_first), n_close=len(_story),
        same=_same, uniform=_uniform,
        chronology=_chronology, departures=_departures, views=_views)

    _t_known = [c["time"] for c in clips if c["time"] is not None]
    _t_lo, _t_span = (min(_t_known), max(_t_known) - min(_t_known)) if _t_known else (0, 0)
    edit: list[dict] = []
    for i, (s, k) in enumerate(zip(slots, plan)):
        c = pool[k]
        entry = {"duration": s["duration"], "energy": s["energy"], "level": s["level"], "clip": c,
                 "shot_at": c["time"], "opening": "opening" in s, "story": "story" in s}
        if c["camera"] is None:
            edit.append({**entry, "type": "photo", "path": c["path"],
                         "clip_score": 1.0, "scene": f"photo_{i}"})
            continue
        q, ss = edit_plan.best_window(c, s["duration"], _weights["worst_frame_share"])
        if "opening" in s:
            ss = s["opening"]["clip_ss"]
            q = edit_plan.window_value(c["q_t"], c["q"], ss, s["duration"], _weights["worst_frame_share"])
        elif "story" in s:
            q, ss = s["quality"], s["clip_ss"]
        elif c["scene"] in _moments:
            q, ss = edit_plan.window_with(c, s["duration"], _weights["worst_frame_share"], _moments[c["scene"]])
        edit.append({**entry, "scene": c["scene"], "clip_path": str(c["path"]),
                     "duration": min(s["duration"], c["duration"]),
                     "clip_ss": ss, "clip_score": round(c["score"], 4), "quality": round(q, 3),
                     "camera": c["camera"],
                     "shot_at": c["time"] + ss if c["time"] is not None else None,
                     "clip_time_norm": ((c["time"] - _t_lo) / _t_span
                                        if c["time"] is not None and _t_span > 1 else None)})
    _set_music_starts(edit)

    # 5. What came out
    _cams: dict[str, int] = {}
    for e in edit:
        _cams[e.get("camera") or "photo"] = _cams.get(e.get("camera") or "photo", 0) + 1
    print(f"{_ts()}  Planned: {len(edit)} slots  {sum(e['duration'] for e in edit):.1f}s  "
          + "  ".join(f"{k}={v}" for k, v in sorted(_cams.items())))
    print("  Quality (0-1): " + "  ".join(f"{k}={v:.2f}" for k, v in edit_plan.summary(edit).items()))
    print("  Opening: " + "  ".join(
        f"{o['place']} ({o['cam'] or 'photo'}, {"taste + " if _liked else ""}aesthetics {o['value']:.2f}{', wide' if o['wide'] else ''})"
        for o in _opening))
    _clock = [f"{datetime.fromtimestamp(e['shot_at']):%H:%M}" if e["shot_at"] else "--:--" for e in edit]
    for i in range(0, len(edit), 10):
        print("  " + ("Shot at: " if i == 0 else "         ") + "  ".join(
            f"{t} {(e.get('camera') or 'photo')[:6]}" for t, e in zip(_clock[i:i + 10], edit[i:i + 10])))
    _same = edit_plan.same_place([e["clip"] for e in edit if not e["story"]], _phones)
    _again = [" + ".join(f"{_clock[j]} {edit[j].get('camera') or 'photo'} (at {edit[j]['music_start']:.0f}s)"
                         for j in [i, *np.flatnonzero(_same[i]).tolist()])
              for i in range(len(_same)) if _same[i].any() and np.flatnonzero(_same[i])[0] > i]
    print(f"  Places shown more than once: {len(_again)}" + "".join(f"\n    {a}" for a in _again))
    for _cam in sorted(_uniform):
        _n = sum(n for c, n in _cams.items() if _roles.get(c) == _cam)
        print(f"  {_cam}: all shots look alike, {_n} of {len(edit)} in the film "
              f"({_n / len(edit):.0%}, "
              + ("set by the pattern)" if _pattern else f"limit {edit_plan._UNIFORM_SHARE:.0%})"))
    _b = _roles.get(CAMERA_360)
    if _b and _b != CAMERA_360:
        print(f"  Second camera: {_cams.get(_b, 0)} shots from {_b}, {_cams.get(CAMERA_360, 0)} from {CAMERA_360}")
    if _ways := ways_of_360(edit):
        print(f"  360 shots: {_ways}" + (" (aim: " + ", ".join(f"{k} {v}" for k, v in _views.items() if v) + ")" if _views else ""))
    if _pattern:
        print(f"  Pattern '{_cam_pattern}': " + (f"{len(_departures)} departure(s)" if _departures else "kept in every shot"))
        for d in _departures:
            e = edit[d["slot"]]
            print(f"    at {e['music_start']:.0f}s (shot at {_clock[d['slot']]}) {e['camera']} instead of {d['want']}: {d['why']}")
    _hm = lambda t: f"{datetime.fromtimestamp(t):%H:%M}"
    print("  Gravel climb: " + (f"{_hm(_ride['start'])}-{_hm(_ride['end'])}, {sum('clip' in s for s in _story)} shots close the film, "
                                f"summit at {_hm(_ride['stop'])}" if _story else f"none, {_ride['why']}"))
    _in_film = []
    if _day:
        print("  Events of the day, the most important first:")
    for e in _day:
        shows = {*e["shown_by"], *(p["path"] for p in e["photos"])}
        plays = [x for x in edit if x["story"] and e.get("climb") or (x.get("path") if x.get("type") == "photo" else x["scene"]) in shows]
        why = "" if plays else "story" if e.get("climb") else _missed.get(e["id"], "plan")
        _in_film.append({"id": e["id"], "why": why, "shows": sorted(shows | {x["scene"] for x in plays if "clip_path" in x})})
        print(f"    {day_events.label(e)}: " + (", ".join(f"{x['music_start']:.0f}s" for x in plays)
                                               or f"not in the film, {day_events.WHY[why]}"))
    if _photo_paths:
        print(f"  Photos: {_cams.get('photo', 0)} of {len(_photo_paths)} placed: " + ", ".join(
            f"{e['music_start']:.0f}s" for e in edit if e.get("type") == "photo"), flush=True)
    for _line in _event_log:
        print(_line, flush=True)

    # 5a. Dry-run: write sequence JSON and exit without encoding
    if dry_run:
        seq = []
        for _ei, e in enumerate(edit):
            if e.get("type") == "photo":
                seq.append({
                    "type":       "photo",
                    # scene is required downstream (render error paths, UI keys)
                    "scene":      e.get("scene") or f"photo_{_ei}",
                    "path":       e["path"],
                    "duration":   round(e["duration"], 2),
                    "music_start": round(e["music_start"], 2),
                    "frame_path": e["path"],
                    "frame_url":  "/" + Path(e["path"]).relative_to("/").as_posix(),
                    "shot_at":    e["shot_at"],
                })
                continue
            scene = e["scene"]
            frame_path = None
            for suffix in ("_f0.jpg", "_f1.jpg", ".jpg"):
                fp = auto_dir / "frames" / (scene + suffix)
                if fp.exists():
                    frame_path = str(fp)
                    break
            seq.append({
                "scene":      scene,
                "duration":   round(e["duration"], 2),
                "energy":     round(e["energy"], 3),
                "clip_score": e.get("clip_score", 0),
                "clip_ss":    round(e.get("clip_ss", 0), 3),
                "clip_path":  e.get("clip_path", ""),
                "camera":     e.get("camera", ""),
                "clip_time_norm": e.get("clip_time_norm"),
                "quality":    e["quality"],
                "level":      e["level"],
                "shot_at":    e["shot_at"],
                "music_start": round(e["music_start"], 2),
                "frame_path": frame_path,
            })
        out_json = auto_dir / "preview_sequence.json"
        out_json.write_text(_json.dumps(
            {"sequence": seq, "music": str(music_path),
             "music_ss": round(music_ss, 3),
             "chronology": _chronology,
             "last_shot": {"music": str(music_path), "end": round(_last_shot, 3)},
             **({"low_pool": _low_pool} if _low_pool else {}),
             **({"events": _in_film} if _day else {})}, indent=2))
        print(f"Dry-run complete → {len(seq)} slots → {out_json}")
        return out_json

    # 5b. Render
    if output is None:
        output = auto_dir / "highlight_music_driven.mp4"

    render(edit, music_path, music_ss, output, ffmpeg=ffmpeg, nvenc=nvenc,
           resolution=_resolution, framerate=_framerate,
           color_correct=_color_correct, cam_crop=_cam_crop_16x9, looks=_looks)

    # Write music info so apply_postprocess() can mix music over the final video
    # (after intro/outro are added), ensuring the fade covers the outro too.
    _music_vol = _cp.getfloat("music", "music_volume", fallback=0.7)
    (auto_dir / "music_info.json").write_text(
        _json.dumps({"music_path": str(music_path), "music_ss": music_ss, "music_vol": _music_vol})
    )

    return output


def _pick_music_from_dir(music_dir: Path) -> Path | None:
    """Pick a random MP3/M4A from a directory (mirrors make_shorts logic)."""
    exts = {".mp3", ".m4a", ".ogg", ".flac", ".wav"}
    tracks = [p for p in sorted(music_dir.rglob("*")) if p.suffix.lower() in exts]
    if not tracks:
        return None
    return random.choice(tracks)


if __name__ == "__main__":
    import argparse, configparser, sys as _sys

    ap = argparse.ArgumentParser(description="Music-driven highlight assembler")
    ap.add_argument("work_dir")
    ap.add_argument("--music",       default="", help="Path to music file")
    ap.add_argument("--music-dir",   default="", help="Directory to auto-pick music from")
    ap.add_argument("--output",      default="")
    # Still sent by a webapp that has not been restarted since it was dropped.
    ap.add_argument("--top-percent", help=argparse.SUPPRESS)
    ap.add_argument("--dry-run", action="store_true",
                    help="Run scene selection only, write preview_sequence.json, skip encoding")
    ap.add_argument("--use-saved-sequence", action="store_true",
                    help="Skip analyse/match — render exact slots from preview_sequence.json")
    args = ap.parse_args()

    # Read ffmpeg/ffprobe from global config.ini
    cfg = configparser.ConfigParser()
    cfg.read(Path(__file__).parent.parent / "config.ini")
    _ffmpeg  = cfg.get("paths", "ffmpeg",  fallback="ffmpeg")
    _ffprobe = cfg.get("paths", "ffprobe", fallback="ffprobe")

    # Resolve music file
    if args.music:
        _music = Path(args.music)
    elif args.music_dir:
        _music = _pick_music_from_dir(Path(args.music_dir))
        if not _music:
            _sys.exit(f"ERROR: no music files found in {args.music_dir}")
    else:
        # Fall back to global config [music] dir
        _mdir = cfg.get("music", "dir", fallback="")
        _music = _pick_music_from_dir(Path(_mdir)) if _mdir else None
        if not _music:
            _sys.exit("ERROR: no music file — use --music or --music-dir")

    # Detect NVENC — a real encode, not just `-encoders` listing the codec
    # name (2026-10-06: a broken driver left it listed while every actual
    # encode failed with cuInit CUDA_ERROR_UNKNOWN).
    from media_probe import probe_nvenc
    _nvenc, _nvenc_err = probe_nvenc(_ffmpeg)
    if not _nvenc and _nvenc_err:
        print(f"NVENC probe failed, using libx264: {_nvenc_err}", flush=True)

    out = assemble(
        Path(args.work_dir),
        _music,
        Path(args.output) if args.output else None,
        ffmpeg=_ffmpeg,
        ffprobe=_ffprobe,
        nvenc=_nvenc,
        dry_run=args.dry_run,
        use_saved_sequence=args.use_saved_sequence,
    )
    print(f"\nDone → {out}")
