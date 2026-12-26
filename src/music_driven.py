#!/usr/bin/env python3
"""
music_driven.py — Music-to-Motion Alignment highlight assembler.

Instead of selecting scenes and dropping music on top, this module:
  1. Analyses the music track → beats + energy envelope
  2. Builds a cut schedule: high-energy sections → fast cuts, low → slow
  3. Computes motion profiles for top CLIP-scored clips (OpenCV frame diff)
  4. Matches clips to slots: high-energy slot → high CLIP + high motion clip
  5. Aligns each clip's motion peak to the beat hit (Motion Anchor)
  6. Renders directly — chronological order ignored

Inputs:
  _autoframe/autocut/*.mp4     — clips from clip_scan
  _autoframe/scene_scores.csv  — CLIP scores
  <music_file>                 — track to drive the edit

Output:
  _autoframe/highlight_music_driven.mp4
"""
from __future__ import annotations

import csv
from datetime import datetime
import json as _json
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

_WORKERS = min(os.cpu_count() or 4, 12)

def _ts() -> str:
    return datetime.now().strftime("[%H:%M:%S]")


# ── Music analysis ────────────────────────────────────────────────────────────

def _get_vocals_demucs(music_path: Path, sr: int) -> "np.ndarray | None":
    """
    Separate vocals via Meta Demucs (htdemucs) Python API.
    Uses soundfile for output (avoids torchaudio.save → torchcodec dependency).
    Returns mono waveform at `sr` Hz, or None if Demucs unavailable/fails.
    Cache: .vocals_{stem}.wav next to the music file.
    """
    cache = music_path.parent / f".vocals_{music_path.stem}.wav"
    if cache.exists():
        try:
            import soundfile as _sf
            y_voc, _vsr = _sf.read(str(cache), always_2d=False)
            return y_voc if _vsr == sr else None
        except Exception:
            pass

    try:
        import torch
        import soundfile as _sf
        import librosa as _lib
        from demucs.pretrained import get_model as _get_model
        from demucs.apply import apply_model as _apply_model
    except ImportError:
        return None

    try:
        # Redirect model cache to writable /data/.cache/torch
        _cache_root = Path(os.environ.get("DATA_DIR", "/data")) / ".cache"
        _cache_root.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("TORCH_HOME", str(_cache_root / "torch"))

        # Decode music → stereo 44100 Hz WAV via ffmpeg (avoids torchaudio.load)
        _tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        _tmp.close()
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(music_path),
                 "-ar", "44100", "-ac", "2", _tmp.name],
                check=True,
            )
            wav_np, wav_sr = _sf.read(_tmp.name, always_2d=True)  # [samples, channels]
        finally:
            Path(_tmp.name).unlink(missing_ok=True)

        # [batch=1, channels, samples]
        wav_t = torch.tensor(wav_np.T, dtype=torch.float32).unsqueeze(0)

        from device_policy import select_torch_device
        _device = select_torch_device("Demucs")
        model = _get_model("htdemucs")
        model.to(_device).eval()

        # Resample to model's native sr if needed
        if wav_sr != model.samplerate:
            import torchaudio as _ta
            wav_t = _ta.functional.resample(wav_t, wav_sr, model.samplerate)

        with torch.no_grad():
            sources = _apply_model(model, wav_t.to(_device), overlap=0.25, shifts=0)

        vocals_idx = model.sources.index("vocals")
        vocals_mono = sources[0, vocals_idx].mean(0).cpu().numpy()  # [samples]

        # Resample to analysis sr and save
        vocals_rs = _lib.resample(vocals_mono, orig_sr=model.samplerate, target_sr=sr)
        _sf.write(str(cache), vocals_rs, sr)
        del model, sources, wav_t
        return vocals_rs

    except Exception as _e:
        print(f"  [Demucs] failed: {_e}")
        return None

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
    Returns: duration, tempo, beat_times[], beat_energy[] (normalised 0-1).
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

    # PLP (Predominant Local Pulse) — rhythmic intensity per beat.
    pulse = librosa.beat.plp(onset_envelope=onset_env, sr=sr, hop_length=hop)
    pulse_times = librosa.times_like(pulse, sr=sr, hop_length=hop)

    beat_energy = np.interp(beat_times, pulse_times, pulse)
    e_min, e_max = beat_energy.min(), beat_energy.max()
    if e_max > e_min:
        beat_energy = (beat_energy - e_min) / (e_max - e_min)
    else:
        beat_energy = np.ones(len(beat_times)) * 0.5

    # Onset strength on percussive and harmonic/vocal components.
    # Percussion (kick/snare): HPSS isolation is sufficient and fast.
    # Vocals (melodic attacks, "the best"): Demucs separation preferred — 10-30 ms
    # accuracy vs HPSS 20-60 ms. Falls back to HPSS harmonic if Demucs unavailable.
    try:
        y_harm, y_perc = librosa.effects.hpss(y, margin=4.0)
        onset_env_perc = librosa.onset.onset_strength(y=y_perc, sr=sr, hop_length=hop)
        onset_env_harm = librosa.onset.onset_strength(y=y_harm, sr=sr, hop_length=hop)
        _y_voc = _get_vocals_demucs(music_path, sr)
        if _y_voc is not None:
            onset_env_harm = librosa.onset.onset_strength(y=_y_voc, sr=sr, hop_length=hop)
            print("  [Demucs] vocal onset active")
    except Exception:
        onset_env_perc = onset_env
        onset_env_harm = onset_env
    onset_times = librosa.times_like(onset_env_perc, sr=sr, hop_length=hop)
    onset_at_beats = np.interp(beat_times, onset_times, onset_env_perc)
    o_min, o_max = onset_at_beats.min(), onset_at_beats.max()
    onset_at_beats = (onset_at_beats - o_min) / (o_max - o_min) if o_max > o_min else np.ones(len(beat_times)) * 0.5

    harm_at_beats = np.interp(beat_times, onset_times, onset_env_harm)
    h_min, h_max = harm_at_beats.min(), harm_at_beats.max()
    harm_at_beats = (harm_at_beats - h_min) / (h_max - h_min) if h_max > h_min else np.ones(len(beat_times)) * 0.5

    # Section-level energy: RMS smoothed over ~4s windows.
    # This captures intro/verse/chorus/outro dynamics rather than per-beat pulse.
    # Used in auto mode to vary shot duration by musical section, not individual beats.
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

    # Normalize raw percussive envelope for peak detection (stored for build_schedule_peaks)
    oep_max = onset_env_perc.max()
    onset_env_perc_norm = (onset_env_perc / oep_max).tolist() if oep_max > 0 else onset_env_perc.tolist()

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
        "beat_energy":      beat_energy.tolist(),
        "onset_energy":     onset_at_beats.tolist(),
        "harm_energy":      harm_at_beats.tolist(),
        "section_energy":   section_energy.tolist(),
        "onset_env_perc":   onset_env_perc_norm,
        "segments":         segments,
        "sr":               sr,
        "hop":              hop,
    }


# ── Cut schedule ──────────────────────────────────────────────────────────────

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
                  beat_times: list[float], ffmpeg: str = "ffmpeg") -> tuple[float, bool]:
    """Where in the track the last shot ends: at the start of the fade, on a beat
    when one is near, with the end card over before the music is. card: length of
    the end card, 0 without cards. Second value: False when that is simply the
    end of the file."""
    measured = measure_music_end(music_path, ffmpeg)
    if measured is None:
        print(f"  Music end: could not be measured, using the file length {duration:.1f}s", flush=True)
        return duration - card, False
    fade, audible, length = measured
    if audible >= length:
        fade = audible = duration
        end, moved = duration - card, False
    else:
        audible, moved = min(audible, duration), True
        end = latest = audible - card
        if card > 0:
            end = min(fade, latest)
            near = [b for b in beat_times if abs(b - end) <= 1.0 and b <= latest]
            end = min(near, key=lambda b: abs(b - end), default=end)
    print(f"  Music end: file {duration:.1f}s  fade from {fade:.1f}s  "
          f"audible to {audible:.1f}s  last shot to {end:.1f}s", flush=True)
    return end, moved


def _fit_schedule(schedule: list[dict], end: float, exact: bool) -> list[dict]:
    """Cut the schedule at end, or fill the rest with calm slots. exact: the last
    slot reaches end even when the rest is too short for a slot of its own."""
    schedule = [s for s in schedule if s["start"] < end]
    if schedule and schedule[-1]["end"] > end:
        schedule[-1] = {**schedule[-1], "end": end, "duration": end - schedule[-1]["start"]}
        if exact and len(schedule) > 1 and schedule[-1]["duration"] < 0.4:
            schedule.pop()
    gap = end - schedule[-1]["end"]
    if gap > 1.5:
        t = schedule[-1]["end"]
        while t < end - 1.0:
            dur = min(4.0, end - t)
            schedule.append({"start": t, "end": t + dur, "duration": dur,
                             "energy": 0.2, "n_beats": 4})
            t += dur
        print(f"  Tail fill: +{gap:.1f}s  schedule now {len(schedule)} slots")
    if exact:
        schedule[-1] = {**schedule[-1], "end": end, "duration": end - schedule[-1]["start"]}
    return schedule


_PER_BEAT_KEYS = ("beat_times", "beat_energy", "section_energy",
                  "onset_energy", "harm_energy")


def _drop_beats(beats: dict, idx: int) -> dict:
    """Drop the first idx beats from every per-beat array together."""
    return {k: v[idx:] if v else v for k, v in beats.items()}


def _build_schedule_peaks(
    onset_env_perc: list[float],
    beat_times: list[float],
    section_energy: list[float] | None,
    min_shot_sec: float,
    max_shot_sec: float,
    sr: int,
    hop: int,
) -> list[dict]:
    """
    Peak-based auto schedule: cut points driven by percussive onset peaks
    (HPSS-isolated), not a beat grid. Catches sparse "dum dum" events at exact
    timestamps regardless of beat alignment.
    """
    import librosa

    oep = np.array(onset_env_perc, dtype=float)
    # onset_detect with backtrack=True: snaps detected onset BACK to the local energy
    # minimum just before the peak — i.e. the exact moment the transient starts.
    # This is what the ear hears as "the beat", not the peak maximum.
    min_wait = max(1, int(min_shot_sec * sr / hop))
    onset_frames = librosa.onset.onset_detect(
        onset_envelope=oep,
        sr=sr,
        hop_length=hop,
        backtrack=True,
        delta=0.06,        # sensitivity: 6% above baseline to qualify as onset
        wait=min_wait,
        units="frames",
    )
    peak_times = librosa.frames_to_time(onset_frames, sr=sr, hop_length=hop)
    # Fake props for energy (onset strength at each detected frame)
    props = {"peak_heights": oep[onset_frames].tolist() if len(onset_frames) else []}

    track_dur = beat_times[-1] + (beat_times[-1] - beat_times[-2]) if len(beat_times) > 1 else beat_times[-1] + 1.0
    cut_times = np.concatenate([[0.0], peak_times, [track_dur]])

    _bt = np.array(beat_times)
    _se = np.array(section_energy) if section_energy else None

    schedule: list[dict] = []
    for j in range(len(cut_times) - 1):
        t_start = float(cut_times[j])
        t_end   = float(cut_times[j + 1])
        dur = t_end - t_start
        if dur < 0.4:
            continue
        # Section energy at slot start for clip matching (high energy → dynamic clip)
        if _se is not None and len(_bt) > 0:
            idx = int(np.searchsorted(_bt, t_start))
            idx = min(idx, len(_se) - 1)
            sec = float(_se[idx])
        else:
            sec = 0.5
        # Peak strength at cut point (j>0 → peaks[j-1])
        peak_strength = float(props["peak_heights"][j - 1]) if j > 0 and j - 1 < len(props.get("peak_heights", [])) else sec
        schedule.append({
            "start":    t_start,
            "end":      t_end,
            "duration": dur,
            "energy":   max(sec, peak_strength),
            "n_beats":  max(1, round(dur * 60.0 / (60.0 / max(1.0, float(_bt[1] - _bt[0]) * 60.0)) if len(_bt) > 1 else dur)),
        })

    if schedule:
        durs = [s["duration"] for s in schedule]
        print(f"  Schedule (peaks): {len(schedule)} slots  {len(onset_frames)} cut pts  "
              f"min={min(durs):.1f}s  max={max(durs):.1f}s  avg={sum(durs)/len(durs):.1f}s  "
              f"total={schedule[-1]['end']:.1f}s")
    return schedule


