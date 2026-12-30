"""Media probing helpers — THE single copy.

The audit found seven diverged creation-time readers (different extension
sets, timeouts, timestamp formats, fallbacks) and a dozen video-extension
lists. Consolidated here; every consumer must import from this module.
"""
import json
import subprocess
from datetime import datetime
from pathlib import Path

# Ordinary video sources the pipeline can scan/split directly.
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".mts", ".m2ts", ".ts"}
# Insta360 dual-fisheye recordings: only the front-lens file carries the
# recording's identity (LRV previews and _10_ companions share timestamps
# and would pollute cadence statistics).
INSV_EXT = ".insv"


def is_time_source(path: Path) -> bool:
    """Files whose creation_time may enter chronology statistics."""
    suf = path.suffix.lower()
    if suf in VIDEO_EXTS:
        return True
    return suf == INSV_EXT and "_00_" in path.name


def parse_creation_time(ts: str):
    """Timestamp string → epoch float, or None. Accepts ISO8601 (Z or
    numeric offset) plus the exiftool-style 'YYYY:MM:DD HH:MM:SSZ' some
    camera metadata uses."""
    ts = (ts or "").strip()
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    from datetime import timezone
    for fmt in ("%Y:%m:%d %H:%M:%SZ", "%Y:%m:%d %H:%M:%S"):
        try:
            return datetime.strptime(ts, fmt)\
                .replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


TIME_TAGS = "format_tags=creation_time,com.apple.quicktime.creationdate"


def epoch_from_tags(tags: dict):
    """Recording time from ffprobe TIME_TAGS, epoch or None. An exported iPhone
    video keeps the real date only in the Apple field; its creation_time is the
    export date."""
    return (parse_creation_time(tags.get("com.apple.quicktime.creationdate", ""))
            or parse_creation_time(tags.get("creation_time", "")))


def sampled_frame_ts(i: int, interval: float, dur: float) -> float:
    """Source time of the i-th (0-based) frame produced by ffmpeg `fps=1/N`:
    the filter returns the frame from the MIDDLE of each interval."""
    return min((i + 0.5) * interval, dur)


def preview_of(video: Path) -> Path:
    """The small copy the camera records beside a video (Insta360 .lrv, DJI .LRF), or itself."""
    names = {video.stem.replace("VID_", "LRV_").replace("_00_", "_11_").lower() + ".lrv",
             video.stem.lower() + ".lrv", video.stem.lower() + ".lrf"}
    return next((f for f in sorted(video.parent.iterdir()) if f.name.lower() in names), video)


def keyframe_times(path, ffmpeg: str = "ffmpeg") -> list[float]:
    """Times of the video keyframes, read without decoding. [] on failure."""
    r = subprocess.run(
        [ffmpeg, "-v", "error", "-discard", "nokey", "-i", str(path),
         "-map", "0:v:0", "-c", "copy", "-f", "framecrc", "-"],
        capture_output=True, text=True)
    if r.returncode != 0:
        return []
    tb, times = 0.0, []
    for line in r.stdout.splitlines():
        if line.startswith("#tb 0:"):
            num, den = line.split(":")[1].split("/")
            tb = int(num) / int(den)
        elif line and line[0] != "#" and "F=0x" not in line:   # F= marks non-keyframes
            times.append(int(line.split(",")[2]) * tb)
    return sorted(times)


def nearest_keyframes(keys: list[float], interval: float, dur: float) -> list[float] | None:
    """One keyframe per sampling interval, the closest to its middle. None when
    keyframes are too sparse for that. Same number of frames as ffmpeg fps=1/N."""
    # 5% over half: cameras with a keyframe every 1.001 s pass at interval 2 s.
    if not keys or max(b - a for a, b in zip([0.0, *keys], [*keys, dur])) > interval / 2 * 1.05:
        return None
    return [min(keys, key=lambda t: abs(t - (i + 0.5) * interval))
            for i in range(max(1, int(dur / interval + 0.5)))]


