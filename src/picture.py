"""How a shot is shown: one fixed colour look per camera, and the frame filled
to 16:9. The film, the Studio previews and the shorts all use this module, so a
shot looks the same everywhere. The sliders of color_correct.py go on top."""
from __future__ import annotations

import configparser
import csv
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

import numpy as np

from media_probe import VIDEO_EXTS
from scene_id import is_photo, source_of

# ── One look per camera ───────────────────────────────────────────────────────

_VERSION = 2
_MIN_FRAMES = 12                  # with road in daylight, or the camera is left alone
_PAIR_SEC = 30.0                  # frames of two cameras this close show the same light
_ROAD_LUMA = (110.0, 140.0)       # asphalt under clouds and in full sun, 0-255
_GREEN_SAT = (0.30, 0.42)         # vegetation
_RICHEST = 0.65                   # blue skies above this turn neon
_GAMMA = (0.92, 1.5)              # limits of the correction; darkening costs shadows
_GAIN = 0.08
_VIBRANCE = (-0.25, 0.5)
_TOE = 0.10                       # below this the curve returns to black, noise stays down
_LUMA = np.array([0.2126, 0.7152, 0.0722])


def _curve(x, gamma: float):
    """Tone curve on 0-1: gamma for the picture, black stays black."""
    x = np.asarray(x, float)
    lifted = x ** (1 / gamma)
    return x + (lifted - x) * np.clip(x / _TOE, 0, 1) if gamma > 1 else lifted


def _apply(rgb: np.ndarray, look: dict) -> np.ndarray:
    """What look_vf() does, on an array of 0-1 pixels."""
    rgb = _curve(np.clip(rgb * look["gain"], 0, 1), look["gamma"])
    luma = (rgb @ _LUMA)[..., None]
    chroma = (rgb.max(-1) - rgb.min(-1))[..., None]
    v = look["vibrance"]
    return np.clip(luma + (rgb - luma) * (1 + v * (1 - np.sign(v) * chroma)), 0, 1)


def read_small(path: Path) -> np.ndarray | None:
    """A frame as 240x135 pixels, 0-1; None when it cannot be read."""
    from PIL import Image
    try:
        with Image.open(path) as im:
            im.draft("RGB", (480, 270))
            return np.asarray(im.convert("RGB").resize((240, 135)), float) / 255
    except OSError:
        return None


def is_dark(rgb: np.ndarray | None) -> bool:
    """Night, a tunnel, or nothing to see at all."""
    if rgb is None:
        return True
    luma = rgb @ _LUMA
    return bool(luma.mean() < 0.14 or np.percentile(luma, 95) < 0.4)