def _build_schedule_segments(
    beat_times: list[float],
    segments: list[dict],
    beats_ultra_fast: int,
    beats_fast: int,
    beats_mid: int,
    beats_slow: int,
    section_energy: list[float] | None = None,
    perc_energy: list[float] | None = None,
    harm_energy: list[float] | None = None,
    downbeat_times: list[float] | None = None,
) -> list[dict]:
    """
    Segment-aware beat-grid schedule.
    Blend: 35% segment context (verse/chorus) + 15% section RMS + 50% event energy.
    Event energy = max(percussive onset, harmonic onset) — catches both kick drums
    and vocal attacks (e.g. "the best") so cuts land on musically meaningful moments.

    When `downbeat_times` is given, the cut at a SEGMENT boundary (verse→chorus
    etc.) snaps to the nearest downbeat — a bar-start lands harder than an
    arbitrary beat — while cuts within a segment stay on the plain beat grid
    (2026-10-06: user-requested, "major cuts" = segment transitions only).
    """
    import numpy as _np

    def _seg_energy(t: float) -> float:
        for seg in segments:
            if seg["start"] <= t < seg["end"]:
                return seg["energy"]
        return segments[-1]["energy"] if segments else 0.5

    def _seg_index(t: float) -> int:
        for idx, seg in enumerate(segments):
            if seg["start"] <= t < seg["end"]:
                return idx
        return len(segments) - 1 if segments else -1

    _median_beat_gap = (float(_np.median(_np.diff(beat_times)))
                        if len(beat_times) > 1 else 0.5)

    def _nearest_downbeat(t: float) -> float:
        # Only snap within ~2 beats — a downbeat farther than that isn't
        # "this cut, slightly adjusted", it's a different musical moment.
        if not downbeat_times:
            return t
        arr = _np.asarray(downbeat_times)
        idx = int(_np.argmin(_np.abs(arr - t)))
        cand = float(arr[idx])
        return cand if abs(cand - t) <= 2 * _median_beat_gap else t

    n = len(beat_times)
    seg_e_arr = _np.array([_seg_energy(beat_times[i]) for i in range(n)])

    def _norm(lst):
        a = _np.array(lst[:n], dtype=float)
        lo, hi = a.min(), a.max()
        return (a - lo) / (hi - lo) if hi > lo else _np.full(n, 0.5)

    se_norm   = _norm(section_energy) if section_energy and len(section_energy) >= n else _np.full(n, 0.5)
    perc_norm = _norm(perc_energy)    if perc_energy    and len(perc_energy)    >= n else _np.full(n, 0.5)
    harm_norm = _norm(harm_energy)    if harm_energy    and len(harm_energy)    >= n else _np.full(n, 0.5)

    # event_energy: max of percussive (kick/snare) and harmonic (vocal/guitar attack)
    event = _np.maximum(perc_norm, harm_norm)
    blended = 0.35 * seg_e_arr + 0.15 * se_norm + 0.50 * event

    # Thresholds tuned for screen-time balance at high BPM:
    # 35% beats→ultra, 25%→fast, 25%→mid, 15%→slow
    # (proportional timeline: ultra slots are narrow so use more of them)
    _p_ultra = float(_np.percentile(blended, 65))
    _p_fast  = float(_np.percentile(blended, 40))
    _p_slow  = float(_np.percentile(blended, 15))

    schedule: list[dict] = []
    i = 0
    _prev_seg_idx: int | None = None
    _snapped_cuts = 0
    while i < n - 1:
        energy = float(blended[i])
        if energy > _p_ultra:
            n_beats = beats_ultra_fast
        elif energy > _p_fast:
            n_beats = beats_fast
        elif energy < _p_slow:
            n_beats = beats_slow
        else:
            n_beats = beats_mid
        end_i = min(i + n_beats, n - 1)
        start = beat_times[i]
        cur_seg_idx = _seg_index(start)
        if downbeat_times and _prev_seg_idx is not None and cur_seg_idx != _prev_seg_idx:
            snapped = _nearest_downbeat(start)
            # The nearest downbeat can land BEFORE the previous slot's own
            # start (short previous slot) or AT/AFTER this slot's own end
            # (short current slot) — either way the snap would produce a
            # zero/negative-duration slot. Guard both directions; keep the
            # unsnapped boundary if the snap doesn't leave >= 0.4s on each
            # side (2026-10-06, caught by re-audit before I'd tested a short
            # adjacent slot myself).
            _prev_ok = not schedule or (snapped - schedule[-1]["start"]) >= 0.4
            _cur_ok = (beat_times[end_i] - snapped) >= 0.4
            if snapped != start and _prev_ok and _cur_ok:
                start = snapped
                if schedule:
                    # Keep slots contiguous — the previous slot's end moves
                    # with this one's (now snapped) start.
                    schedule[-1]["end"] = start
                    schedule[-1]["duration"] = start - schedule[-1]["start"]
                _snapped_cuts += 1
        dur = beat_times[end_i] - start
        if dur >= 0.4:
            schedule.append({
                "start":    start,
                "end":      beat_times[end_i],
                "duration": dur,
                "energy":   energy,
                "n_beats":  n_beats,
            })
            _prev_seg_idx = cur_seg_idx
        i = end_i

    if _snapped_cuts:
        print(f"  Segment cuts snapped to downbeat: {_snapped_cuts}")

    if schedule:
        durs = [s["duration"] for s in schedule]
        n_u = sum(1 for s in schedule if s["n_beats"] == beats_ultra_fast)
        n_f = sum(1 for s in schedule if s["n_beats"] == beats_fast)
        n_m = sum(1 for s in schedule if s["n_beats"] == beats_mid)
        n_s = sum(1 for s in schedule if s["n_beats"] == beats_slow)
        print(f"  Schedule (segments): {len(schedule)} slots  "
              f"min={min(durs):.1f}s  max={max(durs):.1f}s  avg={sum(durs)/len(durs):.1f}s  "
              f"total={schedule[-1]['end']:.1f}s  "
              f"ultra={n_u}  fast={n_f}  mid={n_m}  slow={n_s}")
    return schedule


def build_schedule(
    beat_times: list[float],
    beat_energy: list[float],
    beats_ultra_fast: int = 2,
    beats_fast: int = 3,
    beats_mid: int = 4,
    beats_slow: int = 6,
    auto: bool = False,
    min_shot_sec: float = 1.5,
    max_shot_sec: float = 8.0,
    section_energy: list[float] | None = None,
    onset_energy: list[float] | None = None,
    onset_env_perc: list[float] | None = None,
    sr: int = 22050,
    hop: int = 512,
) -> list[dict]:
    """
    Group consecutive beats into shot slots.
    Auto mode: peak-based cutting from percussive HPSS envelope (onset_env_perc).
    Manual mode: per-beat PLP energy thresholds → fixed beats/shot counts.
    """

    # Auto mode → peak-based cutting (ignores beat grid)
    if auto and onset_env_perc:
        return _build_schedule_peaks(onset_env_perc, beat_times, section_energy,
                                     min_shot_sec, max_shot_sec, sr, hop)

    _sec_e   = section_energy or beat_energy

    # Percentile-based thresholds so energy tiers distribute across the actual
    # dynamic range of the track (flat-energy rock gets variety too).
    import numpy as _np
    _be = _np.array(beat_energy)
    _p85 = float(_np.percentile(_be, 85))
    _p65 = float(_np.percentile(_be, 65))
    _p35 = float(_np.percentile(_be, 35))

    schedule: list[dict] = []
    n = len(beat_times)
    i = 0
    while i < n - 1:
        energy = _sec_e[i]  # section_energy (4s RMS) reflects musical structure better than PLP
        if energy > _p85:
            n_beats = beats_ultra_fast
        elif energy > _p65:
            n_beats = beats_fast
        elif energy < _p35:
            n_beats = beats_slow
        else:
            n_beats = beats_mid
        end_i = min(i + n_beats, n - 1)
        dur = beat_times[end_i] - beat_times[i]
        if dur >= 0.4:
            schedule.append({
                "start":    beat_times[i],
                "end":      beat_times[end_i],
                "duration": dur,
                "energy":   float(energy),
                "n_beats":  n_beats,
            })
        i = end_i

    if schedule:
        n_ultra = sum(1 for s in schedule if s["n_beats"] == beats_ultra_fast)
        n_fast  = sum(1 for s in schedule if s["n_beats"] == beats_fast)
        n_mid   = sum(1 for s in schedule if s["n_beats"] == beats_mid)
        n_slow  = sum(1 for s in schedule if s["n_beats"] == beats_slow)
        print(f"  Schedule: {len(schedule)} slots  "
              f"ultra={n_ultra}({beats_ultra_fast}b)  fast={n_fast}({beats_fast}b)  "
              f"mid={n_mid}({beats_mid}b)  slow={n_slow}({beats_slow}b)  "
              f"total={schedule[-1]['end']:.1f}s")
    return schedule


def _apply_high_energy_beat_lock(schedule: list[dict], beat_times: list[float],
                                 max_beats: int = 2,
                                 energy_threshold: float = 0.65,
                                 min_sub_dur: float = 0.4) -> list[dict]:
    """Split high-energy slots on the beat grid so strong sections cut densely.

    The normal schedule deliberately groups 3–6 beats for calmer sections. In
    a chorus with obvious claps/kicks that makes the edit feel late even when
    beat detection is accurate. Keep the existing grouping for quieter slots,
    but split energetic slots into at most ``max_beats`` beats.
    """
    if max_beats < 1 or len(beat_times) < 2:
        return schedule
    out: list[dict] = []
    for slot in schedule:
        if slot.get("energy", 0.0) < energy_threshold:
            out.append(slot)
            continue
        start_i = min(range(len(beat_times)), key=lambda i: abs(beat_times[i] - slot["start"]))
        end_i = min(range(len(beat_times)), key=lambda i: abs(beat_times[i] - slot["end"]))
        if end_i <= start_i or end_i - start_i <= max_beats:
            out.append(slot)
            continue
        subs: list[dict] = []
        i = start_i
        while i < end_i:
            j = min(i + max_beats, end_i)
            # At high BPM max_beats beats may be shorter than the minimum
            # shot length — extend by whole beats until the tier minimum.
            while j < end_i and (beat_times[j] - beat_times[i]) < min_sub_dur:
                j = min(j + 1, end_i)
            start = float(beat_times[i])
            end = float(beat_times[j]) if j < end_i else float(slot["end"])
            subs.append({**slot, "start": start, "end": end,
                         "duration": end - start, "n_beats": max(1, j - i)})
            i = j
        # A too-short tail must be merged into the previous sub-slot, never
        # dropped — a gap in the schedule desyncs every later cut from the
        # music once the clips are concatenated.
        if len(subs) >= 2 and subs[-1]["duration"] < min_sub_dur:
            tail = subs.pop()
            subs[-1]["end"] = tail["end"]
            subs[-1]["duration"] = subs[-1]["end"] - subs[-1]["start"]
            subs[-1]["n_beats"] += tail["n_beats"]
        out.extend(subs if subs else [slot])
    if len(out) > len(schedule):
        print(f"  Beat lock: {len(schedule)} → {len(out)} slots in high-energy sections")
    return out


# ── Motion analysis ───────────────────────────────────────────────────────────
# motion_profile() + motion_cache_*() moved to media_probe.py (2026-10-07):
# clip_scan.py/insta360_scan.py now call them too, at extraction time, so
# Build Timeline (dry-run below) can read real motion from motion_cache.json
# instead of fabricating zero — see CLAUDE.md "Wada music-driven" section.
from media_probe import (motion_profile, motion_cache_fingerprint,
                         load_motion_cache, motion_cache_lookup, save_motion_cache)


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