def picture_and_sound(path, ffprobe: str = "ffprobe") -> list[str]:
    """-map options for cutting a recording: the picture and the first sound track ffmpeg can
    decode, if any. iPhones add a spatial track (apac) that it cannot, and mark it as default."""
    maps = ["-map", "0:v:0"]
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "a", "-show_entries",
                            "stream=codec_name", "-of", "json", str(path)],
                           capture_output=True, text=True, timeout=30)
        tracks = json.loads(r.stdout).get("streams", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return maps + ["-map", "0:a:0?"]
    known = [i for i, t in enumerate(tracks) if t.get("codec_name", "unknown") not in ("unknown", "none")]
    return maps + (["-map", f"0:a:{known[0]}"] if known else [])


def expr_sum(terms: list[str]) -> str:
    """Sum for the ffmpeg expression parser, which refuses long flat chains."""
    while len(terms) > 1:
        terms = [f"({'+'.join(terms[i:i + 8])})" for i in range(0, len(terms), 8)]
    return terms[0] if terms else "0"


def snap_frames(durations: list[float], fps: float) -> list[int]:
    """Frames per shot. Rounded on the running total, so no boundary is ever
    more than half a frame off, however many shots there are."""
    counts, done, total = [], 0, 0.0
    for d in durations:
        total += d
        counts.append(max(1, round(total * fps) - done))
        done += counts[-1]
    return counts


def exact_frames(fps, frames: int) -> str:
    """Filter: the picture from its first frame on, exactly `frames` long. The last
    frame is held only when the source runs out."""
    return (f"setpts=PTS-STARTPTS,fps={fps},"
            f"tpad=stop=-1:stop_mode=clone,trim=end_frame={frames}")


def title_card_sec(cp) -> float:
    """Length of the title card before the first shot, from a project config."""
    if cp.getboolean("job", "no_intro", fallback=False):
        return 0.0
    return cp.getfloat("intro_outro", "duration", fallback=3.0)


def probe_nvenc(ffmpeg: str = "ffmpeg", timeout: float = 15.0) -> tuple[bool, str]:
    """Real NVENC runtime probe: encodes one frame to a null sink.

    `ffmpeg -encoders` only proves h264_nvenc is COMPILED in — it says
    nothing about whether the driver/CUDA context actually works right now
    (2026-10-06: a broken host driver left `-encoders` listing it fine while
    every real encode failed with cuInit CUDA_ERROR_UNKNOWN). Callers must
    use this, not a string search over `-encoders`, before trusting NVENC.
    Returns (ok, diagnostic) — diagnostic is ffmpeg's stderr tail on failure.

    256x256 test frame, not smaller: NVIDIA's documented H.264 NVENC minimum
    is 145x49 (Turing+), and a too-small probe frame risks a false negative
    on a perfectly healthy GPU — i.e. exactly the silent-failure class this
    function exists to catch, just inverted (2026-10-06 audit caught this in
    the first version, which used 64x64).
    """
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "color=black:s=256x256:d=0.1",
             "-c:v", "h264_nvenc", "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, timeout=timeout)
    except Exception as e:
        return False, f"probe failed to run: {e}"
    if r.returncode != 0:
        return False, r.stderr.decode(errors="replace").strip()[-400:]
    return True, ""


def motion_profile(clip_path: Path, duration: float, ffmpeg_bin: str = "ffmpeg",
                   n_samples: int = 24) -> tuple[float, float]:
    """(motion_peak_time, mean_motion_level) for a clip via ffmpeg frame diff.

    THE single copy (2026-10-07): was duplicated inline in music_driven.py's
    render path; clip_scan.py/insta360_scan.py now call this too at extraction
    time so Build Timeline (dry-run) can read real motion from motion_cache.json
    instead of fabricating zero. No cv2 / libGL dependency.
    """
    if duration < 0.5:
        return 0.0, 0.0
    W, H = 160, 90
    target_fps = n_samples / duration
    try:
        r = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-loglevel", "error",
             "-i", str(clip_path),
             "-vf", f"fps={target_fps:.6f},scale={W}:{H},format=gray",
             "-f", "rawvideo", "pipe:1"],
            capture_output=True, timeout=30,
        )
    except Exception:
        return duration * 0.3, 0.0

    raw = r.stdout
    frame_size = W * H
    n_frames = len(raw) // frame_size
    if n_frames < 2:
        return duration * 0.3, 0.0

    import numpy as np
    frames = [
        np.frombuffer(raw[i * frame_size:(i + 1) * frame_size], dtype=np.uint8).astype(np.float32)
        for i in range(n_frames)
    ]
    diffs = [
        ((i / n_frames) * duration, float(np.mean(np.abs(frames[i] - frames[i - 1]))))
        for i in range(1, n_frames)
    ]
    diff_vals = [d for _, d in diffs]
    peak_t = diffs[int(np.argmax(diff_vals))][0]
    return peak_t, float(np.mean(diff_vals))


def motion_cache_fingerprint(path: Path) -> tuple[float, int] | None:
    """(rounded mtime, size) fingerprint used to validate a motion_cache.json
    entry against the clip file currently on disk. None if the file is gone."""
    try:
        st = path.stat()
    except OSError:
        return None
    return round(st.st_mtime, 3), st.st_size


def load_motion_cache(cache_path: Path) -> dict:
    try:
        if cache_path.exists():
            return json.loads(cache_path.read_text())
    except Exception:
        pass
    return {}


def motion_cache_lookup(cache: dict, scene: str, clip_path: Path) -> dict | None:
    """Return the cached {"dur","peak","lvl",...} entry for `scene` iff it
    matches clip_path's current mtime+size, else None (stale or missing)."""
    fp = motion_cache_fingerprint(clip_path)
    if fp is None:
        return None
    entry = cache.get(scene)
    if not entry or entry.get("mtime") != fp[0] or entry.get("size") != fp[1]:
        return None
    return entry


def save_motion_cache(cache_path: Path, cache: dict, valid_scenes: set | None = None) -> None:
    """Write the merged cache. valid_scenes, when given, prunes entries whose
    clip no longer exists (same pattern as the pre-2026-10-07 inline version)."""
    try:
        if valid_scenes is not None:
            cache = {k: v for k, v in cache.items() if k in valid_scenes}
        cache_path.write_text(json.dumps(cache))
    except Exception:
        pass


def photo_epoch(path: Path) -> float | None:
    """When a photo was taken, from EXIF. None without a date or without its time
    zone: a bare local time could be hours off the recordings."""
    try:
        from datetime import datetime
        from PIL import Image
        with Image.open(path) as img:
            exif = img.getexif().get_ifd(0x8769)
        return datetime.strptime(f"{exif[0x9003]}{exif[0x9011]}".replace("\0", ""),
                                 "%Y:%m:%d %H:%M:%S%z").timestamp()
    except Exception:
        return None


def creation_epoch(path: Path, ffprobe: str = "ffprobe",
                   timeout: float = 10.0):
    """Recording time from the metadata of a media file → epoch float, or None.
    No filesystem-mtime fallback here: per CLAUDE.md, metadata is the only
    trusted time source — callers wanting a fallback must opt in loudly."""
    try:
        r = subprocess.run(
            [ffprobe, "-v", "quiet",
             "-show_entries", TIME_TAGS,
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=timeout)
        return epoch_from_tags(json.loads(r.stdout or "{}").get("format", {})
                               .get("tags") or {})
    except Exception:
        return None