def _measure(path: Path) -> dict | None:
    """Pixels of road and vegetation in a frame; None for night, tunnels and
    frames without road."""
    rgb = read_small(path)
    if is_dark(rgb):
        return None
    luma = rgb @ _LUMA
    top, low = rgb.max(-1), rgb.min(-1)
    road = ((top - low) < 0.16 * top) & (luma > 0.2) & (luma < 0.8)
    road[:len(road) // 2] = False
    if road.sum() < 0.03 * road.size:
        return None
    r, g, b = np.moveaxis(rgb, -1, 0)
    green = (g > 1.15 * b) & (g >= 0.95 * r) & (luma > 0.08) & (luma < 0.8)
    return {"road": np.median(rgb[road], 0), "all": rgb[luma > 0.2][::41],
            "green": rgb[green][::7] if green.sum() > 0.01 * green.size else None}


def _saturation(rgb: np.ndarray, part: float = 50) -> float:
    return float(np.percentile(1 - rgb.min(-1) / (rgb.max(-1) + 1e-6), part))


def match_cameras(frames: dict[str, list[dict]]) -> dict[str, dict]:
    """{camera: look} that makes the cameras meet: grey asphalt, as bright as with
    the brightest camera and vegetation as rich as with the richest one, both
    within what looks natural. frames: _measure() results of each camera."""
    frames = {c: f for c, f in frames.items() if len(f) >= _MIN_FRAMES}
    if len(frames) < 2:
        return {}
    road = {c: np.median([x["road"] for x in f], 0) for c, f in frames.items()}
    target = np.clip(max(r @ _LUMA for r in road.values()), *np.divide(_ROAD_LUMA, 255))
    looks, greens, sat = {}, {}, {}
    for c, r in road.items():
        gain = np.clip((r @ _LUMA) / r, 1 - _GAIN, 1 + _GAIN)
        gain /= (gain * r) @ _LUMA / (r @ _LUMA)
        gamma = float(np.clip(np.log(r @ _LUMA) / np.log(target), *_GAMMA))
        looks[c] = {"gain": [round(float(g), 3) for g in gain], "gamma": round(gamma, 3),
                    "vibrance": 0.0}
        green = [x["green"] for x in frames[c] if x["green"] is not None]
        if len(green) >= _MIN_FRAMES:
            greens[c] = green
            sat[c] = float(np.median([_saturation(_apply(g, looks[c])) for g in green]))
    if sat:
        want = float(np.clip(max(sat.values()), *_GREEN_SAT))
        tries = np.arange(_VIBRANCE[0], _VIBRANCE[1] + 1e-6, 0.05)
        for c, green in greens.items():
            every = np.concatenate([x["all"] for x in frames[c]])
            limit = max(_RICHEST, _saturation(_apply(every, looks[c]), 95) + 0.01)
            off = {}
            for v in tries:
                look = {**looks[c], "vibrance": v}
                if v <= 0 or _saturation(_apply(every, look), 95) <= limit:
                    off[v] = abs(np.median([_saturation(_apply(g, look)) for g in green]) - want)
            looks[c]["vibrance"] = round(float(min(off, key=off.get)), 2) + 0.0
    return looks


def camera_map(work_dir: Path) -> dict[str, str]:
    """{recording: camera} written by Analyze."""
    try:
        with open(Path(work_dir) / "_autoframe/camera_sources.csv", newline="") as f:
            return {r["source"]: r["camera"] for r in csv.DictReader(f)}
    except (OSError, KeyError):
        return {}


def _project_config(work_dir: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    for f in (Path(__file__).parent.parent / "config.ini", work_dir / "config.ini"):
        try:
            cp.read(f)
        except configparser.Error:
            pass
    return cp


def camera_looks(work_dir: Path, log=lambda line: None, cache: Path | None = None) -> dict[str, dict]:
    """{camera: look} of a project, measured on the frames of Analyze and kept in
    camera_looks.json until the next one. Empty with [color_correct]
    match_cameras = false, or fewer than two cameras to match. Phones are left alone.
    cache: another file to keep them in, for callers that must not write to projects."""
    work_dir = Path(work_dir)
    cp, auto = _project_config(work_dir), work_dir / "_autoframe"
    if not cp.getboolean("color_correct", "match_cameras", fallback=True):
        return {}
    scores = next((p for n in ("scene_scores_allcam.csv", "scene_scores.csv")
                   if (p := auto / n).exists()), None)
    camera_of = camera_map(work_dir)
    try:
        key = [_VERSION, scores.name, round(scores.stat().st_mtime, 3), scores.stat().st_size,
               dict(cp.items("cam_offsets")) if cp.has_section("cam_offsets") else {}]
    except (OSError, AttributeError):
        return {}
    phones = {c.strip().lower() for c in
              cp.get("music_driven", "phone_cameras", fallback="phone").split(",")}
    cameras = {c for c in camera_of.values() if c.lower() not in phones}
    if len(cameras) < 2:
        return {}
    cache = cache or auto / "camera_looks.json"
    try:
        saved = json.loads(cache.read_text())
        looks = saved["looks"] if saved["key"] == key else None
    except (OSError, ValueError, KeyError, TypeError):
        looks = None
    if looks is None:
        looks = match_cameras(_daylight_frames(work_dir, scores, camera_of, cameras, cp))
        try:
            part = cache.with_suffix(".tmp")
            part.write_text(json.dumps({"key": key, "looks": looks}, indent=1))
            part.replace(cache)
        except OSError:
            pass
    if not looks:
        log("  Colour: too few daylight frames with road to match the cameras, left as they are")
    for c, k in sorted(looks.items()):
        log(f"  Colour {c}: midtones x{k['gamma']:.2f} (gamma)  "
            f"white balance R{k['gain'][0]:.2f} G{k['gain'][1]:.2f} B{k['gain'][2]:.2f}  "
            f"vibrance {k['vibrance']:+.2f}")
    return looks


def _daylight_frames(work_dir, scores, camera_of, cameras, cp) -> dict[str, list[dict]]:
    """_measure() of every usable frame per camera; only those recorded together
    with another camera when there are enough of them."""
    from gps_index import recording_times
    offsets = {}
    for k, v in (cp.items("cam_offsets") if cp.has_section("cam_offsets") else ()):
        try:
            offsets[k] = float(v)
        except ValueError:
            pass
    begun = recording_times(work_dir, camera_of, offsets, log=lambda line: None)
    shots = []
    with open(scores, newline="") as f:
        for r in csv.DictReader(f):
            source = source_of(r["scene"])
            if is_photo(r["scene"]) or camera_of.get(source) not in cameras:
                continue
            path = next((p for n in ("_f1", "_f0", "_f2", "") if (
                p := work_dir / "_autoframe/frames" / f"{r['scene']}{n}.jpg").exists()), None)
            if path:
                at = r.get("offset_sec")
                shots.append((camera_of[source], path,
                              begun[source] + float(at) if at and source in begun else None))
    with ThreadPoolExecutor(8) as pool:
        found = [(c, t, m) for (c, _, t), m in
                 zip(shots, pool.map(_measure, [s[1] for s in shots])) if m]
    paired: dict[str, list[dict]] = {}
    times = {c: np.array([t for k, t, _ in found if k != c and t is not None]) for c in cameras}
    for c, t, m in found:
        if t is not None and len(times[c]) and np.abs(times[c] - t).min() < _PAIR_SEC:
            paired.setdefault(c, []).append(m)
    return {c: paired[c] if len(paired.get(c, ())) >= _MIN_FRAMES
            else [m for k, _, m in found if k == c] for c in cameras}


# Tone mapping leaves HDR brighter and richer than the photos of the same phone;
# this brings it close to them.
_HDR_LOOK = {"gain": [1, 1, 1], "gamma": 0.68, "vibrance": -0.25}


def sdr_vf(path: str, ffprobe: str = "ffprobe") -> str:
    """Filters that turn an HDR recording (HLG, PQ) into BT.709, '' for all others.
    First in every chain that decodes a recording or a clip cut from it."""
    if not picture_info(str(path), ffprobe)[2].endswith(" hdr"):
        return ""
    return f"format=yuv420p10le,tonemapx=tonemap=bt2390:format=yuv420p10le:range=tv,{look_vf(_HDR_LOOK)},{_BACK_TO_YUV}"


def look_vf(look: dict | None) -> str:
    """ffmpeg filters of a look, '' for none. In 10 bits, so the sky does not band."""
    if not look:
        return ""
    r, g, b = look["gain"]
    parts = [f"colorchannelmixer=rr={r}:gg={g}:bb={b}"]
    if look["gamma"] != 1:
        x = np.array([0, .02, .05, .075, .1, .15, .22, .32, .45, .6, .8, 1])
        parts.append("curves=interp=pchip:all='" + " ".join(
            f"{a:g}/{y:.4f}" for a, y in zip(x, _curve(x, look["gamma"]))) + "'")
    if look["vibrance"]:
        parts.append(f"vibrance=alternate=1:intensity={look['vibrance']}:rlum={_LUMA[0]}:glum={_LUMA[1]}:blum={_LUMA[2]}")
    return "format=gbrp10le," + ",".join(parts)


# Ends every chain; made of parts described differently, a film would show some of
# them too dark or too pale: players go by the description of the first one.
STANDARD = "format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
_TO_STANDARD = "out_color_matrix=bt709:out_range=tv"
_BACK_TO_YUV = f"scale={_TO_STANDARD},{STANDARD}"


# ── The frame ─────────────────────────────────────────────────────────────────

@lru_cache(maxsize=4096)
def picture_info(path: str, ffprobe: str = "ffprobe") -> tuple[int, int, str]:
    """(width, height, "matrix range") as displayed, with " hdr" added for HLG and PQ;
    (0, 0, "") on failure."""
    try:
        if Path(path).suffix.lower() not in VIDEO_EXTS:
            from PIL import Image
            with Image.open(path) as im:
                turned = im.getexif().get(0x0112, 1) in (5, 6, 7, 8)
                return (*(im.size[::-1] if turned else im.size), "")
        r = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,color_space,color_range,color_transfer:stream_side_data=rotation", "-of", "json", path],
            capture_output=True, text=True, timeout=10)
        s = json.loads(r.stdout)["streams"][0]
        turned = any(abs(int(d.get("rotation", 0))) % 180 == 90 for d in s.get("side_data_list", ()))
        size = (s["width"], s["height"])
        return (*(size[::-1] if turned else size),
                f"{s.get('color_space', 'unknown')} {s.get('color_range', 'unknown')}"
                + (" hdr" if s.get("color_transfer") in ("arib-std-b67", "smpte2084") else ""))
    except (OSError, ValueError, LookupError, subprocess.SubprocessError):
        return 0, 0, ""


def to_standard(path: str, look: dict | None) -> str:
    """Colours alone, at the size of the source; '' when there is nothing to change."""
    colours = ",".join(p for p in (sdr_vf(path), look_vf(look)) if p)
    return f"{colours},{_BACK_TO_YUV}" if colours else ""


def shot_vf(path: str, width: int, height: int, look: dict | None = None, crop: bool = False,
            sliders: str = "", exact: str = "", tag: str = "") -> str:
    """
    Whole filter chain of one shot: colours, frame, exact length, sliders. A picture
    that does not fill the frame gets a blurred, darker copy of itself behind it;
    crop cuts it to the frame instead.
    tag: makes the inner labels unique when several chains share a filter graph.
    """
    w, h, colours = picture_info(path)
    out = _TO_STANDARD
    if colours.startswith("unknown") and h >= 720:
        out += ":in_color_matrix=bt709"          # ffmpeg would assume BT.601
    first = "".join(p + "," for p in (sdr_vf(path), look_vf(look)) if p)
    if crop:
        body = f"{first}scale={width}:{height}:{out}:force_original_aspect_ratio=increase,crop={width}:{height}"
    elif not w or abs(w * height / (h * width) - 1) < 0.01:
        body = (f"{first}scale={width}:{height}:{out}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    else:
        sw, sh = width // 16 * 2, height // 16 * 2          # blurred small, so it costs little
        a, b, back = (f"{n}{tag}" for n in ("fa", "fb", "fbg"))
        body = (f"{first}split[{a}][{b}];"
                f"[{a}]scale={sw}:{sh}:{out}:force_original_aspect_ratio=increase,crop={sw}:{sh},"
                f"format=yuv420p,gblur=sigma={sh / 27:.1f},eq=brightness=-0.08:saturation=0.9,"
                f"scale={width}:{height}:flags=bicubic[{back}];"
                f"[{b}]scale={width}:{height}:{out}:force_original_aspect_ratio=decrease:"
                f"force_divisible_by=2,format=yuv420p[{b}x];"
                f"[{back}][{b}x]overlay=(W-w)/2:(H-h)/2")
    return ",".join(p for p in (body, "setsar=1", STANDARD, exact, sliders) if p)