def analyse_clips(autocut_dir: Path, scene_scores: dict,
                  top_percent: float, ffprobe: str,
                  stem_to_camera: dict | None = None,
                  stem_to_time: dict | None = None,
                  min_keep: int = 0,
                  included: set[str] = frozenset()) -> list[dict]:
    """
    Compute motion profiles for the top_percent% of CLIP-scored clips.
    Returns list sorted by CLIP score descending.

    min_keep: lower bound on the candidate pool regardless of top_percent —
    the caller passes the schedule slot count so the percentage cut can never
    leave fewer clips than the timeline needs (that would truncate the video).
    included: manual "include" scenes, never cut by top_percent.
    """
    sorted_scenes = sorted(scene_scores.items(), key=lambda x: x[1], reverse=True)
    cutoff     = max(1, min_keep, int(len(sorted_scenes) * top_percent))
    candidates = sorted_scenes[:cutoff] + [
        (s, v) for s, v in sorted_scenes[cutoff:] if s in included]
    print(f"  Motion pass: top {top_percent*100:.0f}% → {len(candidates)}/{len(sorted_scenes)} clips")

    # Guarantee each camera source has at least MIN_PER_SOURCE candidates
    # (prevents low-scoring cameras like drone from being completely excluded)
    _MIN_PER_SOURCE = 3
    _in_candidates = {s for s, _ in candidates}
    _by_source: dict[str, list] = {}
    for scene, score in sorted_scenes:
        _by_source.setdefault(_clip_source(scene), []).append((scene, score))
    _rescued = 0
    for src, scenes in _by_source.items():
        _count = sum(1 for s, _ in scenes if s in _in_candidates)
        for scene, score in scenes:
            if _count >= _MIN_PER_SOURCE:
                break
            if scene not in _in_candidates:
                candidates.append((scene, score))
                _in_candidates.add(scene)
                _count += 1
                _rescued += 1
    if _rescued:
        print(f"  Per-source rescue: +{_rescued} clips to ensure {_MIN_PER_SOURCE}/source minimum")

    # Motion of a clip never changes between Builds — cache (peak, level,
    # duration) keyed by the clip file's mtime+size so a repeat Build skips
    # every ffprobe/ffmpeg invocation for unchanged clips. Same cache file
    # clip_scan.py/insta360_scan.py pre-populate at extraction time.
    _mcache_path = autocut_dir.parent / "motion_cache.json"
    _mcache = load_motion_cache(_mcache_path)
    _mcache_new: dict = {}   # entries computed this run (merged + saved below)

    def _analyse_one(item):
        i, (scene, score) = item
        clip_path = autocut_dir / f"{scene}.mp4"
        if not clip_path.exists():
            return None
        _c = motion_cache_lookup(_mcache, scene, clip_path)
        if _c:
            clip_dur, peak_t, motion_lvl = _c["dur"], _c["peak"], _c["lvl"]
            if clip_dur < 0.5:
                return None
            src = _clip_source(scene)
            return {
                "scene":          scene,
                "score":          score,
                "path":           clip_path,
                "duration":       clip_dur,
                "motion_peak":    peak_t,
                "motion_level":   motion_lvl,
                "camera":         stem_to_camera.get(src, "unknown") if stem_to_camera else "unknown",
                "clip_time_norm": stem_to_time.get(src) if stem_to_time else None,
            }
        _fp = motion_cache_fingerprint(clip_path)
        if _fp is None:
            return None
        clip_dur = _probe_clip_duration(clip_path, ffprobe)
        if clip_dur < 0.5:
            _mcache_new[scene] = {"mtime": _fp[0], "size": _fp[1],
                                  "dur": clip_dur, "peak": 0.0, "lvl": 0.0}
            return None
        ffmpeg_bin = str(Path(ffprobe).parent / "ffmpeg")
        peak_t, motion_lvl = motion_profile(clip_path, duration=clip_dur, ffmpeg_bin=ffmpeg_bin)
        _mcache_new[scene] = {"mtime": _fp[0], "size": _fp[1],
                              "dur": clip_dur, "peak": peak_t, "lvl": motion_lvl}
        src = _clip_source(scene)
        return {
            "scene":          scene,
            "score":          score,
            "path":           clip_path,
            "duration":       clip_dur,
            "motion_peak":    peak_t,
            "motion_level":   motion_lvl,
            "camera":         stem_to_camera.get(src, "unknown") if stem_to_camera else "unknown",
            "clip_time_norm": stem_to_time.get(src) if stem_to_time else None,
        }

    clips: list[dict] = []
    done = 0
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        futures = {pool.submit(_analyse_one, item): item for item in enumerate(candidates)}
        for fut in as_completed(futures):
            done += 1
            result = fut.result()
            if result:
                clips.append(result)
            if done % 25 == 0:
                print(f"    {done}/{len(candidates)}…")
    # Persist the motion cache (merge, drop entries for vanished clips).
    if _mcache_new:
        _mcache.update(_mcache_new)
    _valid_scenes = {k for k in _mcache if (autocut_dir / f"{k}.mp4").exists()}
    save_motion_cache(_mcache_path, _mcache, _valid_scenes)
    _hits = len(candidates) - len(_mcache_new)
    if _hits > 0:
        print(f"  Motion cache: {_hits}/{len(candidates)} clips reused")

    # Restore original score order (as_completed is unordered)
    clips.sort(key=lambda c: c["score"], reverse=True)

    # Normalise motion_level to [0, 1]
    if clips:
        ml = [c["motion_level"] for c in clips]
        lo, hi = min(ml), max(ml)
        for c in clips:
            c["motion_norm"] = (c["motion_level"] - lo) / (hi - lo + 1e-6)

    print(f"  Clips ready: {len(clips)}")
    return clips


# ── Matching ──────────────────────────────────────────────────────────────────

import re as _re

def _clip_source(scene: str) -> str:
    from scene_id import source_of
    return source_of(scene)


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


def match_clips(schedule: list[dict], clips: list[dict],
                chron_weight: float = 0.0,
                cam_pattern: str = "",
                cam_order: list[str] | None = None,
                max_consecutive_cam: int = 3,
                gps_weight: float = 0.0,
                mood_weight: float = 0.0,
                temporal_exclusion_sec: float = 15.0,
                repeat_penalty: float = 0.08,
                adjacent_gap_sec: float = 180.0,
                max_static_slot_sec: float = 0.0,
                static_motion_field: str = "motion_level",
                static_motion_threshold: float = 0.0,
                included: set[str] = frozenset()) -> list[dict]:
    """
    Assign best clip to each slot.
    Scoring per candidate (when chron_weight=0):
        CLIP_score × 0.60  +  energy_match × 0.40
    With chronological arc (chron_weight=0.20):
        CLIP_score × 0.50  +  energy_match × 0.30  +  chron_match × 0.20
    Camera diversity:
        cam_pattern set → cyclic pattern (e.g. "aabaab" → back/back/helmet repeating)
        cam_pattern empty → group-based (2-3 shots per camera, then switch)
    Source diversity: avoid repeating same source file within rolling window and
    avoid selecting clips from the same capture window twice.  For synchronized
    multicam sources, absolute creation timestamps also suppress the same event
    from two cameras.

    max_static_slot_sec (0 = off, 2026-10-07): a clip with CONFIRMED (not
    motion_unknown/motion_synthetic) static_motion_field below
    static_motion_threshold is excluded from slots longer than this — a
    beautiful-but-static shot (e.g. stopped at the roadside) can no longer
    win a long slot just because the music was calm there. The whole-pool
    min_motion_score filter upstream only fires when the pool has enough
    surplus; this is the second line of defense for when it doesn't. Relaxed
    only in the last couple of fallback tiers (CLAUDE.md "Wada music-driven"
    — Codex's option 2: never silently restore a banned long clip while any
    other relaxation still has headroom).

    included: manual "include" scenes. They get slots before everything else and
    bypass the filters below; the remaining clips are matched around them.
    """
    import collections
    used: set[str] = set()
    reuse_used: set[str] = set()   # rotates through clips when pool exhausted
    _reuse_warned = [False]        # one-shot log flag for the reuse fallback
    edit: list[dict] = []

    num_sources  = len({_clip_source(c["scene"]) for c in clips})
    # Use cam_order from config (cam_a first) — fall back to alphabetical
    _cam_set = {c.get("camera", "unknown") for c in clips}
    if cam_order:
        cameras = [c for c in cam_order if c in _cam_set] + \
                  sorted(c for c in _cam_set if c not in cam_order)
    else:
        cameras = sorted(_cam_set)
    num_cameras  = len(cameras)
    total_music_dur = schedule[-1]["end"] if schedule else 1.0
    # Only use chronological arc if clips actually have time info
    _has_time = any(c.get("clip_time_norm") is not None for c in clips)
    _chron_w  = chron_weight if _has_time else 0.0
    if _chron_w > 0:
        _timed = sum(1 for c in clips if c.get("clip_time_norm") is not None)
        print(f"  Chronological arc active: weight={_chron_w:.2f}  "
              f"timed clips={_timed}/{len(clips)}")

    # Rolling window: at least 2 sources worth of slots, minimum 4
    _src_window = max(4, num_sources * 2)
    recent_sources: collections.deque = collections.deque(maxlen=_src_window)
    selected_windows: list[dict] = []
    source_uses: collections.Counter = collections.Counter()
    _last_pick_t: float | None = None   # capture time of the previous slot's clip

    def _far_apart(c: dict, t: float | None) -> bool:
        """Capture-time jump between neighbours; unknown times always pass."""
        c_t = c.get("source_start")
        if adjacent_gap_sec <= 0 or t is None or c_t is None:
            return True
        return abs(float(c_t) - float(t)) >= adjacent_gap_sec

    # Normalise CLIP and mood scores across the pool. Raw cosine similarities
    # are heavily compressed (e.g. 0.07-0.09), so without this the fixed-scale
    # terms (chron 0.20, motion 0.30) silently dominate the advertised weights
    # and the edit degenerates toward pure chronology/motion.
    def _norm_field(key: str, out: str):
        vals = [c[key] for c in clips
                if c.get(key) is not None and c[key] == c[key]]  # nan-safe
        if not vals:
            return
        lo, hi = min(vals), max(vals)
        span = hi - lo
        if span < 1e-4:
            # The pool carries no real signal on this field — stretching
            # micro-noise to a full 0..1 range would let randomness dominate
            # the advertised weights. Everyone gets a neutral 0.5 instead.
            for c in clips:
                v = c.get(key)
                c[out] = 0.5 if (v is not None and v == v) else v
            return
        for c in clips:
            v = c.get(key)
            c[out] = ((v - lo) / span) if (v is not None and v == v) else v
    _norm_field("score", "_score_n")
    _norm_field("action_score", "_act_n")
    _norm_field("scenic_score", "_sce_n")

    # Camera selection: explicit pattern (user override) or diversity-cap (default).
    _resolved_pattern = _parse_cam_pattern(cam_pattern, cameras)
    _use_diversity_cap = False
    if _resolved_pattern:
        print(f"  Camera pattern: '{cam_pattern}' → {_resolved_pattern[:8]}… "
              f"(repeating every {len(_resolved_pattern)} slots)")
    elif num_cameras >= 2:
        # Diversity-cap: score-driven selection, block same camera after max_consecutive_cam hits.
        # Proportions emerge naturally from clip counts — no hard alternation.
        _use_diversity_cap = True
        print(f"  Camera mode: diversity-cap (max {max_consecutive_cam} consecutive, "
              f"cameras: {cameras})")
    else:
        print(f"  Camera pattern: none (score-driven, {num_cameras} camera(s))")
    _slot_idx = 0   # counts placed slots (for pattern indexing)
    _last_cam: str | None = None
    _consecutive_cam: int = 0
    if temporal_exclusion_sec > 0:
        print(f"  Temporal diversity: exclusion={temporal_exclusion_sec:.1f}s  "
              f"repeat penalty={repeat_penalty:.2f}  "
              f"adjacent gap={adjacent_gap_sec:.0f}s")

    def rank(c: dict, slot: dict) -> float:
        energy = slot["energy"]
        motion_match = 1.0 - abs(energy - c.get("motion_norm", 0.5))
        # GPS bonus: high speed/turn clips score higher; max contribution = gps_weight * 0.3
        _gps = c.get("gps_norm", 0.0) * gps_weight * 0.3
        # Mood score: interpolate action↔scenic by slot energy
        # energy=1.0 (chorus/ultra) → action clip; energy=0.0 (verse/slow) → scenic clip
        _sc  = c.get("_score_n", c.get("score", 0.0))
        _act = c.get("_act_n", float("nan"))
        _sce = c.get("_sce_n", float("nan"))
        _has_mood = mood_weight > 0 and _act == _act and _sce == _sce  # nan-safe
        if _chron_w > 0 and c.get("clip_time_norm") is not None:
            music_pos   = slot["start"] / total_music_dur
            chron_match = 1.0 - abs(music_pos - c["clip_time_norm"])
            _rp = repeat_penalty * min(2, source_uses[_clip_source(c["scene"])])
            if _has_mood:
                _mood = energy * _act + (1.0 - energy) * _sce
                return (_mood * 0.35 + motion_match * 0.25
                        + chron_match * _chron_w + _sc * 0.20 + _gps - _rp)
            return (_sc * 0.50 + motion_match * 0.30 + chron_match * _chron_w + _gps - _rp)
        if _has_mood:
            _mood = energy * _act + (1.0 - energy) * _sce
            base = _mood * 0.45 + motion_match * 0.30 + _sc * 0.25 + _gps
            return base - repeat_penalty * min(2, source_uses[_clip_source(c["scene"])])
        # Fallback (no mood scores): original formula
        if energy > 0.65:
            base = _sc * 0.45 + motion_match * 0.55 + _gps
        else:
            base = _sc * 0.60 + motion_match * 0.40 + _gps
        return base - repeat_penalty * min(2, source_uses[_clip_source(c["scene"])])

    def _slot_cam(i: int) -> str | None:
        return _resolved_pattern[i % len(_resolved_pattern)] if _resolved_pattern else None

    # Manual includes take their slots first; the loop below fills the rest.
    reserved: dict[int, dict] = {}
    _forced = sorted((c for c in clips if c["scene"] in included),
                     key=lambda c: c["score"], reverse=True)
    for c in _forced[len(schedule):]:
        print(f"  ! Include skipped: {c['scene']} — more includes than slots "
              f"({len(_forced)} > {len(schedule)}), lower score")
    for c in _forced[:len(schedule)]:
        def _fit(i: int) -> tuple:
            """Best slot = no trimming, right camera, no clash with included
            neighbours, highest rank, then farthest from slots already taken."""
            slot = schedule[i]
            clash = any(
                _clip_source(n["scene"]) == _clip_source(c["scene"])
                or not _far_apart(c, n.get("source_start"))
                for n in (reserved.get(i - 1), reserved.get(i + 1)) if n)
            return (-round(max(0.0, slot["duration"] - c["duration"]), 3),
                    _slot_cam(i) in (None, c.get("camera", "unknown")),
                    not clash,
                    round(rank(c, slot), 2),
                    min(abs(i - j) for j in (-1, len(schedule), *reserved)))
        reserved[max((i for i in range(len(schedule)) if i not in reserved), key=_fit)] = c
    for c in reserved.values():
        used.add(c["scene"])
        selected_windows.append({
            "source": _clip_source(c["scene"]),
            "source_start": c.get("source_start"),
        })
    if reserved:
        print(f"  Manual includes: {len(reserved)} placed in slots {sorted(reserved)}")

    for _i, slot in enumerate(schedule):
        dur    = slot["duration"]
        energy = slot["energy"]
        _next  = reserved.get(_i + 1)

        _desired_cam = _slot_cam(_slot_idx)
        # Diversity-cap: when consecutive limit hit, exclude that camera until a switch occurs.
        _cap_cam = (_last_cam
                    if _use_diversity_cap and _consecutive_cam >= max_consecutive_cam
                    else None)

        def _cap_ok(c: dict) -> bool:
            cam = c.get("camera", "unknown")
            if cam == _cap_cam:
                return False
            ahead = 0   # run of included clips from this camera right after the slot
            while (n := reserved.get(_i + 1 + ahead)) and n.get("camera", "unknown") == cam:
                ahead += 1
            behind = _consecutive_cam if cam == _last_cam else 0
            return not (_use_diversity_cap and ahead) or behind + 1 + ahead <= max_consecutive_cam

        def _source_ok(c: dict) -> bool:
            src = _clip_source(c["scene"])
            return src not in recent_sources and not (_next and _clip_source(_next["scene"]) == src)

        def _is_confirmed_static(c: dict) -> bool:
            if max_static_slot_sec <= 0 or dur <= max_static_slot_sec:
                return False
            if c.get("motion_unknown") or c.get("motion_synthetic"):
                return False  # never penalize absence of data or a placeholder
            v = c.get(static_motion_field)
            return v is not None and v == v and v < static_motion_threshold

        def _pool(relax_dur: bool = False,
                  camera_filter: bool = True,
                  source_filter: bool = True,
                  temporal_filter: bool = True,
                  adjacent_filter: bool = True,
                  static_filter: bool = True) -> list[dict]:
            min_dur = dur if relax_dur else dur + 0.2

            def _adjacent_ok(c: dict) -> bool:
                # Consecutive slots must jump in capture time — with flat CLIP
                # scores the chronological-arc term otherwise degenerates the
                # edit into a boring file-by-file sequence (chaptered files
                # from one recording are minutes apart, so the ±15s temporal
                # exclusion never catches them).
                return not adjacent_filter or (
                    _far_apart(c, _last_pick_t)
                    and _far_apart(c, _next.get("source_start") if _next else None))

            def _temporal_ok(c: dict) -> bool:
                if not temporal_filter or temporal_exclusion_sec <= 0:
                    return True
                c_src = _clip_source(c["scene"])
                c_t = c.get("source_start")
                for prev in selected_windows:
                    same_source = c_src == prev["source"]
                    same_event = (
                        c_t is not None and prev.get("source_start") is not None
                        and abs(float(c_t) - float(prev["source_start"]))
                        < temporal_exclusion_sec
                    )
                    if same_source and c_t is None:
                        # Without timestamps we cannot distinguish nearby clips;
                        # the source rolling window remains the safe fallback.
                        continue
                    if (same_source and c_t is not None
                            and prev.get("source_start") is not None
                            and abs(float(c_t) - float(prev["source_start"]))
                            < temporal_exclusion_sec):
                        return False
                    if same_event:
                        return False
                return True

            return [
                c for c in clips
                if c["duration"] >= min_dur
                and c["scene"] not in used
                and (not source_filter or _source_ok(c))
                and _temporal_ok(c)
                and _adjacent_ok(c)
                and (not camera_filter or _desired_cam is None
                     or c.get("camera", "unknown") == _desired_cam)
                and (not camera_filter or _cap_ok(c))
                and (not static_filter or not _is_confirmed_static(c))
            ]

        _forced_clip = reserved.get(_i)
        pool = [_forced_clip] if _forced_clip else _pool()
        if not pool: pool = _pool(relax_dur=True)
        # Adjacency (min. capture-time jump between neighbours) is the softest
        # aesthetic constraint — relax it before source/camera/temporal.
        if not pool: pool = _pool(adjacent_filter=False)
        if not pool: pool = _pool(relax_dur=True, adjacent_filter=False)
        if not pool: pool = _pool(source_filter=False, adjacent_filter=False)
        if not pool: pool = _pool(relax_dur=True, source_filter=False, adjacent_filter=False)
        if not pool: pool = _pool(camera_filter=False, adjacent_filter=False)
        if not pool: pool = _pool(relax_dur=True, camera_filter=False, adjacent_filter=False)
        # Temporal diversity is relaxed last.  A full timeline is preferable
        # to an empty slot, but only after camera/source constraints failed.
        if not pool: pool = _pool(source_filter=False, temporal_filter=False, adjacent_filter=False)
        if not pool: pool = _pool(relax_dur=True, source_filter=False, temporal_filter=False, adjacent_filter=False)
        if not pool: pool = _pool(camera_filter=False, temporal_filter=False, adjacent_filter=False)
        if not pool: pool = _pool(relax_dur=True, camera_filter=False, temporal_filter=False, adjacent_filter=False)
        # Static-slot cap relaxed only here — every camera/source/temporal/
        # adjacent relaxation is exhausted first; a confirmed-static clip
        # should lose to ANY other candidate before winning a long slot.
        if not pool: pool = _pool(camera_filter=False, temporal_filter=False, adjacent_filter=False, static_filter=False)
        if not pool: pool = _pool(relax_dur=True, camera_filter=False, temporal_filter=False, adjacent_filter=False, static_filter=False)
        if not pool:
            pool = [c for c in clips if c["duration"] >= dur and c["scene"] not in used]
        # HARD no-reuse (restored per CLAUDE.md / audit #14): before touching
        # a used clip, take an UNUSED one that is merely shorter than the
        # slot — the slot duration gets trimmed to the clip at assignment.
        # An audit-reproduced case (two 4s slots, clips of 8s and 1s) must
        # pick 8s then 1s, never 8s twice.
        _reusing = False
        if not pool:
            pool = [c for c in clips if c["scene"] not in used]
        # Absolute last resort: MORE slots than clips — reuse is then
        # mathematically unavoidable; rotate so nothing repeats twice in a
        # row and say so in the log.
        if not pool:
            reuse_pool = [c for c in clips if c["scene"] not in reuse_used]
            if not reuse_pool:
                reuse_used.clear()
                reuse_pool = list(clips)
            pool = reuse_pool
            _reusing = bool(pool)
            if _reusing and not _reuse_warned[0]:
                print("  ! pool smaller than slot count — reusing clips "
                      "(rotation, unavoidable)")
                _reuse_warned[0] = True
        if not pool:
            continue

        best = max(pool, key=lambda c: rank(c, slot))
        if not _reusing:
            used.add(best["scene"])
        else:
            reuse_used.add(best["scene"])
        recent_sources.append(_clip_source(best["scene"]))
        source_uses[_clip_source(best["scene"])] += 1
        if not _forced_clip:   # includes were registered up front
            selected_windows.append({
                "source": _clip_source(best["scene"]),
                "source_start": best.get("source_start"),
            })
        _last_pick_t = best.get("source_start")
        _best_cam = best.get("camera", "unknown")
        if _best_cam == _last_cam:
            _consecutive_cam += 1
        else:
            _last_cam  = _best_cam
            _consecutive_cam = 1
        _slot_idx += 1

        # Motion anchor: place peak_motion at ~30% into the slot so the
        # "climax" of the action lands just after the beat hit
        anchor = dur * 0.3
        # An undersized source must trim the slot, not claim footage it
        # doesn't have (audit #14) — the beat grid tolerates a short slot
        # better than a stretched/looped clip.
        dur = min(dur, best["duration"])
        ideal_ss = best["motion_peak"] - anchor
        ss = max(0.0, min(ideal_ss, best["duration"] - dur))

        edit.append({
            "music_start":    slot["start"],
            "duration":       dur,
            "energy":         energy,
            "n_beats":        slot["n_beats"],
            "scene":          best["scene"],
            "clip_path":      str(best["path"]),
            "clip_ss":        round(ss, 3),
            "clip_total_dur": round(best["duration"], 3),
            "clip_score":     round(best["score"], 4),
            "motion_peak":    round(best["motion_peak"], 3),
            "camera":         best.get("camera", "unknown"),
            "clip_time_norm": best.get("clip_time_norm"),
        })

    # render() concatenates clips sequentially and overlays music continuously
    # from music_ss — it does not re-seek per slot. A trimmed slot (audit
    # #14 undersized-source case) therefore left every LATER cut's recorded
    # music_start pointing at its old, now-wrong beat position (re-audit
    # High #1). Recompute cumulatively from the actual assigned durations —
    # identical to the existing saved-sequence recompute below, and a no-op
    # when nothing was trimmed (schedule starts are already cumulative).
    _set_music_starts(edit)

    covered = sum(e["duration"] for e in edit)
    unique  = len({e["scene"] for e in edit})
    # Camera distribution summary
    cam_counts: dict[str, int] = {}
    for c in clips:
        cam = c.get("camera", "unknown")
        if c["scene"] in {e["scene"] for e in edit}:
            cam_counts[cam] = cam_counts.get(cam, 0) + 1
    cam_str = "  ".join(f"{k}={v}" for k, v in sorted(cam_counts.items()))
    print(f"{_ts()}  Matched: {len(edit)} slots  {covered:.1f}s  unique={unique}  [{cam_str}]")
    # Log selected scenes for exclusion debugging
    scene_list = [e["scene"] for e in edit]
    print(f"  Scenes: {scene_list[:8]}{'…' if len(scene_list) > 8 else ''}")
    return edit


# ── Rendering ────────────────────────────────────────────────────────────────

def render(edit: list[dict], music_path: Path, music_ss: float,
           output: Path, ffmpeg: str, nvenc: bool = True,
           resolution: str = "", framerate: str = "60",
           color_correct: str = "",
           cam_crop: dict | None = None) -> None:
    """
    Trim each clip to its slot duration, concat, overlay music.
    Uses NVENC if available (detected by nvenc flag).
    resolution: e.g. "3840:2160" — scale all clips to this; empty = preserve source.
    color_correct: optional ffmpeg filter chain appended after scale/fps (per-project grading).
    """
    enc_v = (
        ["-c:v", "h264_nvenc", "-rc", "constqp", "-qp", "18", "-preset", "p4",
         "-profile:v", "high", "-pix_fmt", "yuv420p", "-bf", "0"]
        if nvenc else
        ["-c:v", "libx264", "-crf", "18", "-preset", "fast", "-pix_fmt", "yuv420p", "-bf", "0"]
    )

    # Build -vf filter: normalise resolution + fps so all clips are compatible for concat
    _cam_crop_map = cam_crop or {}

    def _build_vf(camera: str = "") -> tuple[str, list[str]]:
        """Return (_vf string, vf_args list) for a given camera name."""
        if resolution:
            w, h = resolution.split(":")
            _use_crop = _cam_crop_map.get(camera)
            if not _use_crop and camera in ("", "unknown") and len(_cam_crop_map) == 1:
                _use_crop = next(iter(_cam_crop_map.values()))
            if _use_crop:
                _scale = (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                          f"crop={w}:{h}")
            else:
                _scale = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
            vf = f"{_scale},setsar=1,fps={framerate}"
            if color_correct:
                vf += "," + color_correct
            return vf, ["-vf", vf]
        elif color_correct:
            return color_correct, ["-vf", color_correct]
        return "", []

    # Default (no camera info) — used for photo slots
    _vf, _ = _build_vf("")

    with tempfile.TemporaryDirectory() as _tmp:
        tmp = Path(_tmp)

        _fps_int = int(framerate) if framerate else 60

        # Pre-compute frame-snapped durations using cumulative correction.
        # Independent per-clip rounding (round(dur*fps)/fps) accumulates ±0.5-frame
        # errors across 50+ clips → up to 400ms drift. Cumulative approach keeps
        # total frame count exact: each clip gets exactly the frames needed so the
        # running total matches round(cumulative_target * fps).
        _accum_frames = 0
        _cumul_target = 0.0
        for _e in edit:
            _cumul_target += _e["duration"]
            _ideal_total = round(_cumul_target * _fps_int)
            _this_frames = max(1, _ideal_total - _accum_frames)
            _e["_snapped_dur"] = _this_frames / _fps_int
            _accum_frames = _ideal_total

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
            dur = entry.get("_snapped_dur", round(entry["duration"] * _fps_int) / _fps_int)

            # Photo slot: still image → video with fade in/out
            if entry.get("type") == "photo":
                fade_dur = min(0.4, dur * 0.2)
                if resolution:
                    w, h = resolution.split(":")
                    _photo_vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                                 f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
                                 f"fps={framerate},"
                                 f"fade=t=in:st=0:d={fade_dur},"
                                 f"fade=t=out:st={dur - fade_dur:.3f}:d={fade_dur}")
                else:
                    _photo_vf = (f"fps={framerate},"
                                 f"fade=t=in:st=0:d={fade_dur},"
                                 f"fade=t=out:st={dur - fade_dur:.3f}:d={fade_dur}")
                cmd = [
                    ffmpeg, "-y",
                    "-loop", "1", "-t", str(dur),
                    "-i", entry["path"],
                    "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo",
                    "-t", str(dur),
                    "-vf", _photo_vf,
                    *enc_v,
                    "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                    "-map", "0:v", "-map", "1:a",
                    "-map_metadata", "-1",
                    str(out)
                ]
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0 or not out.exists():
                    print(f"  WARN: photo encode failed for {entry['path']}\n{r.stderr}", flush=True)
                    return (i, None, 0.0)
                return (i, out, dur)

            _, _entry_vf_args = _build_vf(entry.get("camera", ""))
            vf_final = _entry_vf_args

            cmd = [
                ffmpeg, "-y",
                "-ss", str(entry["clip_ss"]),
                "-t",  str(dur),
                "-avoid_negative_ts", "make_zero",
                "-i",  entry["clip_path"],
                *enc_v, *vf_final,
                # Sound cut at full level clicks. The mix trims up to 20 ms off the
                # start of a shot, so the fade-in waits for that.
                "-af", f"afade=t=in:st=0.02:d=0.01,afade=t=out:st={max(0.0, dur - 0.01):.3f}:d=0.01",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                "-map_metadata", "-1",
                str(out)
            ]
            slot = _slot_pool.get()
            try:
                print(f"WORKER_START {slot} {i + 1}/{total_clips}", flush=True)
                total_frames = max(1, round(dur * float(framerate)))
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
                                pct = min(99, round(frame / total_frames * 100))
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
                # Use _snapped_dur (= n_frames/fps) as duration — NOT probed format=duration
                # which includes container overhead > last PTS → freeze frame in concat.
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

        # Concat video-only
        clist = tmp / "list.txt"
        # duration directive uses _snapped_dur (n_frames/fps) — prevents timestamp drift
        # across 50+ clips. Must NOT use probed format=duration (container overhead > PTS).
        clist_lines = []
        for p, _dur in trimmed:
            clist_lines.append(f"file '{p}'")
            clist_lines.append(f"duration {_dur:.6f}")
        clist.write_text("\n".join(clist_lines))
        vid = tmp / "vid.mp4"
        _cr = subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(clist),
             "-c", "copy", str(vid)],
            capture_output=True, text=True
        )
        if _cr.returncode != 0:
            print(f"  WARN: concat copy failed (rc={_cr.returncode}), retrying with re-encode\n{_cr.stderr[-2000:]}", flush=True)
            _cr2 = subprocess.run(
                [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(clist),
                 "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                 "-c:a", "aac", "-b:a", "192k", str(vid)],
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


# ── Photo slots ───────────────────────────────────────────────────────────────

_PHOTO_SEC = (2.0, 2.5, 3.5)   # min, ideal, max
_PHOTO_LEAD_SEC = 15.0         # no photos in the first seconds of the film
_PHOTO_GAP_SEC = (10.0, 4.0)   # between photos: normal, smallest


def _carve(slots: list[dict], a: float, b: float, min_slot: float) -> list[dict] | None:
    """Slots with a photo at a..b, or None if it does not fit there. Slots inside
    disappear, the ones at the edges get shorter, all other cuts stay."""
    eps = 1e-3
    before = [s for s in slots if s["end"] <= a + eps]
    after  = [s for s in slots if s["start"] >= b - eps]
    under  = slots[len(before):len(slots) - len(after)]
    if any(s.get("type") == "photo" for s in under):
        return None
    left, right = (under[0]["start"] < a - eps, under[-1]["end"] > b + eps) if under else (False, False)
    if left and right and len(under) == 1:
        return None
    if left:
        before.append({**under[0], "end": a, "duration": a - under[0]["start"]})
    if right:
        after.insert(0, {**under[-1], "start": b, "duration": under[-1]["end"] - b})
    if (not before or not after
            or before[-1].get("type") == "photo" or after[0].get("type") == "photo"
            or (left and before[-1]["duration"] < min_slot - eps)
            or (right and after[0]["duration"] < min_slot - eps)):
        return None
    a, b = before[-1]["end"], after[0]["start"]
    return before + [{"type": "photo", "start": a, "end": b, "duration": b - a}] + after


def _place_photos(schedule: list[dict], photo_paths: list[str], points: list[float],
                  energy_at, min_slot: float, gap: float) -> tuple[list[dict], list[str]]:
    """place_photos() with a fixed distance between photos."""
    lo_sec, ideal, hi_sec = _PHOTO_SEC
    t0, end = schedule[0]["start"], schedule[-1]["end"]
    first = t0 + _PHOTO_LEAD_SEC
    part = max(0.0, end - first) / len(photo_paths)
    slots, skipped, eps, earliest = list(schedule), [], 1e-3, first
    for k, path in enumerate(photo_paths):
        lo, hi = first + part * k, first + part * (k + 1)
        pts = [p for p in points if max(lo, earliest) - eps <= p <= hi + eps]
        best = None
        for i, a in enumerate(pts):
            ends = sorted((b for b in pts[i + 1:] if lo_sec - eps <= b - a <= hi_sec + eps),
                          key=lambda b: abs(b - a - ideal))
            for b in ends:
                carved = _carve(slots, a, b, min_slot)
                if carved:
                    energy = energy_at(a, b)
                    rank = (round(energy, 4), abs((a + b) / 2 - (lo + hi) / 2))
                    if best is None or rank < best[0]:
                        best = (rank, carved, energy)
                    break
        if best is None:
            skipped.append(f"  ! Photo skipped: {Path(path).name} — no room between "
                           f"{lo - t0:.0f}s and {hi - t0:.0f}s of the film")
            continue
        slots = best[1]
        photo = next(s for s in slots if s.get("type") == "photo" and "path" not in s)
        photo.update(path=path, energy=best[2])
        earliest = photo["end"] + gap
    return slots, skipped


def place_photos(schedule: list[dict], photo_paths: list[str], points: list[float],
                 energy_at, min_slot: float) -> tuple[list[dict], list[str]]:
    """
    Give every photo a slot in the music: one in each of N equal parts of the
    film after its first seconds, at the calmest place. The film keeps its length
    and its other cuts. The distance between photos shrinks only when that lets
    more of them in.
    points: allowed photo edges (beats, or cut points in peaks mode).
    energy_at(start, end): how loud the music is there.
    Returns (schedule with "photo" slots, log lines about spacing and photos left out).
    """
    if not photo_paths or not schedule:
        return schedule, []
    widest, tightest = _PHOTO_GAP_SEC
    span = schedule[-1]["end"] - schedule[0]["start"] - _PHOTO_LEAD_SEC
    room = max(0, int((span + tightest) / (tightest + _PHOTO_SEC[1])))
    surplus: list[str] = []
    if len(photo_paths) > room:
        # Leave out evenly spread ones, not the last ones.
        keep = {int((i + 0.5) * len(photo_paths) / room) for i in range(room)}
        surplus = [f"  ! Photo skipped: {Path(p).name} — the film has room for {room} photos"
                   for i, p in enumerate(photo_paths) if i not in keep]
        photo_paths = [p for i, p in enumerate(photo_paths) if i in keep]
        if not photo_paths:
            return schedule, surplus
    best, used, gap = None, widest, widest
    while gap >= tightest and (best is None or best[1]):
        got = _place_photos(schedule, photo_paths, points, energy_at, min_slot, gap)
        if best is None or len(got[1]) < len(best[1]):
            best, used = got, gap
        gap -= 0.5
    slots, log = best
    if used < widest:
        log = [f"  Photos: spacing reduced from {widest:.0f}s to {used:g}s "
               f"to fit {len(photo_paths)} photos"] + log
    return slots, log + surplus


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

def assemble(
    work_dir:       Path,
    music_path:     Path,
    output:         Path | None    = None,
    top_percent:    float          = 0.40,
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
    _max_consecutive_cam = int(_cp.get("music_driven", "max_consecutive_cam", fallback="3"))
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
            _no_intro_cfg = _cp.getboolean("job", "no_intro", fallback=False)
            _card_dur_cfg = _cp.getfloat("intro_outro", "duration", fallback=3.0) if not _no_intro_cfg else 0.0
            # Beats are known only to the dry-run, so it leaves the one it chose.
            _built = seq_data.get("last_shot") or {}
            _beat = [float(_built["end"])] if _built.get("music") == str(music_path) else []
            _end, _ = last_shot_end(music_path, _music_dur, _card_dur_cfg, _beat, ffmpeg)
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
               color_correct=_color_correct, cam_crop=_cam_crop_16x9)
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
    if _cam_src_path.exists():
        with open(_cam_src_path) as _csf:
            for _csr in csv.DictReader(_csf):
                if "source" in _csr and "camera" in _csr:
                    _src_cam_map[_csr["source"]] = _csr["camera"]
    _src_epoch: dict[str, float] = {}
    _src_path: dict[str, Path] = {}
    # .insv restricted to the front-lens VID_*_00_* file — it carries the
    # recording's identity; LRV previews and _10_ companions would pollute
    # the cadence/normalisation statistics with duplicate epochs.
    from media_probe import is_time_source, creation_epoch
    for _svf in sorted(work_dir.rglob("*")):
        if not is_time_source(_svf): continue
        if "_autoframe" in _svf.parts: continue
        try:
            _ep3 = creation_epoch(_svf, ffprobe)
            if _ep3 is None: continue
            _cam3 = _src_cam_map.get(_svf.stem, "") if _src_cam_map else _svf.parent.name
            _src_epoch[_svf.stem] = _ep3 + _src_cam_off.get(_cam3, 0.0)
            _src_path[_svf.stem] = _svf
        except Exception:
            pass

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

    # Load CLIP scores; hard-exclude banned scenes and negative-dominant scenes
    _all_scores: dict[str, float] = {}
    _gps_raw:    dict[str, tuple[float, float]] = {}
    _mood_raw:   dict[str, tuple[float, float]] = {}
    _neg_excluded = 0
    _BRIGHTNESS_BAN = float(_cp.get("music_driven", "brightness_ban", fallback="50.0") or "50.0")
    _dark_excluded = 0
    with open(scores_csv) as f:
        for row in csv.DictReader(f):
            try:
                scene = row["scene"]
                if scene in _manual_banned:
                    continue
                _forced = scene in _manual_included
                if not _forced and row.get("avg_brightness", "") not in ("", "nan"):
                    try:
                        if float(row["avg_brightness"]) < _BRIGHTNESS_BAN:
                            _dark_excluded += 1
                            continue
                    except ValueError:
                        pass
                final = float(row["score"])
                if final < 0 and not _forced:
                    _neg_excluded += 1
                    continue
                _all_scores[scene] = final
                try:
                    _gps_raw[scene] = (
                        float(row.get("gps_speed_max") or 0),
                        float(row.get("gps_turn_max")  or 0),
                    )
                except (ValueError, TypeError):
                    pass
                _a_str  = row.get("action_score", "")
                _sc_str = row.get("scenic_score", "")
                if _a_str not in ("", "nan") and _sc_str not in ("", "nan"):
                    try:
                        _mood_raw[scene] = (float(_a_str), float(_sc_str))
                    except ValueError:
                        pass
            except (KeyError, ValueError):
                pass
    if _dark_excluded:
        print(f"  Brightness filter: excluded {_dark_excluded} dark scenes (< {_BRIGHTNESS_BAN})")
    if _neg_excluded:
        print(f"  Neg-score excluded: {_neg_excluded} scene(s)")
    if not _all_scores:
        raise ValueError("scene_scores.csv is empty")

    # Music-driven ignores scene_selection threshold — take all clips by score.
    # Threshold read for info logging only.
    _threshold = float(_cp.get("scene_selection", "threshold", fallback="0"))
    _above_thr = sum(1 for v in _all_scores.values() if v >= _threshold)
    _all_sorted = sorted(_all_scores.items(), key=lambda x: x[1], reverse=True)
    # Manual includes first: dedup keeps them and drops their near-duplicates
    _all_sorted = (
        [(k, v) for k, v in _all_sorted if k in _manual_included] +
        [(k, v) for k, v in _all_sorted if k not in _manual_included]
    )

    # Back-cam scenes are allowed freely — sync-ban already propagates bans from
    # main-cam to back-cam for the same time window. Camera pattern in match_clips()
    # handles switching between cameras to build dynamics.

    print(f"\n[music-driven] {len(_all_scores)} clips (above threshold {_threshold:.3f}: {_above_thr})  "
          f"music={music_path.name}  scores={scores_csv.name}  res={_resolution}@{_framerate}fps")

    # 1. Analyse music
    music_info = analyze_music(music_path)
    beats = {k: music_info.get(k) for k in _PER_BEAT_KEYS}
    downbeat_times = music_info.get("downbeat_times", [])

    # Full highlight always starts from 0 — find_best_offset is for shorts only
    music_ss = 0.0

    # Shift beat_times to start from music_ss
    start_idx = next((i for i, t in enumerate(beats["beat_times"]) if t >= music_ss), 0)
    beats = _drop_beats(beats, start_idx)
    beats["beat_times"] = [t - music_ss for t in beats["beat_times"]]
    beat_times = beats["beat_times"]

    # Read intro card duration early — needed for beat-alignment below.
    _no_intro = _cp.getboolean("job", "no_intro", fallback=False)
    _card_dur = _cp.getfloat("intro_outro", "duration", fallback=3.0) if not _no_intro else 0.0

    # 2. Build cut schedule (beats per shot configurable via [music_driven] in config.ini)
    def _cpint(s, k, fb): v = _cp.get(s, k, fallback=fb); return int(v) if v.strip() else int(fb)
    def _cpfloat(s, k, fb): v = _cp.get(s, k, fallback=fb); return float(v) if v.strip() else float(fb)
    _beats_ultra_fast = _cpint("music_driven", "beats_ultra_fast", "2")
    _beats_auto   = _cp.getboolean("music_driven", "beats_auto",   fallback=False)
    _beats_method = _cp.get(       "music_driven", "beats_method", fallback="segments")
    _beats_fast = _cpint("music_driven", "beats_fast", "3")
    _beats_mid  = _cpint("music_driven", "beats_mid",  "4")
    _beats_slow = _cpint("music_driven", "beats_slow", "6")
    _min_shot_sec = _cpfloat("music_driven", "min_shot_sec", "1.5")
    _max_shot_sec = _cpfloat("music_driven", "max_shot_sec", "8.0")
    # BPM-adaptive: ensure minimum clip durations regardless of tempo.
    # At high BPM (e.g. 117) default 3 beats = 1.5s → slideshow.
    import math as _math
    _bpm = music_info.get("tempo", 120.0)
    _beat_sec = 60.0 / _bpm
    _min_ultra = _cpfloat("music_driven", "min_clip_ultra_sec", "0.8")
    _min_fast = _cpfloat("music_driven", "min_clip_fast_sec", "1.5")
    _min_mid  = _cpfloat("music_driven", "min_clip_mid_sec",  "2.5")
    _min_slow = float(_cp.get("music_driven", "min_clip_slow_sec", fallback="4.0"))
    _beats_ultra_fast = max(_beats_ultra_fast, _math.ceil(_min_ultra / _beat_sec))
    _beats_fast = max(_beats_fast, _math.ceil(_min_fast / _beat_sec))
    _beats_mid  = max(_beats_mid,  _math.ceil(_min_mid  / _beat_sec))
    _beats_slow = max(_beats_slow, _math.ceil(_min_slow / _beat_sec))
    print(f"  BPM={_bpm:.0f}  beat={_beat_sec:.2f}s  "
          f"beats: ultra={_beats_ultra_fast}({_beats_ultra_fast*_beat_sec:.1f}s) "
          f"fast={_beats_fast}({_beats_fast*_beat_sec:.1f}s) "
          f"mid={_beats_mid}({_beats_mid*_beat_sec:.1f}s) "
          f"slow={_beats_slow}({_beats_slow*_beat_sec:.1f}s)")
    _onset_env_perc  = music_info.get("onset_env_perc")
    _segments_data   = music_info.get("segments", [])
    _music_sr        = music_info.get("sr", 22050)
    _music_hop       = music_info.get("hop", 512)

    def _make_schedule(beats, dbt=None):
        bt, be = beats["beat_times"], beats["beat_energy"]
        _section_energy = beats["section_energy"]
        _onset_energy   = beats["onset_energy"]
        _harm_energy    = beats["harm_energy"]
        if _beats_auto and _onset_env_perc:
            # Legacy onset-peak mode (dense music → fixed min_shot_sec gap)
            return build_schedule(bt, be,
                                  _beats_ultra_fast, _beats_fast, _beats_mid, _beats_slow,
                                  auto=True,
                                  min_shot_sec=_min_shot_sec, max_shot_sec=_max_shot_sec,
                                  section_energy=_section_energy,
                                  onset_energy=_onset_energy,
                                  onset_env_perc=_onset_env_perc,
                                  sr=_music_sr, hop=_music_hop)
        if _beats_method == "segments" and _segments_data:
            sched = _build_schedule_segments(bt, _segments_data,
                                             _beats_ultra_fast, _beats_fast,
                                             _beats_mid, _beats_slow,
                                             section_energy=_section_energy,
                                             perc_energy=_onset_energy,
                                             downbeat_times=dbt,
                                             harm_energy=_harm_energy)
            if sched:
                return sched
            print("  Segments schedule empty — falling back to section energy")
        # section mode: beat-grid with section_energy (4s RMS) + percentile tiers
        return build_schedule(bt, be,
                              _beats_ultra_fast, _beats_fast, _beats_mid, _beats_slow,
                              auto=False,
                              min_shot_sec=_min_shot_sec, max_shot_sec=_max_shot_sec,
                              section_energy=_section_energy,
                              onset_energy=_onset_energy,
                              onset_env_perc=_onset_env_perc,
                              sr=_music_sr, hop=_music_hop)

    schedule = _make_schedule(beats, downbeat_times)
    if not schedule:
        raise RuntimeError("Could not build cut schedule from music")

    # Keep calm sections grouped, but make energetic sections cut on the beat
    # grid more often.  Applied after intro sync below because that step may
    # rebuild the schedule.
    _beat_lock = _cp.getboolean("music_driven", "beat_lock", fallback=True)

    # Align music_ss so the first clip cut (after intro card) lands on a beat.
    # In the final video: [intro card: card_dur] [clip1] [clip2] ...
    # At the intro→clip1 cut, music is at (music_ss + card_dur) — must be a beat.
    # Find the beat nearest to (first_beat + card_dur), rebuild schedule from there,
    # set music_ss so that beat aligns exactly with the intro card end.
    music_ss = schedule[0]["start"]
    # In peak-based auto mode, the schedule is already built from exact percussive events
    # — skip beat-grid intro sync (which would destroy peak alignment).
    if _card_dur > 0 and beat_times and not (_beats_auto and _onset_env_perc):
        _target = music_ss + _card_dur
        _sync_idx = min(range(len(beat_times)), key=lambda _i: abs(beat_times[_i] - _target))
        _sync_beat = beat_times[_sync_idx]
        music_ss = max(0.0, _sync_beat - _card_dur)
        _beats_sync = _drop_beats(beats, _sync_idx)
        _dbt_sync = [d for d in downbeat_times if d >= _sync_beat]
        if len(_beats_sync["beat_times"]) > 1:
            schedule = _make_schedule(_beats_sync, _dbt_sync)
            print(f"  Intro sync: music_ss={music_ss:.3f}s  "
                  f"first_cut_beat={_sync_beat:.3f}s  "
                  f"card={_card_dur:.1f}s  drift={abs(_sync_beat-_target)*1000:.0f}ms")
    if not schedule:
        raise RuntimeError("Could not build cut schedule from music after intro sync")
    if _beat_lock and not (_beats_auto and _onset_env_perc):
        _beat_lock_beats = _cpint("music_driven", "beat_lock_beats", "2")
        _beat_lock_energy = _cpfloat("music_driven", "beat_lock_energy", "0.65")
        schedule = _apply_high_energy_beat_lock(
            schedule, beat_times, _beat_lock_beats, _beat_lock_energy,
            min_sub_dur=_min_ultra
        )

    _last_shot, _exact_end = last_shot_end(music_path, music_info["duration"], _card_dur,
                                           beat_times, ffmpeg)
    # The first slot plays at music_ss + card, whatever its own start says.
    schedule = _fit_schedule(
        schedule, schedule[0]["start"] + _last_shot - music_ss - _card_dur, _exact_end)

    # Photos take their slots now; match_clips() fills the remaining ones.
    _photo_paths: list[str] = []
    try:
        _photo_paths = [p for p in _json.loads(
            (auto_dir / "photo_selection.json").read_text()).get("photos", []) if Path(p).exists()]
    except FileNotFoundError:
        pass
    except Exception as _pe:
        print(f"  Photos: failed to load selection — {_pe}", flush=True)
    _loudness = beats["section_energy"] or beats["beat_energy"]

    def _energy_at(a: float, b: float) -> float:
        i, j = np.searchsorted(beat_times, [a - 1e-3, b - 1e-3])
        i = min(int(i), len(_loudness) - 1)
        return float(np.mean(_loudness[i:max(int(j), i + 1)]))

    def _with_photos(base: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
        """(slots for clips, all slots, log lines about photos left out)"""
        points = ([x["start"] for x in base] + [base[-1]["end"]]
                  if _beats_auto and _onset_env_perc else beat_times) if base else []
        full, skipped = place_photos(base, _photo_paths, points, _energy_at, _min_ultra)
        return [x for x in full if x.get("type") != "photo"], full, skipped

    _base_schedule = schedule
    schedule, _full_schedule, _photo_log = _with_photos(_base_schedule)

    # Build stem → camera mapping for camera-level diversity in match_clips()
    stem_to_camera: dict[str, str] = {}
    cam_sources_csv = auto_dir / "camera_sources.csv"
    if cam_sources_csv.exists():
        with open(cam_sources_csv) as _f:
            for _row in csv.DictReader(_f):
                if "source" in _row and "camera" in _row:
                    stem_to_camera[_row["source"]] = _row["camera"]
    else:
        # Fallback: scan work_dir subdirectories
        _video_ext = {".mp4", ".mov", ".avi", ".mkv", ".mts", ".m2ts"}
        for _sub in sorted(work_dir.iterdir()):
            if _sub.is_dir() and not _sub.name.startswith("_"):
                for _vf in _sub.glob("*"):
                    if _vf.suffix.lower() in _video_ext:
                        stem_to_camera[_vf.stem] = _sub.name
    _cams = sorted(set(stem_to_camera.values()))
    if _cams:
        print(f"  Camera map: {len(stem_to_camera)} sources → {_cams}")

    # Build stem → normalised creation_time [0, 1] for chronological arc
    # 0 = first recording of the trip, 1 = last. Recordings from another time
    # stay in the pool, but outside the chronology.
    _in_chron = main_session(
        _src_epoch, lambda n: _probe_clip_duration(_src_path[n], ffprobe))
    for _n in sorted(set(_src_epoch) - _in_chron, key=_src_epoch.get):
        print(f"  ! Outside the chronology: {_src_path[_n].name} "
              f"({datetime.fromtimestamp(_src_epoch[_n]):%Y-%m-%d %H:%M}) — "
              f"more than 24h from the other recordings")
    stem_to_time = {n: _src_epoch[n] for n in _in_chron}
    if len(stem_to_time) >= 2:
        _t_min   = min(stem_to_time.values())
        _t_max   = max(stem_to_time.values())
        _t_range = _t_max - _t_min
        if _t_range > 0:
            stem_to_time = {k: (v - _t_min) / _t_range
                            for k, v in stem_to_time.items()}
            print(f"  Chronological arc: {len(stem_to_time)} sources  "
                  f"span={_t_range/3600:.1f}h")
        else:
            stem_to_time = {}
    else:
        stem_to_time = {}

    # 3. Build clip pool: top clips by score — no threshold cutoff for music-driven.
    # Banned scenes already excluded from _all_sorted.
    needed = len(schedule)
    # Injected photo clips (-photo-NNN, score 1.0) enter the edit as dedicated
    # photo SLOTS via photo_selection.json — keeping them in the clip pool
    # would place every photo twice and crowd out real footage.
    _all_sorted = [(k, v) for k, v in _all_sorted if not _re.search(r'-photo-\d+$', k)]

    # Visual dedup: peaks of one source often show the same stretch of road
    # from a different second. Drop near-duplicates (cosine similarity of the
    # CLIP embeddings within a source) so the pool holds genuinely different
    # shots instead of five variants of the same straight.
    # dedup_similarity: numeric = explicit; "auto"/empty = derive per pool.
    # Cosine ranges differ per embedding model (SigLIP2 sits much higher than
    # ViT-L), so a fixed threshold either over-prunes or does nothing.
    _dedup_raw = _cp.get("music_driven", "dedup_similarity", fallback="auto").strip().lower()
    try:
        _dedup_thr = float(_dedup_raw)
    except ValueError:
        _dedup_thr = -1.0   # derive below, once embeddings are loaded
    if _dedup_thr != 0:
        try:
            _npz = np.load(str(auto_dir / "scene_embeddings.npz"))
            _emb_map = {n: e for n, e in zip(_npz["names"].tolist(), _npz["embeddings"])}
            if _dedup_thr < 0:
                # Sample TEMPORALLY adjacent within-source pairs (clip-number
                # order ≈ capture order) — the q90 of that distribution
                # separates "same stretch of road" from genuinely different
                # shots for THIS model and THIS footage. Zero/degenerate
                # embeddings are rejected before the quantile.
                _by_src_e: dict[str, list] = {}
                for _k, _v in _all_sorted:
                    _e0 = _emb_map.get(_k)
                    if _e0 is None:
                        continue
                    _n0 = float(np.linalg.norm(_e0))
                    if not np.isfinite(_n0) or _n0 < 1e-6:
                        continue
                    _mnum = _re.search(r'-(?:scene|clip)-(\d+)$', _k)
                    _by_src_e.setdefault(_clip_source(_k), []).append(
                        (int(_mnum.group(1)) if _mnum else 0, _e0 / _n0))
                _sims: list[float] = []
                for _lst in _by_src_e.values():
                    _lst.sort(key=lambda t: t[0])
                    for _i2 in range(min(len(_lst) - 1, 60)):
                        _sims.append(float(np.dot(_lst[_i2][1], _lst[_i2 + 1][1])))
                if len(_sims) >= 20:
                    _dedup_thr = float(min(0.985, max(0.88, np.quantile(_sims, 0.90))))
                    print(f"  Dedup threshold: auto → {_dedup_thr:.3f} "
                          f"(q90 of {len(_sims)} within-source similarities)")
                else:
                    _dedup_thr = 0.93
            _kept: list = []
            _kept_by_src: dict[str, list] = {}
            _dropped_items: list = []
            for _k, _v in _all_sorted:          # score-descending: keep the best variant
                _e = _emb_map.get(_k)
                if _e is None:
                    _kept.append((_k, _v))
                    continue
                _e = _e / (np.linalg.norm(_e) + 1e-9)
                _srck = _clip_source(_k)
                if _k not in _manual_included and any(
                        float(np.dot(_e, _p)) > _dedup_thr for _p in _kept_by_src.get(_srck, [])):
                    _dropped_items.append((_k, _v))
                    continue
                _kept_by_src.setdefault(_srck, []).append(_e)
                _kept.append((_k, _v))
            # Never dedup below the pool floor — a starved pool would force
            # the matcher to trim the schedule and shorten the video.
            _dedup_floor = int(needed * 1.5) + 5
            while len(_kept) < _dedup_floor and _dropped_items:
                _kept.append(_dropped_items.pop(0))
            if _dropped_items:
                print(f"  Dedup: {len(_dropped_items)} near-duplicate clip(s) removed "
                      f"(cos>{_dedup_thr:.2f} within source)")
            _all_sorted = _kept
        except Exception as _de:
            print(f"  Dedup skipped: {_de}")
    _pool_size = max(needed * 2, 50)
    scene_scores = dict(_all_sorted[:_pool_size])
    scene_scores.update((k, v) for k, v in _all_sorted if k in _manual_included)
    _fallback = [(k, v) for k, v in _all_sorted if k not in scene_scores]
    print(f"  Pool: {len(scene_scores)} clips (top by score, {_above_thr} above threshold)")

    # Camera-pattern balance: if cam_pattern active, ensure each camera has enough
    # clips in the pool to cover its pattern share. Add fallback for deficient cameras.
    _resolved_pat_early = _parse_cam_pattern(_cam_pattern, _cam_order) if _cam_pattern and _cam_order else None
    if _resolved_pat_early and stem_to_camera:
        _cam_needed: dict[str, int] = {}
        for _pi in range(needed):
            _pc = _resolved_pat_early[_pi % len(_resolved_pat_early)]
            _cam_needed[_pc] = _cam_needed.get(_pc, 0) + 1
        _cam_have: dict[str, int] = {}
        for _sc in scene_scores:
            _pc2 = stem_to_camera.get(_clip_source(_sc), "unknown")
            _cam_have[_pc2] = _cam_have.get(_pc2, 0) + 1
        _pat_added = 0
        for _pc, _cnt in _cam_needed.items():
            _deficit = _cnt - _cam_have.get(_pc, 0)
            if _deficit > 0:
                _fb_cam = [(k, v) for k, v in _fallback if stem_to_camera.get(_clip_source(k), "") == _pc and k not in scene_scores]
                _fb_add = dict(_fb_cam[:_deficit])
                scene_scores.update(_fb_add)
                _pat_added += len(_fb_add)
        if _pat_added:
            print(f"  Pattern balance: +{_pat_added} fallback clips to cover camera pattern")

    # Motion analysis — dry-run now reads the SAME motion_cache.json the
    # render path uses (clip_scan.py/insta360_scan.py pre-populate it at
    # extraction time) instead of fabricating motion_level=0 for every clip.
    # A clip whose cache entry is missing/stale is "unknown", not "static" —
    # it gets the pool's median motion and is exempt from the static filter
    # below, so an unanalysed clip can never be falsely rejected OR falsely
    # treated as proven-static. See CLAUDE.md "Wada music-driven" (2026-10-07).
    if dry_run:
        _dur_cache: dict[str, float] = {}
        _dur_cache_path = auto_dir / "duration_cache.json"
        if _dur_cache_path.exists():
            try:
                _raw = _json.loads(_dur_cache_path.read_text())
                _dur_cache = {k.removesuffix(".mp4"): float(v) for k, v in _raw.items()}
            except Exception:
                pass
        _mcache_dr = load_motion_cache(autocut_dir.parent / "motion_cache.json")
        clips = []
        _unknown_scenes: list[str] = []
        for _scene, _score in sorted(scene_scores.items(), key=lambda x: x[1], reverse=True):
            _dur = _dur_cache.get(_scene, 0.0)
            _clip_path = autocut_dir / f"{_scene}.mp4"
            if _scene in _manual_included:
                # Same outcome as the render path, which probes the real file.
                if not _clip_path.exists():
                    continue
                _dur = _dur or _probe_clip_duration(_clip_path, ffprobe)
            if _dur < 0.5:
                continue
            _src = _clip_source(_scene)
            _clip = {
                "scene":          _scene,
                "score":          _score,
                "path":           _clip_path,
                "duration":       _dur,
                "camera":         (stem_to_camera or {}).get(_src, "unknown"),
                "clip_time_norm": (stem_to_time or {}).get(_src),
            }
            _mc = motion_cache_lookup(_mcache_dr, _scene, _clip_path)
            if _mc:
                _clip["motion_peak"]  = _mc["peak"]
                _clip["motion_level"] = _mc["lvl"]
            else:
                _clip["motion_peak"]    = _dur * 0.3
                _clip["motion_unknown"] = True
                _unknown_scenes.append(_scene)
            clips.append(_clip)
        # Normalise motion_level to [0,1] across clips with real data only;
        # unknown clips get the pool median afterwards (neutral placeholder).
        _known = [c for c in clips if not c.get("motion_unknown")]
        if _known:
            _ml = [c["motion_level"] for c in _known]
            _lo, _hi = min(_ml), max(_ml)
            for c in _known:
                c["motion_norm"] = (c["motion_level"] - _lo) / (_hi - _lo + 1e-6)
            _median_level = sorted(_ml)[len(_ml) // 2]
            _median_norm  = sorted(c["motion_norm"] for c in _known)[len(_known) // 2]
        else:
            _median_level, _median_norm = 0.0, 0.5
        for c in clips:
            if c.get("motion_unknown"):
                c["motion_level"] = _median_level
                c["motion_norm"]  = _median_norm
        if _unknown_scenes:
            print(f"  Dry-run motion: {len(_known)}/{len(clips)} clips from motion_cache.json, "
                  f"{len(_unknown_scenes)} unanalysed (pre-dates motion cache or modified) → neutral")
        else:
            print(f"  Dry-run motion: {len(clips)} clips from motion_cache.json")
    else:
        clips = analyse_clips(autocut_dir, scene_scores, top_percent, ffprobe,
                              stem_to_camera=stem_to_camera or None,
                              stem_to_time=stem_to_time or None,
                              min_keep=int(needed * 1.5) + 5,
                              included=_manual_included)
    for _scene in sorted(_manual_included - {c["scene"] for c in clips}):
        if _scene not in scene_scores:
            _why = "no usable entry in the scores CSV"
        elif not (autocut_dir / f"{_scene}.mp4").exists():
            _why = "clip file missing"
        else:
            _why = "clip too short (< 0.5s) or unreadable"
        print(f"  ! Include skipped: {_scene} — {_why}")
    if not clips:
        raise RuntimeError("No clips available for motion analysis")

    # (Absolute capture timestamps are attached right before match_clips —
    # AFTER every pool addition including camera-pattern rescue, so no clip
    # can bypass temporal diversity for lack of source_start.)

    # Filter out static clips: configurable via [music_driven] min_motion_score (0.0 = off)
    # Smart-detect: ≤1.0 = relative (motion_norm); >1.0 = absolute pixel diff (motion_level).
    # Absolute is more robust — relative gives 1.0 to least-static clip even if absolutely static.
    # Now runs in dry-run too (2026-10-07) — motion_cache.json gives dry-run real
    # motion data; a clip still "unknown" (not yet scanned) is exempt, never
    # treated as proof of staticness.
    _min_motion = float(_cp.get("music_driven", "min_motion_score", fallback="5.0"))
    # Hard cap (2026-10-07, CLAUDE.md "Wada music-driven" krok 3): a clip
    # below min_motion_score can still win a slot ≤ this many seconds even
    # when the whole-pool filter above couldn't remove it (pool too tight).
    # 0 = off. Second line of defense — see match_clips()'s static cap.
    _max_static_slot = float(_cp.get("music_driven", "max_static_slot_sec", fallback="2.5"))
    if _min_motion > 0 and len(clips) > len(schedule):
        _field = "motion_norm" if _min_motion <= 1.0 else "motion_level"
        _before = len(clips)
        _filtered = [c for c in clips
                     if c.get("motion_unknown") or c.get(_field, 0) >= _min_motion
                     or c["scene"] in _manual_included]
        # Only apply filter if enough clips remain to fill schedule
        if len(_filtered) >= len(schedule):
            clips = _filtered
            print(f"  Motion filter: removed {_before - len(clips)} static clips "
                  f"({_field} < {_min_motion}, {len(clips)} remain)")
        else:
            print(f"  Motion filter: skipped (would leave only {len(_filtered)} for "
                  f"{len(schedule)} slots — pool too small)")

    # CLIP score floor: exclude clips below min_clip_score (0.0 = off).
    # No pool-size guard — match_clips reuses good clips rather than pulling bad ones.
    _min_clip = float(_cp.get("music_driven", "min_clip_score", fallback="0.0"))
    if _min_clip > 0:
        _score_filtered = [c for c in clips if c.get("score", 0) >= _min_clip
                           or c["scene"] in _manual_included]
        if any(c.get("score", 0) >= _min_clip for c in _score_filtered):
            _removed = len(clips) - len(_score_filtered)
            clips = _score_filtered
            print(f"  Score filter: removed {_removed} clips below {_min_clip} "
                  f"({len(clips)} remain)")

    # Post-motion pattern balance: re-check per-camera count after motion filter.
    # Adds lower-scored clips for deficient cameras, bypassing motion filter —
    # intentionally: a deficient camera needs ANY clip rather than none, even
    # a static one. motion_synthetic=True so step 2/3 duration-cap logic never
    # mistakes this placeholder 0.5 for a confirmed-moving measurement. Runs
    # in dry-run too now (parity with render — see motion filter above).
    if _resolved_pat_early and stem_to_camera:
        _clips_scenes = {c["scene"] for c in clips}
        _cam_have_post: dict[str, int] = {}
        for _c in clips:
            _cam = _c.get("camera", "unknown")
            _cam_have_post[_cam] = _cam_have_post.get(_cam, 0) + 1
        _post_added = 0
        for _pc, _cnt in _cam_needed.items():
            _deficit_post = _cnt - _cam_have_post.get(_pc, 0)
            if _deficit_post <= 0:
                continue
            _candidates = [(k, v) for k, v in _all_sorted
                           if stem_to_camera.get(_clip_source(k), "") == _pc
                           and k not in _clips_scenes]
            for _ek, _ev in _candidates:
                if _cam_have_post.get(_pc, 0) >= _cnt:
                    break
                _cp_path = autocut_dir / f"{_ek}.mp4"
                if not _cp_path.exists():
                    continue
                _dur = _probe_clip_duration(_cp_path, ffprobe)
                if _dur < 1.0:
                    continue
                _src = _clip_source(_ek)
                clips.append({
                    "scene":          _ek,
                    "score":          _ev,
                    "path":           _cp_path,
                    "duration":       _dur,
                    "motion_peak":      _dur * 0.3,
                    "motion_level":     0.5,
                    "motion_norm":      0.5,
                    "motion_synthetic": True,
                    "camera":           _pc,
                    "clip_time_norm":   (stem_to_time or {}).get(_src),
                })
                _clips_scenes.add(_ek)
                _cam_have_post[_pc] = _cam_have_post.get(_pc, 0) + 1
                _post_added += 1
        if _post_added:
            print(f"  Post-motion balance: +{_post_added} clips added for camera pattern coverage")

    # Clips to choose from. The pool above stops at 2 per slot, so count the
    # usable ones left outside it too.
    _low_pool = None
    if dry_run:
        _in_pool = {c["scene"] for c in clips}
        _avail = len(clips) + sum(
            1 for k, v in _fallback if k not in _in_pool and v >= _min_clip
            and not (_min_motion > 1.0
                     and (_m := motion_cache_lookup(_mcache_dr, k, autocut_dir / f"{k}.mp4"))
                     and _m["lvl"] < _min_motion))
        if _avail < 2 * len(schedule):
            _low_pool = {"clips": _avail, "slots": len(schedule)}
            print(f"  ! Little to choose from: {_avail} clips for {len(schedule)} slots "
                  f"({_avail / len(schedule):.1f} per slot). Lower Min gap in Analyze to get more")

    if len(clips) < len(schedule):
        print(f"  ⚠ Only {len(clips)} unique clips for {len(schedule)} slots — schedule trimmed (no reuse)")
        while len(schedule) > len(clips):
            _base_schedule = _base_schedule[:-1]
            schedule, _full_schedule, _photo_log = _with_photos(_base_schedule)

    # GPS bonus: normalize speed/turn across pool, attach gps_norm to each clip
    _gps_weight = float(_cp.get("scene_selection", "gps_weight", fallback="0.0") or "0.0")
    if _gps_weight > 0 and _gps_raw:
        _spd_vals = sorted(s for s, _ in _gps_raw.values())
        _trn_vals = sorted(t for _, t in _gps_raw.values())
        # 95th percentile normalization — robust against GPS artifacts (e.g.
        # 160°/s spin at standstill that would otherwise dominate max-based scale)
        _p95 = int(len(_spd_vals) * 0.95)
        _spd_ref = _spd_vals[_p95] or 1.0
        _trn_ref = _trn_vals[_p95] or 1.0
        _gps_annotated = sum(1 for s, _ in _gps_raw.values() if s > 0)
        for c in clips:
            spd, trn = _gps_raw.get(c["scene"], (0.0, 0.0))
            c["gps_norm"] = min(1.0, (spd / _spd_ref) * 0.7 + (trn / _trn_ref) * 0.3)
        print(f"  GPS blend (music-driven): weight={_gps_weight}  "
              f"annotated={_gps_annotated}/{len(_all_scores)} scenes  "
              f"spd_p95={_spd_ref:.0f}km/h  trn_p95={_trn_ref:.0f}°/s")

    # Attach mood scores to all clips (incl. those added by post-motion balance)
    if _mood_raw:
        for _mc in clips:
            _ma, _msc = _mood_raw.get(_mc["scene"], (float("nan"), float("nan")))
            _mc["action_score"] = _ma
            _mc["scenic_score"] = _msc
        _mood_cnt = sum(1 for _mc in clips if _mc.get("action_score") == _mc.get("action_score"))
        print(f"  Mood scores: {_mood_cnt}/{len(clips)} clips annotated (action/scenic)")

    # 4. Match clips to schedule
    _chron_weight = (_cpfloat("music_driven", "chron_weight", "0.20")
                     if stem_to_time else 0.0)
    _chron_cfg_weight = _cpfloat("music_driven", "chron_weight", "0.20")
    # Attach absolute capture timestamps AFTER every pool addition (incl.
    # camera-pattern rescue) — a clip without source_start would silently
    # bypass temporal diversity and reset the adjacency anchor.
    for _clip in clips:
        if _clip.get("source_start") is None:
            _rng = _clip_range(_clip["scene"])
            if _rng:
                _clip["source_start"], _clip["source_end"] = _rng
    # Chronology at CLIP granularity: the file-start-based norm gave every
    # clip of one long recording an identical arc position, which is exactly
    # the "session blocks" monotony. Re-derive from actual capture times.
    _sts = [c["source_start"] for c in clips if _clip_source(c["scene"]) in _in_chron
            and c.get("source_start") is not None]
    if len(_sts) >= 2 and (max(_sts) - min(_sts)) > 1.0:
        _t_lo = min(_sts)
        _t_span = max(_sts) - _t_lo
        for c in clips:
            _st = c.get("source_start")
            if _st is not None and _clip_source(c["scene"]) in _in_chron:
                c["clip_time_norm"] = (_st - _t_lo) / _t_span
        # A single long recording has no file-level epochs (stem_to_time
        # empty → weight zeroed above), yet per-clip times DO give a valid
        # arc — re-enable the configured weight (audit #15).
        if _chron_weight == 0.0 and _chron_cfg_weight > 0.0:
            _chron_weight = _chron_cfg_weight
            print(f"  Chronology: per-clip capture times available — "
                  f"weight restored to {_chron_weight:.2f}")

    _temporal_exclusion = _cpfloat("music_driven", "temporal_exclusion_sec", "15")
    _repeat_penalty = _cpfloat("music_driven", "repeat_penalty", "0.08")
    # adjacent_time_gap_sec: numeric = explicit; "auto"/empty = derive from the
    # footage. The right gap depends on chaptering: it must exceed the typical
    # distance between consecutive recordings, or the arc just walks chapters.
    _adj_raw = _cp.get("music_driven", "adjacent_time_gap_sec", fallback="auto").strip().lower()
    try:
        _adjacent_gap = float(_adj_raw)
    except ValueError:
        # Recording cadence from TRUE per-file start epochs (_src_epoch,
        # creation_time + cam offset) — clip-derived starts carry the first
        # clip's in-file offset and distort the statistic.
        import statistics as _stats
        _file_starts = sorted(_src_epoch[n] for n in _in_chron)
        _gaps = [b - a for a, b in zip(_file_starts, _file_starts[1:])
                 if b - a > 1.0]
        if len(_gaps) >= 3:
            _median_gap = _stats.median(_gaps)
            _adjacent_gap = max(120.0, min(900.0, _median_gap * 1.2))
            print(f"  Adjacent gap: auto → {_adjacent_gap:.0f}s "
                  f"(median of {len(_gaps)} inter-recording gaps × 1.2)")
        else:
            _adjacent_gap = 180.0
            print("  Adjacent gap: auto → 180s (too few recordings to derive)")
    edit = match_clips(schedule, clips, chron_weight=_chron_weight,
                       cam_pattern=_cam_pattern, cam_order=_cam_order,
                       max_consecutive_cam=_max_consecutive_cam,
                       gps_weight=_gps_weight,
                       mood_weight=1.0 if _mood_raw else 0.0,
                       temporal_exclusion_sec=_temporal_exclusion,
                       repeat_penalty=_repeat_penalty,
                       adjacent_gap_sec=_adjacent_gap,
                       max_static_slot_sec=_max_static_slot,
                       static_motion_field=("motion_norm" if _min_motion <= 1.0 else "motion_level"),
                       static_motion_threshold=_min_motion,
                       included=_manual_included)
    if not edit:
        raise RuntimeError("Clip matching produced no edit")

    if _photo_paths:
        _clips_it = iter(edit)
        edit = [{**slot, "clip_score": 1.0, "scene": f"photo_{i}"}
                if slot.get("type") == "photo" else next(_clips_it)
                for i, slot in enumerate(_full_schedule)]
        _set_music_starts(edit)
        _placed = [e for e in edit if e.get("type") == "photo"]
        print(f"  Photos: {len(_placed)} of {len(_photo_paths)} placed in calm parts: "
              + ", ".join(f"{e['music_start']:.0f}s" for e in _placed), flush=True)
        for _line in _photo_log:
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
                "music_start": round(e["music_start"], 2),
                "frame_path": frame_path,
            })
        out_json = auto_dir / "preview_sequence.json"
        out_json.write_text(_json.dumps(
            {"sequence": seq, "music": str(music_path),
             "music_ss": round(music_ss, 3),
             "last_shot": {"music": str(music_path), "end": round(_last_shot, 3)},
             **({"low_pool": _low_pool} if _low_pool else {})}, indent=2))
        print(f"Dry-run complete → {len(seq)} slots → {out_json}")
        return out_json

    # 5b. Render
    if output is None:
        output = auto_dir / "highlight_music_driven.mp4"

    render(edit, music_path, music_ss, output, ffmpeg=ffmpeg, nvenc=nvenc,
           resolution=_resolution, framerate=_framerate,
           color_correct=_color_correct, cam_crop=_cam_crop_16x9)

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
    import random
    return random.choice(tracks)


if __name__ == "__main__":
    import argparse, configparser, sys as _sys

    ap = argparse.ArgumentParser(description="Music-driven highlight assembler")
    ap.add_argument("work_dir")
    ap.add_argument("--music",       default="", help="Path to music file")
    ap.add_argument("--music-dir",   default="", help="Directory to auto-pick music from")
    ap.add_argument("--output",      default="")
    ap.add_argument("--top-percent", type=float, default=0.40,
                    help="Fraction of top CLIP clips to motion-analyse (default 0.4)")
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
        top_percent=args.top_percent,
        ffmpeg=_ffmpeg,
        ffprobe=_ffprobe,
        nvenc=_nvenc,
        dry_run=args.dry_run,
        use_saved_sequence=args.use_saved_sequence,
    )
    print(f"\nDone → {out}")
