#!/usr/bin/env python3
"""
pipeline.py — Python orchestrator replacing autoframe.sh.
Called from webapp/server.py as an async generator.

Usage (server.py):
    async for line in pipeline.run(params, work_dir):
        emit(line)
"""

import asyncio
import configparser
import fcntl
import json
import math
import os
import pandas as pd
import random
import re
import signal
import sys
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import AsyncIterator, Optional

import picture
from media_probe import picture_and_sound
from scene_id import source_of

def _ts() -> str:
    return datetime.now().strftime("[%H:%M:%S]")

_GPU_LOCK_FILE = Path("/tmp/ai-autoedit-gpu.lock")

SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR    = SCRIPT_DIR.parent


# ── Config helpers ────────────────────────────────────────────────────────────

def _load_cfg(work_dir: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser()
    cp.read([str(APP_DIR / "config.ini"), str(work_dir / "config.ini")])
    return cp

def _s(cp, sec, key, fb=""):     return cp.get(sec, key, fallback=fb)
def _f(cp, sec, key, fb=0.0):    return cp.getfloat(sec, key, fallback=fb)
def _i(cp, sec, key, fb=0):      return cp.getint(sec, key, fallback=fb)


# ── Subprocess helpers ────────────────────────────────────────────────────────


async def _probe_duration(path: Path, ffprobe: str) -> float | None:
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "quiet", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    try:
        return float(out.strip())
    except Exception:
        return None


async def _probe_video_duration(path: Path, ffprobe: str) -> float | None:
    """Return video stream duration (not container duration).
    Falls back to container duration if video stream has no duration tag."""
    proc = await asyncio.create_subprocess_exec(
        ffprobe, "-v", "quiet", "-select_streams", "v:0",
        "-show_entries", "stream=duration",
        "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    try:
        return float(out.strip())
    except Exception:
        return await _probe_duration(path, ffprobe)


async def _reap(proc) -> None:
    """Terminate a subprocess — and its whole process group when it leads one
    (start_new_session=True) — that outlived its awaiting coroutine."""
    if proc.returncode is not None:
        return
    try:
        _pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    # killpg only when the child leads its own group; otherwise it shares the
    # webapp's group and killpg would take down the server itself.
    _own_group = _pgid == proc.pid
    try:
        if _own_group:
            os.killpg(_pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except BaseException:
        try:
            if _own_group:
                os.killpg(_pgid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass


async def _stream(proc):
    """Yield raw stdout lines; kill the subprocess if the consumer is cancelled."""
    try:
        async for raw in proc.stdout:
            yield raw
        await proc.wait()
    finally:
        await _reap(proc)


async def _run(cmd: list, cwd=None, env=None) -> tuple[int, str]:
    """Run command, return (returncode, combined output)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(cwd) if cwd else None,
        env=env,
        start_new_session=True,
    )
    try:
        out, _ = await proc.communicate()
    except BaseException:
        await _reap(proc)
        raise
    return proc.returncode, out.decode("utf-8", errors="replace")


def _check_ffmpeg_stage(ret: int, out: str, name: str, produced: Path) -> None:
    """Raise unless a ffmpeg stage actually produced usable output — used by
    the intro/outro/fade/concat postprocess chains (both music-driven and
    classic) before they delete the original `highlight` (2026-10-06 audit:
    a failed merge used to still delete it, with no fallback left)."""
    if ret != 0 or not produced.exists() or produced.stat().st_size == 0:
        raise RuntimeError(
            f"postprocess stage '{name}' failed (code {ret}) — "
            f"original highlight kept untouched: {out.strip()[-300:]}")


async def _probe_json(ffprobe: str, *args: str) -> dict:
    _, out = await _run([ffprobe, "-v", "quiet", *args, "-of", "json"])
    try:
        return json.loads(out)
    except ValueError:
        return {}


def _frame_plan(pts: list[Fraction], keys: list[bool]) -> tuple[list[int], list[int]]:
    """How ffmpeg's re-encode would lay the frames of a stream-copied film out.
    pts are in frames. Clips joined without re-encoding overlap by a frame here
    and there; ffmpeg drops as many, never fills gaps. Returns (indices to drop,
    positions of the kept frames). Only the last frames of a clip are dropped,
    because nothing refers to them."""
    positions, drop, nxt = [], set(), 0
    for i, x in enumerate(pts):
        if x - nxt + 1 <= -0.6:
            last = max(k for k in range(i + 1) if keys[k]) - 1
            while last in drop:
                last -= 1
            if last < 0 or keys[last]:
                raise ValueError("cannot drop overlapping frames")
            drop.add(last)
            continue
        if x > nxt:
            nxt = round(x)
        positions.append(nxt)
        nxt += 1
    return sorted(drop), positions


async def _fade_only_edges(src: Path, out: Path, dur: float, fade_dur: float,
                           ffmpeg: str, ffprobe: str, enc: list, hwaccel: list) -> str:
    """Re-encode only the opening and the ending of the picture and copy the rest.
    No sound. Returns a log line; raises when it cannot be done exactly."""
    from media_probe import expr_sum
    info = await _probe_json(
        ffprobe, "-select_streams", "v:0", "-show_entries",
        "stream=index,codec_name,time_base,r_frame_rate:packet=pts,dts,flags", str(src))
    st = info["streams"][0]
    fps, tb = Fraction(st["r_frame_rate"]), Fraction(st["time_base"])
    packets = info["packets"]
    if (st["index"] != 0 or st["codec_name"] != "h264"
            or any(p["pts"] != p["dts"] for p in packets)):
        raise ValueError("unexpected stream layout")
    times = [p["pts"] * tb for p in packets]
    keys = ["K" in p["flags"] for p in packets]
    first_tail = max((i for i, t in enumerate(times) if keys[i] and t <= dur - fade_dur), default=0)
    end_head = next((i for i, t in enumerate(times) if keys[i] and t >= fade_dur), len(times))
    if not 0 < end_head < first_tail:
        raise ValueError("no suitable keyframes")
    drop, positions = _frame_plan([t * fps for t in times], keys)
    head_end, tail_start = times[end_head], times[first_tail]
    # Dropped before encoding in the edges, as packets in the copied part.
    drop_head = [i for i in drop if i < end_head]
    drop_mid  = [i - len(drop_head) for i in drop if end_head <= i < first_tail]
    drop_tail = [i - first_tail for i in drop if i >= first_tail]
    # Seek and inpoint must not land before the keyframe, outpoint not after it.
    up   = lambda t: f"{math.ceil(t * 1_000_000) / 1_000_000:.6f}"
    down = lambda t: f"{math.floor(t * 1_000_000) / 1_000_000:.6f}"

    head, tail = out.with_name("fade_head.mp4"), out.with_name("fade_tail.mp4")
    parts = out.with_name("fade_parts.txt")
    try:
        for part, seek, frames, dropped, fade in (
            (head, [], end_head, drop_head, f"fade=t=in:st=0:d={fade_dur}"),
            (tail, ["-ss", up(tail_start)], len(times) - first_tail, drop_tail,
             f"fade=t=out:st={dur - fade_dur - float(tail_start):.3f}:d={fade_dur}"),
        ):
            ret, log = await _run([
                ffmpeg, *hwaccel, *seek, "-i", str(src), "-map", "0:v:0", "-vf",
                f"select='not({expr_sum([f'eq(n,{i})' for i in dropped])})',{fade}",
                "-fps_mode", "passthrough", "-frames:v", str(frames - len(dropped)), *enc, "-bf", "0",
                "-map_metadata", "-1", str(part), "-y", "-loglevel", "error"])
            _check_ffmpeg_stage(ret, log, part.stem, part)
        parts.write_text(
            f"file '{head}'\n"
            f"file '{src}'\ninpoint {up(head_end)}\noutpoint {down(tail_start)}\n"
            f"file '{tail}'\n")
        # Times follow from the frame number, so nothing depends on the joins.
        gaps = [f"gte(N,{n})*{b - a - 1}" for n, (a, b)
                in enumerate(zip(positions, positions[1:]), 1) if b - a > 1]
        frame = f"{fps.denominator}/{fps.numerator}/TB"
        ts = f"round(({expr_sum(gaps)}+N)*{frame})"
        noise = f"noise=drop='{expr_sum([f'eq(n,{i})' for i in drop_mid])}'," if drop_mid else ""
        ret, log = await _run([
            ffmpeg, "-f", "concat", "-safe", "0", "-i", str(parts),
            "-map", "0:v:0", "-c:v", "copy", "-map_metadata", "-1",
            "-bsf:v", f"{noise}setts=ts='{ts}':duration='{frame}'",
            str(out), "-y", "-loglevel", "error"])
        _check_ffmpeg_stage(ret, log, "fade-join", out)
        got = int((await _probe_json(ffprobe, "-select_streams", "v:0", "-show_entries",
                                     "stream=nb_frames", str(out)))["streams"][0]["nb_frames"])
        if got != len(positions):
            raise ValueError(f"{got} frames instead of {len(positions)}")
    finally:
        for f in (head, tail, parts):
            f.unlink(missing_ok=True)
    return (f"fade: re-encoded {float(head_end):.1f}s + {dur - float(tail_start):.1f}s, "
            f"copied {float(tail_start - head_end):.1f}s")


async def _fade_highlight(src: Path, out: Path, dur: float, fade_dur: float,
                          ffmpeg: str, ffprobe: str, enc: list, hwaccel: list) -> str:
    """Picture of the highlight with a fade in and out. Returns a log line."""
    try:
        return await _fade_only_edges(src, out, dur, fade_dur, ffmpeg, ffprobe, enc, hwaccel)
    except (ValueError, LookupError, TypeError, RuntimeError) as e:
        reason = str(e)
    ret, log = await _run([
        ffmpeg, *hwaccel, "-i", str(src), "-map", "0:v:0", "-vf",
        f"fade=t=in:st=0:d={fade_dur},fade=t=out:st={dur - fade_dur:.3f}:d={fade_dur}",
        *enc, "-bf", "0", "-map_metadata", "-1", str(out), "-y", "-loglevel", "quiet"])
    _check_ffmpeg_stage(ret, log, "fade-highlight", out)
    return f"fade: re-encoded the whole film ({reason})"


async def _has_audio(path: Path, ffprobe: str) -> bool:
    info = await _probe_json(ffprobe, "-select_streams", "a", "-show_entries", "stream=index", str(path))
    return bool(info.get("streams"))


async def _join_cards(intro: Path, film: Path, outro: Path, sound: Path, out: Path,
                      card_sec: Fraction, ffmpeg: str, ffprobe: str) -> None:
    """Title card + film + end card. The parts hold only pictures, so every one starts
    where the last frame of the previous one ends. The sound of `sound` starts with the film."""
    film_sec = await _probe_video_duration(film, ffprobe) or 0.0
    parts = out.with_name("final_concat.txt")
    parts.write_text(f"file '{intro}'\nduration {float(card_sec):.6f}\n"
                     f"file '{film}'\nduration {film_sec:.6f}\n"
                     f"file '{outro}'\n")
    cmd = [ffmpeg, "-f", "concat", "-safe", "0", "-i", str(parts)]
    if await _has_audio(sound, ffprobe):
        cmd += ["-i", str(sound), "-filter_complex",
                f"[1:a]aresample=48000:first_pts=0,adelay={round(card_sec * 48000)}S:all=1,"
                f"apad,atrim=end={float(2 * card_sec) + film_sec:.6f}[a]",
                "-map", "0:v", "-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    try:
        ret, log = await _run([*cmd, "-c:v", "copy", "-movflags", "+faststart",
                               str(out), "-y", "-loglevel", "error"])
        _check_ffmpeg_stage(ret, log, "final-concat", out)
    finally:
        parts.unlink(missing_ok=True)


def _music_mix_cmd(ffmpeg: str, src: Path, music: str, out: Path, dur: float,
                   music_ss: float, music_vol: float, cam_vol: float,
                   fade_start: float, fade_dur: float) -> list[str]:
    """Put music under the film. cam_vol 0: music only."""
    music_f = f"[1:a]volume={music_vol},afade=t=out:st={fade_start:.2f}:d={fade_dur:.1f}"
    if cam_vol > 0:
        # Joined AAC tracks overlap, which leaves more samples than time; aresample
        # cuts the surplus out. amix takes its clock from the first input, which has
        # to be the music.
        mix = (f"[0:a]aresample=async=1:min_hard_comp=0.001:first_pts=0,volume={cam_vol}[cam];"
               f"{music_f}[mus];"
               f"[mus][cam]amix=inputs=2:duration=longest:normalize=0[aout]")
    else:
        mix = f"{music_f}[aout]"
    return [ffmpeg, "-y", "-i", str(src),
            "-ss", str(music_ss), "-t", str(dur + 0.5), "-i", str(music),
            "-filter_complex", mix, "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-t", str(dur), str(out)]


# ── Output naming ─────────────────────────────────────────────────────────────

def _output_name(work_dir: Path) -> str:
    """Derive a human-friendly base name from work_dir.
    Strips BROWSE_ROOT prefix, then replaces '/' with '-'.
    E.g. /data/2025/04-Grecja/04.21 → '2025-04-Grecja-04.21'
    """
    browse_root = Path(os.environ.get("BROWSE_ROOT", str(Path.home())))
    try:
        rel = work_dir.resolve().relative_to(browse_root.resolve())
    except ValueError:
        rel = Path(work_dir.name)
    name = str(rel).replace("/", "-").strip("-")
    return name or work_dir.name


# ── Versioning helper ─────────────────────────────────────────────────────────

def _next_version(path: Path) -> Path:
    """Return path with -vNN suffix, e.g. highlight-v01.mp4."""
    parent, ext = path.parent, path.suffix
    base = re.sub(r'-v\d+$', '', path.stem)
    nums = [
        int(m.group(1))
        for f in parent.glob(f"{base}-v*{ext}")
        if (m := re.match(rf'^{re.escape(base)}-v(\d+)$', f.stem))
    ]
    return parent / f"{base}-v{max(nums, default=0) + 1:02d}{ext}"


# ── Post-processing (intro/outro + rename + preview) ─────────────────────────

def _card_picture(work_dir: Path, scene: str | None, frame: Path, w, h, crop: bool = False) -> str:
    """Filters that show a frame of a scene as the shots of its camera look."""
    camera = picture.camera_map(work_dir).get(source_of(scene or ""))
    return picture.shot_vf(str(frame), int(w), int(h), crop=crop,
                           look=picture.camera_looks(work_dir).get(camera))


async def apply_postprocess(
    work_dir:  Path,
    highlight: Path,
    params:    dict,
) -> AsyncIterator[str]:
    """
    Apply intro/outro, mix music (from music_info.json), rename to output name, generate preview.
    Yields log lines. Called after music_driven.py completes.
    highlight: path to the rendered video (video-only, no music yet).
    """
    cp       = _load_cfg(work_dir)
    auto_dir = work_dir / _s(cp, "paths", "work_subdir", "_autoframe")

    ffmpeg  = os.path.expanduser(_s(cp, "paths", "ffmpeg",  "ffmpeg"))
    ffprobe = os.path.expanduser(_s(cp, "paths", "ffprobe", "ffprobe"))
    font    = os.path.expanduser(_s(cp, "intro_outro", "font",
                                    "~/fonts/Caveat-Bold.ttf"))

    resolution   = _s(cp, "video", "resolution",  "3840:2160")
    framerate    = _s(cp, "video", "framerate",   "60")
    nvenc_cq     = _s(cp, "video", "nvenc_cq",    "18")
    nvenc_preset = _s(cp, "video", "nvenc_preset", "p5")
    x264_crf     = _s(cp, "video", "x264_crf",    "15")
    x264_preset  = _s(cp, "video", "x264_preset", "fast")

    intro_dur   = _s(cp, "intro_outro", "duration",          "3")
    fade_dur    = float(_s(cp, "intro_outro", "fade_duration", "1"))
    outro_text  = _s(cp, "intro_outro", "outro_text",        "Editing powered by AI")
    fsize_title = _s(cp, "intro_outro", "font_size_title",   "120")
    fsize_sub   = _s(cp, "intro_outro", "font_size_subtitle","96")
    fsize_outro = _s(cp, "intro_outro", "font_size_outro",   "60")

    # Detect NVENC — a real encode, not just `-encoders` listing the codec
    # name (2026-10-06: a broken driver left it listed while every actual
    # encode failed with cuInit CUDA_ERROR_UNKNOWN).
    from media_probe import probe_nvenc
    nvenc_ok, nvenc_err = await asyncio.to_thread(probe_nvenc, ffmpeg)
    if nvenc_ok:
        vid_codec   = "h264_nvenc"
        vid_quality = ["-rc", "vbr", "-cq", nvenc_cq, "-b:v", "0", "-preset", nvenc_preset]
        hwaccel     = ["-hwaccel", "cuda"]
    else:
        if nvenc_err:
            print(f"[apply_postprocess] NVENC probe failed, using libx264: {nvenc_err}", flush=True)
        vid_codec   = "libx264"
        vid_quality = ["-crf", x264_crf, "-preset", x264_preset]
        hwaccel     = []

    no_intro = bool(params.get("no_intro", False))
    title    = str(params.get("title") or _output_name(work_dir))
    hl_dur   = await _probe_video_duration(highlight, ffprobe) or 0.0
    final: Path | None = None

    if not no_intro:
        yield ""
        yield f"{_ts()} Adding intro/outro..."

        # Best frame from scores CSV
        _frames_dir = auto_dir / "frames"
        best_frame  = None
        for _csv in [auto_dir / "scene_scores.csv", auto_dir / "scene_scores_allcam.csv"]:
            if _csv.exists():
                try:
                    _df = pd.read_csv(_csv)
                    _best = _df.iloc[0]["scene"]
                    best_frame = next(
                        (p for p in [
                            _frames_dir / f"{_best}_f1.jpg",
                            _frames_dir / f"{_best}_f0.jpg",
                            _frames_dir / f"{_best}.jpg",
                        ] if p.exists()),
                        None
                    )
                    if best_frame:
                        break
                except Exception:
                    pass
        if best_frame is None:
            _all = sorted(_frames_dir.glob("*.jpg"))
            best_frame = _all[0] if _all else None

        if best_frame is None:
            yield "  ⚠ No frame for intro card — skipping intro/outro"
        else:
            # Try to extract a full-res frame from the original clip (autocut/) instead
            # of using the low-res 640px gallery thumbnail.
            _best_scene = None
            for _csv in [auto_dir / "scene_scores.csv", auto_dir / "scene_scores_allcam.csv"]:
                if _csv.exists():
                    try:
                        _best_scene = pd.read_csv(_csv).iloc[0]["scene"]
                        break
                    except Exception:
                        pass
            if _best_scene:
                _clip_file = auto_dir / "autocut" / f"{_best_scene}.mp4"
                if _clip_file.exists():
                    _hq_frame = auto_dir / "intro_hq_frame.jpg"
                    _probe = await asyncio.create_subprocess_exec(
                        ffprobe, "-v", "quiet", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(_clip_file),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    )
                    _pdur, _ = await _probe.communicate()
                    _cdur = float(_pdur.decode().strip() or "0")
                    if _cdur > 0:
                        _fproc = await asyncio.create_subprocess_exec(
                            ffmpeg, "-ss", f"{_cdur * 0.5:.3f}", "-i", str(_clip_file),
                            "-vframes", "1", "-vf", picture.sdr_vf(str(_clip_file), ffprobe) or "null",
                            "-q:v", "2", str(_hq_frame), "-y", "-loglevel", "quiet",
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                        )
                        await _fproc.wait()
                        if _hq_frame.exists():
                            best_frame = _hq_frame
                            yield "  intro: using full-res frame from source clip"

            # Use configured resolution (music-driven clips are normalised to it)
            w, h = resolution.split(":")

            title_parts = title.split("\n")
            line1 = title_parts[0] if title_parts else ""
            line2 = " ".join(title_parts[1:]) if len(title_parts) > 1 else ""
            fade_out_st = float(intro_dur) - fade_dur
            card_frames = round(float(intro_dur) * Fraction(framerate))

            intro_mp4 = auto_dir / "intro.mp4"
            outro_mp4 = auto_dir / "outro.mp4"
            hl_faded  = auto_dir / "highlight_faded.mp4"
            final     = auto_dir / "highlight_final.mp4"

            yield "  intro/outro [1/3] intro card..."
            _crop_map = dict(cp.items("cam_crop_16x9")) if cp.has_section("cam_crop_16x9") else {}
            _use_intro_crop = bool(_crop_map) and all(
                v.strip() in ("1", "true", "yes") for v in _crop_map.values()
            )
            vf_intro = (
                f"{_card_picture(work_dir, _best_scene, best_frame, w, h, _use_intro_crop)},"
                f"drawtext=text='{line1}':fontfile={font}:fontsize={fsize_title}:"
                f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2-80:"
                f"shadowcolor=black:shadowx=4:shadowy=4,"
                f"drawtext=text='{line2}':fontfile={font}:fontsize={fsize_sub}:"
                f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2+60:"
                f"shadowcolor=black:shadowx=4:shadowy=4,"
                f"fade=t=in:st=0:d={fade_dur},fade=t=out:st={fade_out_st:.3f}:d={fade_dur}"
            )
            _ret, _out = await _run([
                ffmpeg, "-loop", "1", "-i", str(best_frame), "-vf", vf_intro,
                "-c:v", vid_codec, *vid_quality, "-pix_fmt", "yuv420p", "-r", framerate,
                "-bf", "0", "-frames:v", str(card_frames), "-map_metadata", "-1",
                str(intro_mp4), "-y", "-loglevel", "quiet",
            ])
            _check_ffmpeg_stage(_ret, _out, "intro", intro_mp4)

            yield "  intro/outro [2/3] fading highlight..."
            yield "  " + await _fade_highlight(
                highlight, hl_faded, hl_dur, fade_dur, ffmpeg, ffprobe,
                ["-c:v", vid_codec, *vid_quality, "-pix_fmt", "yuv420p"], hwaccel)

            yield "  intro/outro [3/3] outro + merge..."
            vf_outro = (
                f"drawtext=text='{outro_text}':fontfile={font}:fontsize={fsize_outro}:"
                f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2:"
                f"shadowcolor=gray:shadowx=2:shadowy=2,{picture.STANDARD},"
                f"fade=t=in:st=0:d={fade_dur},fade=t=out:st={fade_out_st:.3f}:d={fade_dur}"
            )
            _ret, _out = await _run([
                ffmpeg, "-f", "lavfi",
                "-i", f"color=c=black:s={w}x{h}:d={intro_dur}:r={framerate}",
                "-vf", vf_outro,
                "-c:v", vid_codec, *vid_quality, "-pix_fmt", "yuv420p", "-r", framerate,
                "-bf", "0", "-frames:v", str(card_frames), "-map_metadata", "-1",
                str(outro_mp4), "-y", "-loglevel", "quiet",
            ])
            _check_ffmpeg_stage(_ret, _out, "outro", outro_mp4)

            await _join_cards(intro_mp4, hl_faded, outro_mp4, highlight, final,
                              card_frames / Fraction(framerate), ffmpeg, ffprobe)

            # Only delete the original once `final` is confirmed good.
            highlight.unlink(missing_ok=True)
            hl_faded.unlink(missing_ok=True)
            intro_mp4.unlink(missing_ok=True)
            outro_mp4.unlink(missing_ok=True)

            final_dur = await _probe_duration(final, ffprobe) or 0
            yield f"  Final: {int(final_dur//60)}:{int(final_dur%60):02d} ({final_dur:.1f}s)"

    # Rename to output name (work_dir/YYYY-MM-Place-DD-vNN.mp4)
    src = final or highlight
    if src and src.exists():
        _music_info_path = auto_dir / "music_info.json"
        if _music_info_path.exists():
            try:
                _mi       = json.loads(_music_info_path.read_text())
                _mpath    = _mi.get("music_path", "")
                _mss      = float(_mi.get("music_ss", 0))
                _mvol     = float(_mi.get("music_vol", 0.7))
                
                # Load actual volume settings from config
                _orig_vol = _f(cp, "music", "original_volume", 0.25)
                # Ensure values are within sanity range
                _mvol     = max(0.0, min(2.0, _mvol))
                _orig_vol = max(0.0, min(2.0, _orig_vol))

                if _mpath and Path(_mpath).exists():
                    yield ""
                    yield f"{_ts()} Mixing music (music={_mvol:.2f}, cam={_orig_vol:.2f})..."
                    _vdur      = await _probe_duration(src, ffprobe) or 0.0
                    _outro_dur = float(intro_dur)
                    _fade_dur  = _f(cp, "music", "fade_out_duration", _outro_dur)
                    _fst       = max(0.0, _vdur - _outro_dur)
                    _mout      = src.with_name(src.stem + "_withmusic.mp4")

                    # Camera audio is included only when original_volume > 0 AND
                    # the video actually has an audio stream.
                    _has_cam_audio = await _has_audio(src, ffprobe)
                    _mix_ret, _mix_err = await _run(_music_mix_cmd(
                        ffmpeg, src, _mpath, _mout, _vdur, _mss, _mvol,
                        _orig_vol if _has_cam_audio else 0.0, _fst, _fade_dur))
                    if _mix_ret == 0 and _mout.exists():
                        src.unlink(missing_ok=True)
                        src = _mout
                        _music_info_path.unlink(missing_ok=True)
                        yield f"  Music mixed: {_vdur:.1f}s, fade at {_fst:.1f}s"
                    else:
                        _mout.unlink(missing_ok=True)  # never leave a partial file
                        yield f"  ⚠ Music mix failed — continuing without music"
            except Exception as _me:
                yield f"  ⚠ Music mix error: {_me}"

        out_name = _output_name(work_dir)
        out_path = _next_version(work_dir / f"{out_name}.mp4")
        src.rename(out_path)
        yield f"  → {out_path.name}"

        # Detect output resolution to decide on upscale + preview
        _out_h = 0
        try:
            _ph = await asyncio.create_subprocess_exec(
                ffprobe, "-v", "quiet", "-show_entries", "stream=height",
                "-of", "csv=p=0", str(out_path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            _ph_out, _ = await _ph.communicate()
            _out_h = int(next((l for l in _ph_out.decode().splitlines() if l.strip()), "0"))
        except Exception:
            pass

        # 4K upscale for YouTube: only when source < 4K and enabled in config
        _upscale_4k = _s(cp, "video", "upscale_4k", "true").lower() in ("1", "true", "yes")
        if _upscale_4k and 0 < _out_h < 2160:
            _yt_out = out_path.with_name(out_path.stem + "_yt4k.mp4")
            yield ""
            yield "Upscaling to 4K for YouTube..."
            # Use scale_cuda when NVENC available (stays on GPU), fall back to CPU scale
            if vid_codec == "h264_nvenc":
                _up_cmd = [
                    ffmpeg, "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
                    "-i", str(out_path),
                    "-vf", "scale_cuda=3840:2160:interp_algo=lanczos",
                    "-c:v", "h264_nvenc", "-rc", "vbr", "-cq", nvenc_cq,
                    "-b:v", "0", "-preset", nvenc_preset,
                    "-c:a", "copy", "-movflags", "+faststart",
                    str(_yt_out), "-y",
                ]
            else:
                _up_cmd = [
                    ffmpeg, "-i", str(out_path),
                    "-vf", "scale=3840:2160:flags=lanczos",
                    "-c:v", "libx264", "-crf", x264_crf, "-preset", x264_preset,
                    "-c:a", "copy", "-movflags", "+faststart",
                    str(_yt_out), "-y",
                ]
            _ret, _out = await _run(_up_cmd)
            if _ret == 0 and _yt_out.exists() and _yt_out.stat().st_size > 0:
                yield f"  ✓ {_yt_out.name}"
            else:
                # Existence alone doesn't mean success — ffmpeg with -y
                # creates/truncates the file immediately and writes
                # progressively, so a failed encode can still leave a
                # partial file behind that looks "done" to a size-blind
                # exists() check (2026-10-06 audit).
                _yt_out.unlink(missing_ok=True)
                yield f"  ⚠ 4K upscale failed (code {_ret}): {_out.strip()[-300:]}"

        # Preview: only needed for 4K output (1080p is already web-playable)
        if _out_h >= 2160:
            yield ""
            yield "Generating preview..."
            _prev_out = out_path.with_name(out_path.stem + "_preview.mp4")
            if vid_codec == "h264_nvenc":
                _prev_cmd = [
                    ffmpeg, *hwaccel, "-i", str(out_path),
                    "-vf", "scale=-2:1080",
                    "-c:v", "h264_nvenc", "-b:v", "15M", "-maxrate", "20M", "-bufsize", "30M",
                    "-preset", "p4", "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart", str(_prev_out), "-y",
                ]
            else:
                _prev_cmd = [
                    ffmpeg, "-i", str(out_path),
                    "-vf", "scale=-2:1080",
                    "-c:v", "libx264", "-crf", "20", "-preset", "fast",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart", str(_prev_out), "-y",
                ]
            _ret, _out = await _run(_prev_cmd)
            if _ret == 0 and _prev_out.exists() and _prev_out.stat().st_size > 0:
                yield f"  ✓ {_prev_out.name}"
            else:
                _prev_out.unlink(missing_ok=True)
                yield f"  ⚠ Preview failed (code {_ret}): {_out.strip()[-300:]}"
    else:
        yield "  ⚠ No output file to rename"

    yield ""
    yield "✓ DONE"


# ── Main pipeline ─────────────────────────────────────────────────────────────

import csv as _csv_mod

def _read_scene_times(csv_dir: Path) -> dict[str, tuple[float, float]]:
    """{scene: (start, length)} in seconds from scenedetect's *-Scenes.csv."""
    times: dict[str, tuple[float, float]] = {}
    for csv_f in csv_dir.glob("*-Scenes.csv"):
        stem = csv_f.stem[:-len("-Scenes")]
        try:
            df = pd.read_csv(csv_f)
            if "Scene Number" not in df.columns:
                df = pd.read_csv(csv_f, skiprows=1)
            for _, row in df.iterrows():
                times[f"{stem}-scene-{int(row['Scene Number']):03d}"] = (
                    round(float(row["Start Time (seconds)"]), 3),
                    round(float(row["Length (seconds)"]), 2))
        except Exception:
            continue
    return times


def _write_scene_offsets(scores_csv: Path, times: dict[str, tuple[float, float]]) -> None:
    """Set offset_sec of the scenes in times; other rows (photos, 360) keep theirs."""
    if not scores_csv.exists():
        return
    df = pd.read_csv(scores_csv)
    starts = df["scene"].map(lambda s: times.get(s, (None,))[0]).astype(float)
    df["offset_sec"] = starts.fillna(df["offset_sec"]) if "offset_sec" in df.columns else starts
    df.to_csv(scores_csv, index=False)


def _back_cam_sources(cam_src_csv: Path, main_cam: str) -> set[str]:
    """Return set of source stems that belong to non-main cameras."""
    if not main_cam or not cam_src_csv.exists():
        return set()
    with open(cam_src_csv) as _f:
        return {r["source"] for r in _csv_mod.DictReader(_f)
                if r.get("camera") != main_cam}


async def _run_mood_score_if_needed(
    scores_csv: Path, auto_dir: Path, work_dir: Path,
    safe_env: dict, mood_enabled: bool,
) -> list[str]:
    """Run mood_score.py when action_score column is missing from CSV.
    Returns log lines to stream to the client."""
    if not mood_enabled or not scores_csv.exists():
        return []
    try:
        import pandas as _mpd
        _cols = _mpd.read_csv(scores_csv, nrows=1).columns.tolist()
        if "action_score" in _cols:
            return []
    except Exception:
        return []
    lines: list[str] = ["  Mood scoring (cached embeddings)..."]
    mood_env = {
        **safe_env,
        "OUTPUT_CSV":      str(scores_csv),
        "EMBEDDINGS_FILE": str(auto_dir / "scene_embeddings.npz"),
    }
    allcam = auto_dir / "scene_scores_allcam.csv"
    if allcam.exists():
        mood_env["OUTPUT_CSV_ALLCAM"] = str(allcam)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(SCRIPT_DIR / "mood_score.py"),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=str(work_dir), env=mood_env,
        start_new_session=True,
    )
    async for _raw in _stream(proc):
        _l = _raw.decode("utf-8", errors="replace").rstrip()
        if _l:
            lines.append(f"  {_l}")
    return lines


async def estimate(params: dict, work_dir: Path) -> dict:
    """
    Run select_scenes.py with DRY_RUN=1 and return
    { scenes, duration_sec, main_scenes, cam_ratio, threshold }.
    Updates analyze_result.json in the auto_dir.
    """
    cp          = _load_cfg(work_dir)
    threshold   = float(params.get("threshold") or _f(cp, "scene_selection", "threshold",        0.148))
    max_scene   = float(params.get("max_scene") or _f(cp, "scene_selection", "max_scene_sec",    10))
    per_file    = float(params.get("per_file")  or _f(cp, "scene_selection", "max_per_file_sec", 45))
    min_gap     = float(params.get("min_gap_sec") or _f(cp, "scene_selection", "min_gap_sec",    0))
    _raw_cams   = params.get("cameras") or []
    if isinstance(_raw_cams, str):
        _raw_cams = [c.strip() for c in _raw_cams.split(",") if c.strip()]
    if not _raw_cams:
        _ca = str(params.get("cam_a") or "")
        _cb = str(params.get("cam_b") or "")
        _raw_cams = [c for c in [_ca, _cb] if c]
    cam_a       = _raw_cams[0] if _raw_cams else ""
    work_subdir = _s(cp, "paths", "work_subdir", "_autoframe")
    auto_dir    = work_dir / work_subdir
    allcam_csv  = auto_dir / "scene_scores_allcam.csv"
    scores_csv  = allcam_csv if allcam_csv.exists() else auto_dir / "scene_scores.csv"

    if not scores_csv.exists():
        return {}

    safe_env = {k: v for k, v in os.environ.items()
                if k not in ("ANTHROPIC_API_KEY", "LAST_FM_API_KEY")}
    _cam_offsets = params.get("cam_offsets") or {}
    if isinstance(_cam_offsets, str):
        try:
            import json as _json_tmp; _cam_offsets = _json_tmp.loads(_cam_offsets)
        except Exception:
            _cam_offsets = {}
    dry_env = {
        **safe_env,
        "SCENES_DIR":        str(auto_dir / "autocut") + "/",
        "TRIMMED_DIR":       str(auto_dir / "trimmed") + "/",
        "OUTPUT_CSV":        str(scores_csv),
        "OUTPUT_LIST":       str(auto_dir / "selected_scenes.txt"),
        "CAM_SOURCES":       str(auto_dir / "camera_sources.csv"),
        "CSV_DIR":           str(auto_dir / "csv"),
        "AUDIO_CAM":         cam_a,
        "MANUAL_OVERRIDES":  str(auto_dir / "manual_overrides.json"),
        "EMBEDDINGS_FILE":   str(auto_dir / "scene_embeddings.npz"),
        "DUPLICATES_FILE":   str(auto_dir / "scene_duplicates.json"),
        "DRY_RUN":           "1",
        **({"MIN_GAP_SEC": str(min_gap)} if min_gap > 0 else {}),
        **({"CAM_OFFSETS": json.dumps(_cam_offsets)} if _cam_offsets else {}),
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(SCRIPT_DIR / "select_scenes.py"),
        str(threshold), str(max_scene), str(per_file),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=str(work_dir), env=dry_env,
    )
    out, _ = await proc.communicate()
    lines = out.decode("utf-8", errors="replace").splitlines()

    if proc.returncode != 0:
        import logging as _log
        _log.warning("estimate() select_scenes.py exited %d:\n%s", proc.returncode, "\n".join(lines[-20:]))

    scenes, dur, main = None, None, None
    for ln in lines:
        m = re.search(r'^Selected:\s*(\d+)', ln)
        if m: scenes = int(m.group(1))
        m = re.search(r'^Total:.*\(([\d.]+)s\)', ln) or re.search(r'^Total:\s*([\d.]+)s', ln)
        if m: dur = float(m.group(1))
        m = re.search(r'Main cam \([^)]+\):\s*(\d+)\s*scenes', ln)
        if m: main = int(m.group(1))

    cam_ratio = round(scenes / main, 4) if (scenes and main and main > 0) else 1.0

    if not dur:
        import logging as _log
        _log.warning("estimate() returned 0 duration (threshold=%.4f). Output:\n%s",
                     threshold, "\n".join(lines[-30:]))

    result = {
        "scenes":       scenes or 0,
        "duration_sec": round(dur, 1) if dur is not None else 0,
        "main_scenes":  main if main is not None else (scenes or 0),
        "cam_ratio":    cam_ratio,
        "threshold":    threshold,
    }

    # Update analyze_result.json
    ar_path = auto_dir / "analyze_result.json"
    try:
        ar = json.loads(ar_path.read_text()) if ar_path.exists() else {}
        ar.update({
            "auto_threshold":         threshold,
            "estimated_scenes":       result["scenes"],
            "estimated_duration_sec": result["duration_sec"],
            "estimated_main_scenes":  result["main_scenes"],
            "cam_ratio":              cam_ratio,
        })
        ar_path.write_text(json.dumps(ar, indent=2))
    except Exception:
        pass

    return result


async def find_threshold_iter(params: dict, work_dir: Path, target_sec: float):
    """
    Async generator — yields progress dicts for each binary-search iteration,
    then a final dict with done=True.
    Each progress dict: {iteration, total, threshold, duration_sec, done=False}
    Final dict: {done=True, threshold, duration_sec, scenes, main_scenes, cam_ratio} or {done=True, error=...}
    """
    MAX_ITER = 12
    lo, hi = 0.0, 1.0
    best: dict | None = None
    best_diff = float("inf")

    for i in range(MAX_ITER):
        mid = round((lo + hi) / 2, 4)
        r = await estimate({**params, "threshold": mid}, work_dir)
        if not r:
            yield {"done": True, "error": "No scores CSV — run analysis first"}
            return
        dur = r.get("duration_sec", 0)
        if dur > 0:
            diff = abs(dur - target_sec)
            if diff < best_diff:
                best_diff = diff
                best = r
        yield {"iteration": i + 1, "total": MAX_ITER, "threshold": mid,
               "duration_sec": dur, "done": False}
        if dur > target_sec:
            lo = mid   # too long → raise threshold
        else:
            hi = mid   # too short → lower threshold

    if best:
        yield {**best, "done": True}
    else:
        yield {"done": True, "error": "No result"}


def _params_id(saved: str, *values) -> str:
    """Hash of scan parameters; `saved` itself when it was made of the same numbers,
    whichever way they were written then (4 or 4.0)."""
    import hashlib
    from itertools import product
    forms = product(*([f"{float(v):g}", str(float(v))] for v in values))
    ids = [hashlib.sha256(":".join(f).encode()).hexdigest() for f in forms]
    return saved if saved in ids else ids[0]


def _scan_id(backbone: str, cameras) -> str:
    """Identity of the frame scores of a CLIP-first scan."""
    import hashlib
    return hashlib.sha256(f"{backbone}|{','.join(sorted(cameras))}".encode()).hexdigest()


def _scanned_cameras(scan_id: str, backbone: str, folders: list[str]) -> set[str] | None:
    """Which cameras the scan with this identity covered; None = it was made with
    another backbone, or a camera folder is gone since."""
    from itertools import combinations
    folders = sorted(folders)[:12]
    return next((set(cams) for n in range(len(folders) + 1) for cams in combinations(folders, n)
                 if _scan_id(backbone, cams) == scan_id), None)


def _forget_other_sources(auto_dir: Path, keep: set[str]) -> int:
    """Delete what a scan made of any recording not in keep, 360 clips aside.
    Returns the number of clips."""
    from scene_id import is_photo, source_of
    ours, clips = _i360_protected(auto_dir), 0
    for folder in ("autocut", "frames", "trimmed", "frame_raw_scores", "selected_peaks"):
        for f in (auto_dir / folder).glob("*.*"):
            scene = re.sub(r"_(f\d+|t[\d.]+|enc)$", "", f.stem)
            if source_of(scene) not in keep and scene not in ours and not is_photo(scene):
                f.unlink()
                clips += folder == "autocut"
    return clips


def _i360_protected(auto_dir: Path) -> set:
    """Scenes owned by the Insta360 360° scan (insta360_scan.py manifest).
    Cleanup below rebuilds clips/frames from normal sources only — deleting
    these would silently destroy externally stitched 360 clips."""
    try:
        import insta360_scan as _i360
        return _i360.protected_scenes(auto_dir)
    except Exception:
        return set()


async def run(params: dict, work_dir: Path,
              analyze_only: bool = False,
              selected_track: Optional[str] = None) -> AsyncIterator[str]:
    """
    Async generator yielding log lines.
    Raises RuntimeError on unrecoverable errors.
    """
    cp      = _load_cfg(work_dir)

    # ── Parameters ────────────────────────────────────────────────────────────
    threshold   = float(params.get("threshold")  or _f(cp, "scene_selection", "threshold",        0.148))
    max_scene   = float(params.get("max_scene")  or _f(cp, "scene_selection", "max_scene_sec",    10))
    per_file    = float(params.get("per_file")   or _f(cp, "scene_selection", "max_per_file_sec", 45))
    min_gap_r   = float(params.get("min_gap_sec") or _f(cp, "scene_selection", "min_gap_sec",     0))
    no_intro    = bool(params.get("no_intro",  False))
    no_music    = bool(params.get("no_music",  False))
    clip_first  = bool(params.get("clip_first", True))
    # cameras: ordered list, first = audio cam; falls back to legacy cam_a/cam_b
    _raw_cams = params.get("cameras") or []
    if isinstance(_raw_cams, str):
        _raw_cams = [c.strip() for c in _raw_cams.split(",") if c.strip()]
    if not _raw_cams:
        _ca = str(params.get("cam_a") or "")
        _cb = str(params.get("cam_b") or "")
        _raw_cams = [c for c in [_ca, _cb] if c]
    cameras = _raw_cams
    cam_a   = cameras[0] if cameras else ""  # first cam = audio source
    _cam_no_trim_raw = params.get("cam_no_trim") or {}
    no_trim_cams = {c for c, v in _cam_no_trim_raw.items() if v}
    cameras_scan = [c for c in cameras if c not in no_trim_cams]
    # Single source of truth (2026-10-10, was duplicated 3x as _is_dual_cs/
    # _is_dual/_score_all with identical logic, independently): 2+ cameras
    # configured always scores all of them, score_all_cams is the opt-in for
    # a single declared camera. Frame extraction below did NOT check this at
    # all — it unconditionally dropped back-cam scenes in traditional mode,
    # silently making the dual-cam SCORE_ALL_CAMS env var downstream a no-op
    # (back-cam frames never existed for clip_score.py to score — confirmed
    # on a real project: camera_sources.csv + autocut/ had both cameras,
    # scene_scores.csv/scene_scores_allcam.csv had zero back-cam rows).
    _score_all_cams = bool(cameras and len(cameras) > 1) or bool(params.get("score_all_cams"))
    music_genre  = str(params.get("music_genre")  or "")
    music_artist = str(params.get("music_artist") or "")
    music_files_filter = params.get("music_files") or []

    # Music dir: explicit param > config.ini > default
    _md = str(params.get("music_dir") or "")
    music_dir = Path(os.path.expanduser(_md)) if _md else \
                Path(os.path.expanduser(_s(cp, "music", "dir", "~/music")))

    # Title
    title = str(params.get("title") or "")
    if not title:
        parts = work_dir.parts
        year  = next((p for p in parts if re.match(r"^\d{4}$", p)), "")
        trip  = ""
        if year and year in parts:
            idx = parts.index(year)
            if idx + 1 < len(parts):
                raw  = parts[idx + 1]
                trip = re.sub(r"^\d+[-.]?", "", raw).replace("-", " ").strip()
        title = f"{year}\n{trip}" if trip else year

    # Paths
    ffmpeg      = os.path.expanduser(_s(cp, "paths", "ffmpeg",  "ffmpeg"))
    ffprobe     = os.path.expanduser(_s(cp, "paths", "ffprobe", "ffprobe"))
    font        = os.path.expanduser(_s(cp, "intro_outro", "font",
                                        "~/fonts/Caveat-Bold.ttf"))
    work_subdir = _s(cp, "paths", "work_subdir", "_autoframe")

    # Video settings
    resolution    = _s(cp, "video", "resolution",   "3840:2160")
    framerate     = _s(cp, "video", "framerate",    "60")
    audio_bitrate = _s(cp, "video", "audio_bitrate","192k")
    nvenc_cq      = _s(cp, "video", "nvenc_cq",     "18")
    nvenc_preset  = _s(cp, "video", "nvenc_preset",  "p5")
    x264_crf      = _s(cp, "video", "x264_crf",     "15")
    x264_preset   = _s(cp, "video", "x264_preset",  "fast")

    # Scene detection
    sd_threshold = str(params.get("sd_threshold") or _s(cp, "scene_detection", "threshold",    "20"))
    _sdm_raw     = str(params.get("sd_min_scene")  or _s(cp, "scene_detection", "min_scene_len","8s"))
    sd_min_scene = _sdm_raw if _sdm_raw.endswith("s") else _sdm_raw + "s"

    # Intro/outro
    intro_dur    = _s(cp, "intro_outro", "duration",         "3")
    fade_dur     = float(_s(cp, "intro_outro", "fade_duration", "1"))
    outro_text   = _s(cp, "intro_outro", "outro_text",       "Editing powered by AI")
    fsize_title  = _s(cp, "intro_outro", "font_size_title",  "120")
    fsize_sub    = _s(cp, "intro_outro", "font_size_subtitle","96")
    fsize_outro  = _s(cp, "intro_outro", "font_size_outro",  "60")

    # Music
    music_fade = float(_s(cp, "music", "fade_out_duration", "3"))
    music_vol  = _s(cp, "music", "music_volume",   "0.7")
    orig_vol   = _s(cp, "music", "original_volume","0.3")

    # ── Setup dirs ────────────────────────────────────────────────────────────
    auto_dir = work_dir / work_subdir
    for d in ["autocut", "frames", "csv", "trimmed"]:
        (auto_dir / d).mkdir(parents=True, exist_ok=True)

    # ── Detect encoder ────────────────────────────────────────────────────────
    # Real encode, not just `-encoders` listing the codec name (2026-10-06:
    # a broken driver left it listed while every actual encode failed with
    # cuInit CUDA_ERROR_UNKNOWN).
    from media_probe import probe_nvenc
    nvenc_ok, nvenc_err = await asyncio.to_thread(probe_nvenc, ffmpeg)
    if nvenc_ok:
        vid_codec   = "h264_nvenc"
        vid_quality = ["-rc", "vbr", "-cq", nvenc_cq, "-b:v", "0", "-preset", nvenc_preset]
        hwaccel     = ["-hwaccel", "cuda"]
        yield f"[DBG] encoder: h264_nvenc  hwaccel: cuda  cq: {nvenc_cq}  preset: {nvenc_preset}"
    else:
        vid_codec   = "libx264"
        vid_quality = ["-crf", x264_crf, "-preset", x264_preset]
        hwaccel     = []
        if nvenc_err:
            yield f"[DBG] NVENC probe failed, using libx264: {nvenc_err}"
        yield f"[DBG] encoder: libx264  hwaccel: none  crf: {x264_crf}  preset: {x264_preset}"

    # ── Header ────────────────────────────────────────────────────────────────
    title_line1 = title.split("\n")[0]
    yield f"Threshold: {threshold}  Max scene: {max_scene}s  Per file: {per_file}s  Title: {title_line1}"
    yield ""

    # ── [1/6] Find source files ───────────────────────────────────────────────
    def _is_source(f: Path) -> bool:
        n = f.name.lower()
        if not any(n.endswith(e) for e in (".mp4", ".mov", ".mts", ".m2ts", ".mkv", ".avi")):
            return False
        return not n.startswith("highlight") and not n.endswith(".lrv")

    if cameras:
        source_files = sorted(
            f for cam in cameras
            for f in (work_dir / cam).iterdir()
            if _is_source(f)
        )
    else:
        source_files = sorted(f for f in work_dir.iterdir() if _is_source(f))

    yield f"[1/6] Found {len(source_files)} source files"

    if not source_files:
        raise RuntimeError(f"No MP4 files found in {work_dir}")

    # 360 clips from before they had names of their own, first of all: what comes
    # next must not take them for clips of the camera they share a name with.
    import insta360_scan as _i360n
    _lock360 = _i360n.acquire_lock(auto_dir)
    if _lock360 is None:
        raise RuntimeError("A 360 scan is running for this project — analyze it again when it is done")
    try:
        for _line in await asyncio.to_thread(_i360n.rename_old_clips, work_dir):
            yield _line
    finally:
        _i360n.release_lock(_lock360)

    if cameras:
        cam_csv = auto_dir / "camera_sources.csv"
        with open(cam_csv, "w") as fh:
            fh.write("source,camera\n")
            for sf in source_files:
                matched = next((cam for cam in cameras if f"/{cam}/" in str(sf)), cameras[-1])
                fh.write(f"{sf.stem},{matched}\n")
        yield f"  {len(cameras)}-cam: {' / '.join(cameras)}"

    # ── GPS index + auto-weight — before the scan, which reads gps_weight ─────
    _gps_index: Optional[dict] = None   # None = detection failed
    _gps_detected = False
    try:
        from gps_index import build_gps_index
        _gps_exiftool = cp.get("paths", "exiftool", fallback="exiftool")
        yield "  GPS: scanning source files…"
        _loop = asyncio.get_running_loop()
        _gps_log: asyncio.Queue = asyncio.Queue()
        _gps_task = _loop.run_in_executor(None, lambda: build_gps_index(
            work_dir, exiftool=_gps_exiftool, ffprobe=ffprobe,
            log=lambda m: _loop.call_soon_threadsafe(_gps_log.put_nowait, m)))
        _gps_task.add_done_callback(lambda _: _gps_log.put_nowait(None))
        while (_line := await _gps_log.get()) is not None:
            yield _line
        _gps_index = await _gps_task
        if not _gps_index:
            yield "  GPS: no GPS data found"
        _gps_detected = any(_pt.get("speed_kmh", 0) > 0
                            for _sf in source_files
                            for _pt in _gps_index.get(_sf.stem, {}).get("track", []))
        if _gps_detected and cp.getfloat("scene_selection", "gps_weight", fallback=0.0) == 0.0:
            _GPS_AUTO_WEIGHT = 0.35
            _local_cp = configparser.ConfigParser()
            _local_cfg = work_dir / "config.ini"
            if _local_cfg.exists():
                _local_cp.read(str(_local_cfg))
            if not _local_cp.has_section("scene_selection"):
                _local_cp.add_section("scene_selection")
            _local_cp.set("scene_selection", "gps_weight", str(_GPS_AUTO_WEIGHT))
            with open(_local_cfg, "w") as _cfg_fh:
                _local_cp.write(_cfg_fh)
            yield f"  GPS auto-enabled: gps_weight={_GPS_AUTO_WEIGHT} saved to config"
    except Exception as _gps_err:
        yield f"  GPS detection skipped: {_gps_err}"

    # ── [2/6]–[5/6] Scene extraction + CLIP scoring ──────────────────────────
    if clip_first:
        # ── CLIP-first mode: dense scan → peaks → clip extraction ─────────────
        import hashlib as _hashlib
        _safe_env_cs = {k: v for k, v in os.environ.items()
                        if k not in ("ANTHROPIC_API_KEY", "LAST_FM_API_KEY")}
        _cam_src_csv = auto_dir / "camera_sources.csv"

        # Determine which phase of clip_scan is needed based on 3-tier hash
        _p_interval = str(params.get("clip_scan_interval") or 3)
        _p_gap      = str(params.get("clip_scan_min_gap")  or 30)
        _p_dur      = str(params.get("clip_scan_clip_dur") or 8)

        # Raw frame scores and embeddings are model-specific.  Include the
        # requested CLIP-first backbone in the cache identity so changing it
        # cannot reuse scores produced by another embedding space.
        _scan_model = cp.get("clip_scan", "model",
                             fallback="ViT-SO400M-16-SigLIP2-384")
        _scan_pretrained = cp.get("clip_scan", "pretrained", fallback="webli")
        # The scanned-camera set is part of the identity too: toggling a
        # camera's no-trim flag changes WHICH files were scanned, and the
        # no-trim clip reuses the "-clip-001" name of a scan clip, so stale
        # caches would silently keep the old behaviour.
        _scan_backbone = f"{_scan_model}|{_scan_pretrained}"
        _h_model_cur = _scan_id(_scan_backbone, cameras_scan)

        _f_interval = auto_dir / "clip_interval.hash"
        _f_gap      = auto_dir / "clip_gap.hash"
        _f_params   = auto_dir / "clip_scan_params.hash"
        _f_model    = auto_dir / "clip_scan_model.hash"

        # Prompts are part of the raw-score identity (see decision chain).
        _h_prompts_cur_cf = _hashlib.sha256(
            (params.get("positive", "") + "\n---\n" + params.get("negative", "")).encode()
        ).hexdigest()
        _f_prompts_cf = auto_dir / "scores_prompts.hash"
        _h_prompts_prev_cf = _f_prompts_cf.read_text().strip() if _f_prompts_cf.exists() else ""

        _h_interval_prev = _f_interval.read_text().strip() if _f_interval.exists() else ""
        _h_gap_prev      = _f_gap.read_text().strip()      if _f_gap.exists()      else ""
        _h_params_prev   = _f_params.read_text().strip()   if _f_params.exists()   else ""
        _h_model_prev    = _f_model.read_text().strip()    if _f_model.exists()    else ""

        _h_interval_cur = _params_id(_h_interval_prev, _p_interval)
        _h_gap_cur      = _params_id(_h_gap_prev, _p_interval, _p_gap)
        _h_params_cur   = _params_id(_h_params_prev, _p_interval, _p_gap, _p_dur)

        _clip_files       = list((auto_dir / "autocut").glob("*-clip-*.mp4"))
        _frame_files      = list((auto_dir / "frames").glob("*.jpg"))
        _clips_exist      = bool(_clip_files)
        _frames_exist     = bool(_frame_files)
        # Detect incomplete extraction: if scores CSV exists but clip count is far below CSV rows
        if _clips_exist:
            _scores_csv_path = auto_dir / "scene_scores.csv"
            if _scores_csv_path.exists():
                try:
                    with open(_scores_csv_path) as _sf:
                        _csv_rows = sum(1 for _ in _sf) - 1
                    if len(_clip_files) < _csv_rows * 0.5:
                        _clips_exist = False
                        yield f"  Warning: {len(_clip_files)} clips vs {_csv_rows} in CSV — forcing full rescan"
                except Exception:
                    pass
        # Detect incomplete frame extraction: frames should be ~= clip count
        if _clips_exist and _frames_exist and len(_frame_files) < len(_clip_files) * 0.5:
            _frames_exist = False
            yield f"  Warning: {len(_frame_files)} frames vs {len(_clip_files)} clips — forcing frame re-extraction"
        _raw_scores_exist = bool(list((auto_dir / "frame_raw_scores").glob("*.json"))) \
                            if (auto_dir / "frame_raw_scores").exists() else False
        _peaks_exist      = bool(list((auto_dir / "selected_peaks").glob("*.json"))) \
                            if (auto_dir / "selected_peaks").exists() else False

        # Cache coverage: reextract/reselect skip files without cached peaks /
        # raw scores entirely, so those phases are only safe when the cache
        # covers EVERY source file. Partial cache → phase "all" (clip_scan's
        # per-file cache still skips GPU for the already-scanned files).
        _src_stems   = {f.stem for f in source_files
                        if not cameras or f.parent.name in cameras_scan}
        _peaks_stems = {p.stem for p in (auto_dir / "selected_peaks").glob("*.json")} \
                       if (auto_dir / "selected_peaks").exists() else set()
        _raw_stems   = {p.stem for p in (auto_dir / "frame_raw_scores").glob("*.json")} \
                       if (auto_dir / "frame_raw_scores").exists() else set()
        _peaks_cover = bool(_src_stems) and _src_stems <= _peaks_stems
        _raw_cover   = bool(_src_stems) and _src_stems <= _raw_stems

        def _clips_missing() -> int:
            """Clips the last scan chose that are no longer on disk."""
            names = []
            for _stem in _src_stems & _peaks_stems:
                try:
                    _saved = json.loads((auto_dir / "selected_peaks" / f"{_stem}.json").read_text())
                    names += [_pk["clip_name"] for _pk in _saved["peaks"]]
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            there = {p.stem for p in _clip_files}
            return sum(n not in there for n in names)

        def _chosen_with_floor() -> int:
            """Recordings whose clips were chosen when a score below 0 kept a moment out."""
            n = 0
            for _stem in _src_stems & _peaks_stems & _raw_stems:
                try:
                    _saved, _raw = (json.loads((auto_dir / d / f"{_stem}.json").read_text())
                                    for d in ("selected_peaks", "frame_raw_scores"))
                    n += "floor" not in _saved and min(_raw["scores"], default=0.0) < 0
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            return n

        _missing = _floored = 0
        _scanned_before = _scanned_cameras(
            _h_model_prev, _scan_backbone,
            [d.name for d in work_dir.iterdir() if d.is_dir() and d != auto_dir]) if _h_model_prev else None
        if _scanned_before is None:
            # A full scan must really rescore frames: clip_scan's resume logic
            # intentionally reuses per-file raw/peak JSON, so remove those
            # model-bound caches before launching it.
            for _cache_dir in (auto_dir / "frame_raw_scores", auto_dir / "selected_peaks"):
                if _cache_dir.exists():
                    for _cache_file in _cache_dir.glob("*.json"):
                        _cache_file.unlink(missing_ok=True)
            yield "  CLIP model changed (or model hash missing) — invalidating frame scores"
            _scan_phase = "all"
        elif _h_prompts_prev_cf and _h_prompts_cur_cf != _h_prompts_prev_cf:
            # Prompt text is baked into raw frame scores. Rescoring via
            # clip_score.py would mix embedding spaces (wrong backbone) and
            # drop offset_sec — a fresh scan with the scan backbone is the
            # only correct path.
            for _cache_dir in (auto_dir / "frame_raw_scores", auto_dir / "selected_peaks"):
                if _cache_dir.exists():
                    for _cache_file in _cache_dir.glob("*.json"):
                        _cache_file.unlink(missing_ok=True)
            yield "  Prompts changed — full rescan with the scan backbone"
            _scan_phase = "all"
        elif _h_model_prev != _h_model_cur:
            # Other cameras, same model: clip_scan's per-file caches keep the
            # recordings of a camera that was scanned before and still is.
            _kept_cams = _scanned_before & set(cameras_scan)
            _n_gone = _forget_other_sources(auto_dir, {f.stem for f in source_files
                                                       if f.parent.name in _kept_cams})
            yield (f"  Cameras changed — scores of {', '.join(sorted(_kept_cams)) or 'none'} kept, "
                   f"{_n_gone} clip(s) of others cleared")
            _scan_phase = "cameras"
        elif _h_interval_prev and _h_interval_cur != _h_interval_prev:
            # Interval actually changed — raw scores no longer valid
            _scan_phase = "all"
        elif not _h_interval_prev:
            # Hash files missing (first run or scan was interrupted before completing).
            # Prefer recovery from cache over wiping everything.
            # reextract never produces scene_scores.csv, so it is only a valid
            # recovery when the CSV survived — otherwise the project would be
            # left permanently CSV-less with hashes marked valid.
            if _peaks_cover and (auto_dir / "scene_scores.csv").exists():
                yield "  Hash missing — recovering from cached peaks (reextract, no GPU)"
                _scan_phase = "reextract"
            elif _raw_cover:
                yield "  Hash missing — recovering from cached raw scores (reselect)"
                _scan_phase = "reselect"
            else:
                if _peaks_exist or _raw_scores_exist:
                    yield "  Hash missing — cache incomplete, full scan (cached files skip GPU)"
                _scan_phase = "all"
        elif not _clips_exist or not _frames_exist:
            # Clips/frames cleared — recover from cache without re-scanning source videos
            if _raw_cover:
                yield "  Clips/frames missing — recovering from cached raw scores (reselect)"
                _scan_phase = "reselect"
            else:
                _scan_phase = "all"
        elif _h_gap_cur != _h_gap_prev and _raw_cover:
            _scan_phase = "reselect"
        elif _h_params_cur != _h_params_prev and _peaks_cover:
            _scan_phase = "reextract"
        elif (_h_params_cur == _h_params_prev and _clips_exist and _frames_exist
              and (auto_dir / "scene_scores.csv").exists()
              # Newly added recordings must trigger a scan — without the
              # coverage check they stayed unscanned forever (audit #6).
              and _raw_cover):
            _missing, _floored = _clips_missing(), _chosen_with_floor()
            _scan_phase = "repair" if _missing or _floored else None   # None: fully cached
        else:
            _scan_phase = "all"  # fallback

        scan_env = {
            **_safe_env_cs,
            "WORK_DIR":              str(work_dir),
            "AUTO_DIR":              str(auto_dir),
            "CAMERAS":               ",".join(cameras_scan),
            # cam_a may itself be no-trim (excluded from the scan) — then
            # no scanned clip would ever count as "main" and the main CSV
            # would hold only injected rows. Fall back to the first
            # scanned camera as the is_main reference.
            "FFMPEG":                ffmpeg,
            "FFPROBE":               ffprobe,
            "OUTPUT_CSV":            str(auto_dir / "scene_scores.csv"),
            "OUTPUT_CSV_ALLCAM":     str(auto_dir / "scene_scores_allcam.csv"),
            "CAM_SOURCES":           str(_cam_src_csv),
            "AUDIO_CAM":             (cam_a if (not cameras or cam_a in cameras_scan)
                                      else (cameras_scan[0] if cameras_scan else cam_a)),
            "CLIP_SCAN_INTERVAL_SEC":_p_interval,
            "CLIP_SCAN_CLIP_DUR_SEC":_p_dur,
            "CLIP_SCAN_MIN_GAP_SEC": _p_gap,
            **({"CLIP_BATCH_SIZE":  str(params["batch_size"])}  if params.get("batch_size")  else {}),
            **({"CLIP_NUM_WORKERS": str(params["clip_workers"])} if params.get("clip_workers") else {}),
        }

        yield ""
        if _scan_phase is None:
            scene_files = sorted((auto_dir / "autocut").glob("*.mp4"))
            _clip_count = len(scene_files)
            yield (f"[2/6] CLIP-first: params unchanged — "
                   f"{_clip_count} clips cached, skipping rescan")
        else:
            _phase_label = {
                "all":       "full scan",
                "reselect":  "re-select peaks (min_gap changed)",
                "reextract": "re-extract clips (clip_dur changed)",
                "cameras":   "recordings of new cameras",
                "repair":    ", ".join(filter(None, [
                    _missing and f"cutting {_missing} missing clip(s) again",
                    _floored and f"adding moments the old score floor left out of {_floored} recording(s)"])),
            }[_scan_phase]
            yield "[2/6] CLIP-first {} (interval={}s, clip={}s, gap={}s)...".format(
                _phase_label,
                float(params.get("clip_scan_interval") or 3),
                float(params.get("clip_scan_clip_dur") or 8),
                float(params.get("clip_scan_min_gap")  or 30),
            )
            # Full scan: clear all old clips and frames upfront
            if _scan_phase == "all":
                _prot360 = _i360_protected(auto_dir)
                _stale_clips  = [p for p in
                                 (list((auto_dir / "autocut").glob("*-scene-*.mp4")) +
                                  list((auto_dir / "autocut").glob("*-clip-*.mp4")))
                                 if p.stem not in _prot360]
                _stale_frames = [p for p in (auto_dir / "frames").glob("*.jpg")
                                 if re.sub(r'_f\d+$', '', p.stem) not in _prot360]
                if _stale_clips:
                    for _sf in _stale_clips: _sf.unlink()
                    yield f"  Cleared {len(_stale_clips)} old clip(s)"
                if _stale_frames:
                    for _sf in _stale_frames: _sf.unlink()
                    yield f"  Cleared {len(_stale_frames)} old frame(s)"
            # No camera subdirs configured (footage in project root) still needs
            # scanning — only skip when cameras exist and all are no-trim.
            _scan_enabled = bool(cameras_scan) or not cameras
            if _scan_enabled:
                scan_proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(SCRIPT_DIR / "clip_scan.py"),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    cwd=str(work_dir),
                    # "all" keeps every clip that is there and cuts only the others
                    env={**scan_env, "CLIP_SCAN_PHASE": "all" if _scan_phase in ("repair", "cameras") else _scan_phase},
                    start_new_session=True,
                )
                async for raw in _stream(scan_proc):
                    line = raw.decode("utf-8", errors="replace").rstrip()
                    if line:
                        yield f"  {line}"
            else:
                yield f"  All cameras are no-trim — skipping CLIP scan"
            scores_csv = auto_dir / "scene_scores.csv"
            # A surviving old CSV must not bless a failed child (audit #5):
            # the exit code decides, not mere file existence.
            if _scan_enabled and scan_proc.returncode != 0:
                raise RuntimeError(
                    f"CLIP scan failed (exit {scan_proc.returncode}) — "
                    f"hashes NOT updated, scores may be stale.")
            if _scan_enabled and _scan_phase != "reextract" and not scores_csv.exists():
                raise RuntimeError("CLIP scan failed — no scene_scores.csv produced.")
            scene_files = sorted((auto_dir / "autocut").glob("*.mp4"))
            yield f"  [3/6]–[5/6] skipped (CLIP-first mode)"
            yield f"  Clips: {len(scene_files)}"
            # Update hashes
            _f_interval.write_text(_h_interval_cur)
            _f_gap.write_text(_h_gap_cur)
            _f_params.write_text(_h_params_cur)
            # Hash the backbone clip_scan ACTUALLY loaded (it may have fallen
            # back), so a later successful load of the requested model is
            # seen as a change and invalidates the fallback's scores.
            _actual_f = auto_dir / "clip_scan_model.actual"
            if _actual_f.exists():
                _f_model.write_text(_scan_id(_actual_f.read_text().strip(), cameras_scan))
            else:
                _f_model.write_text(_h_model_cur)
            if _scan_phase in ("all", "reselect", "repair", "cameras"):
                # Write prompts hash — clip_scan.py scored with current prompts
                (auto_dir / "scores_prompts.hash").write_text(_hashlib.sha256(
                    (params.get("positive", "") + "\n---\n" + params.get("negative", "")).encode()
                ).hexdigest())

    # ── [2/6] Scene detection (parallel) ─────────────────────────────────────
    if clip_first:
        yield ""
        yield "[2/6]–[5/6] skipped (CLIP-first mode)"
    if not clip_first:
        yield ""
        total_detect = len(source_files)
        yield f"[2/6] Scene detection ({total_detect} files)..."

    # Invalidate CSV cache when detection params change.
    # The numbers count, not how they were written (22 or 22.0).
    def _norm_detect_sig(s: str) -> str:
        def num(part: str) -> str:
            try:
                return f"{float(part.rstrip('s')):g}"
            except ValueError:
                return part
        return "|".join(map(num, s.split("|")))
    _detect_params_sig = f"{sd_threshold}|{sd_min_scene}"
    _detect_params_file = auto_dir / "csv" / ".detect_params"
    _csv_dir = auto_dir / "csv"
    _csv_dir.mkdir(parents=True, exist_ok=True)
    _stored_sig = _detect_params_file.read_text().strip() if _detect_params_file.exists() else None
    if not clip_first and _norm_detect_sig(_stored_sig or "") != _norm_detect_sig(_detect_params_sig):
        _prot360      = _i360_protected(auto_dir)
        stale_csv     = list(_csv_dir.glob("*-Scenes.csv"))
        stale_clips   = [p for p in (auto_dir / "autocut").glob("*.mp4")
                         if p.stem not in _prot360]
        stale_frames  = [p for p in (auto_dir / "frames").glob("*.jpg")
                         if re.sub(r'_f\d+$', '', p.stem) not in _prot360]
        stale_trimmed = list((auto_dir / "trimmed").glob("*.mp4"))
        for f in stale_csv + stale_clips + stale_frames + stale_trimmed:
            f.unlink()
        # Scores reference old clip filenames → must be regenerated too
        for stale_score in [auto_dir / "scene_scores.csv", auto_dir / "scene_scores_allcam.csv",
                             auto_dir / "scores_prompts.hash",
                             auto_dir / "duration_cache.json", auto_dir / "validation_ok.txt",
                             auto_dir / "scene_embeddings.npz", auto_dir / "scene_duplicates.json"]:
            stale_score.unlink(missing_ok=True)
        msg_parts = []
        if stale_csv:     msg_parts.append(f"{len(stale_csv)} CSV(s)")
        if stale_clips:   msg_parts.append(f"{len(stale_clips)} clip(s)")
        if stale_frames:   msg_parts.append(f"{len(stale_frames)} frame(s)")
        if stale_trimmed: msg_parts.append(f"{len(stale_trimmed)} trimmed(s)")
        if msg_parts:
            yield f"  ⚠ Detect params changed — cleared {', '.join(msg_parts)}"

    def _count_csv_scenes(p: Path) -> int:
        """Count scene data rows (lines starting with a digit — excludes all headers)."""
        try:
            with open(p) as fh:
                return sum(1 for ln in fh if ln.lstrip()[:1].isdigit())
        except Exception:
            return 0

    to_detect = []
    if not clip_first:
        for sf in source_files:
            if any(f"/{c}/" in str(sf) for c in no_trim_cams):
                yield f"  ✓ {sf.name} (no-trim)"
                continue
            csv = auto_dir / "csv" / f"{sf.stem}-Scenes.csv"
            if csv.exists():
                count = _count_csv_scenes(csv)
                yield f"  ✓ {sf.name} ({count} scenes, cached)"
            else:
                to_detect.append(sf)
    # clip_first: to_detect stays empty — clip_scan already extracted clips
    if to_detect:
        # ── Auto-calibrate detect threshold on one representative file ────────
        _sample = max(to_detect, key=lambda f: f.stat().st_size)
        yield f"  Calibrating threshold on {_sample.name}..."
        _cal_threshold = int(float(sd_threshold))
        import tempfile as _tempfile, csv as _csv_cal
        for _attempt in range(3):
            _detect_s  = str(_sample)
            with _tempfile.TemporaryDirectory() as _tmpdir:
                _cp = await asyncio.create_subprocess_exec(
                    "scenedetect", "-i", _detect_s,
                    "detect-content", "--threshold", str(_cal_threshold),
                    "--min-scene-len", sd_min_scene,
                    "list-scenes", "-o", _tmpdir,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await _cp.wait()
                except BaseException:
                    await _reap(_cp)
                    raise
                _cal_csvs = list(Path(_tmpdir).glob("*-Scenes.csv"))
                _cal_durs = []
                if _cal_csvs:
                    with open(_cal_csvs[0]) as _fh:
                        _lines = _fh.readlines()
                    for _row in _csv_cal.DictReader(_lines[1:]):
                        try:
                            _cal_durs.append(float(_row["Length (seconds)"]))
                        except (KeyError, ValueError):
                            pass
            if not _cal_durs:
                break
            _micro_pct = sum(1 for d in _cal_durs if d < 5) / len(_cal_durs) * 100
            if _micro_pct > 20:
                _new = min(_cal_threshold + 8, 60)
                yield f"  {_micro_pct:.0f}% micro-scenes → threshold {_cal_threshold} → {_new}"
                _cal_threshold = _new
            else:
                break
        _cal_str = str(_cal_threshold)
        _cal_median = f"median={sorted(_cal_durs)[len(_cal_durs)//2]:.1f}s" if _cal_durs else "no scenes detected"
        if _cal_str != sd_threshold:
            yield f"  ✓ Calibrated: {sd_threshold} → {_cal_str}  ({_cal_median})"
            sd_threshold = _cal_str
            _detect_params_sig = f"{sd_threshold}|{sd_min_scene}"
        else:
            yield f"  ✓ Threshold {sd_threshold} OK  ({_cal_median}, {len(_cal_durs)} scenes)"

        workers = min(len(to_detect), int(params.get("max_detect_workers") or os.cpu_count() or 4))
        yield f"  Running {len(to_detect)} files in parallel (workers={workers})..."
        sem = asyncio.Semaphore(workers)
        completed = asyncio.Queue()

        async def _detect_one(sf):
          try:
            async with sem:
                proc = await asyncio.create_subprocess_exec(
                    "scenedetect", "-i", str(sf),
                    "detect-content", "--threshold", sd_threshold,
                    "--min-scene-len", sd_min_scene,
                    "list-scenes", "-o", str(auto_dir / "csv"),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    await proc.wait()
                except BaseException:
                    await _reap(proc)
                    raise
            csv = auto_dir / "csv" / f"{sf.stem}-Scenes.csv"
            count = max(0, sum(1 for _ in open(csv)) - 2) if csv.exists() else 0
            status = "✓" if csv.exists() else "✗"
            await completed.put(f"  {status} {sf.name}: {count} scenes")
          except asyncio.CancelledError:
            await completed.put(f"  ✗ {sf.name}: cancelled")
            raise
          except Exception as _we:
            # The consumer awaits exactly one message per worker — a crash
            # BEFORE put() hung the whole detect step (audit #30).
            await completed.put(f"  ✗ {sf.name}: {_we}")

        tasks = [asyncio.create_task(_detect_one(sf)) for sf in to_detect]
        try:
            for _ in range(len(to_detect)):
                yield await completed.get()
            await asyncio.gather(*tasks)
        except BaseException:
            # Cancellation lands on completed.get(), not on the child tasks —
            # cancel them explicitly and wait so their subprocesses get reaped.
            for _t in tasks:
                _t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    if not clip_first:
        _detect_params_file.write_text(_detect_params_sig)

    # ── Scene detection stats + threshold hint ────────────────────────────────
    _all_csv = list((auto_dir / "csv").glob("*-Scenes.csv"))
    if _all_csv and not clip_first:
        import csv as _csv_stats
        _durations = []
        for _csv_path in _all_csv:
            try:
                with open(_csv_path) as _fh:
                    _lines = _fh.readlines()
                # First line is "Timecode List:,..."; real headers are on line 2
                for _row in _csv_stats.DictReader(_lines[1:]):
                    try:
                        _durations.append(float(_row["Length (seconds)"]))
                    except (KeyError, ValueError):
                        pass
            except Exception:
                pass
        if _durations:
            _durations.sort()
            _n = len(_durations)
            _median = _durations[_n // 2]
            _micro = sum(1 for d in _durations if d < 5)
            _micro_pct = round(_micro / _n * 100)
            yield f"  Scene stats: {_n} total  median={_median:.1f}s  min={_durations[0]:.1f}s  max={_durations[-1]:.1f}s"
            if _micro_pct > 20:
                _suggested = min(int(sd_threshold) + 8, 60)
                yield f"  ⚠ {_micro_pct}% scenes < 5s (vibration noise) — try raising Detect threshold to ~{_suggested}"
            elif _n < 50 and len(source_files) > 1:
                _suggested = max(int(sd_threshold) - 8, 5)
                yield f"  ⚠ Very few scenes ({_n}) — try lowering Detect threshold to ~{_suggested}"
            else:
                yield f"  ✓ Scene distribution looks healthy"

    # ── [3/6] Split scenes (parallel) ────────────────────────────────────────
    yield ""
    total_split = len(source_files)
    split_workers = min(total_split, int(params.get("max_detect_workers") or os.cpu_count() or 8))
    if not clip_first:
        yield f"[3/6] Splitting scenes... (workers={split_workers})"

    split_sem       = asyncio.Semaphore(split_workers)
    split_queue: asyncio.Queue = asyncio.Queue()
    split_finished  = 0

    async def _split_one(sf: Path):
      try:
          nonlocal split_finished
          csv_f    = auto_dir / "csv" / f"{sf.stem}-Scenes.csv"
          expected = _count_csv_scenes(csv_f) if csv_f.exists() else 0
          existing = len(list((auto_dir / "autocut").glob(f"{sf.stem}-scene-*.mp4")))
          if not csv_f.exists():
              split_finished += 1
              await split_queue.put({"file": sf.name, "done": False, "msg": f"✗ {sf.name}: no CSV, skipping"})
              return
          if existing >= expected > 0:
              split_finished += 1
              await split_queue.put({"file": sf.name, "done": False, "msg": f"✓ {sf.name} ({existing} scenes, cached)"})
              return
          async with split_sem:
              proc = await asyncio.create_subprocess_exec(
                  "scenedetect", "-i", str(sf),
                  "load-scenes", "-i", str(csv_f),
                  "split-video", "-o", str(auto_dir / "autocut"),
                  "--filename", f"{sf.stem}-scene-$SCENE_NUMBER",
                  "--args", " ".join([*picture_and_sound(sf, ffprobe), "-c", "copy"]),
                  stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                  start_new_session=True,
              )
              try:
                  await proc.wait()
              except BaseException:
                  await _reap(proc)
                  raise
          done = len(list((auto_dir / "autocut").glob(f"{sf.stem}-scene-*.mp4")))
          split_finished += 1
          await split_queue.put({"file": sf.name, "done": False, "msg": f"✓ {sf.name} ({done} scenes)"})
      except asyncio.CancelledError:
        await split_queue.put({"file": sf.name, "done": False, "msg": f"✗ {sf.name}: cancelled"})
        raise
      except Exception as _we:
        # consumer awaits one message per file — a crash before put()
        # hung the split step (audit #30); the counter must still advance
        # or [finished/total] undercounts forever (re-audit Low #6)
        split_finished += 1
        await split_queue.put({"file": sf.name, "done": False, "msg": f"✗ {sf.name}: {_we}"})

    if not clip_first:
        split_tasks = [asyncio.create_task(_split_one(sf)) for sf in source_files]
        try:
            for _ in range(total_split):
                msg = await split_queue.get()
                yield f"  [{split_finished}/{total_split}] {msg['msg']}"
            await asyncio.gather(*split_tasks)
        except BaseException:
            for _t in split_tasks:
                _t.cancel()
            await asyncio.gather(*split_tasks, return_exceptions=True)
            raise

    if not clip_first:
        scene_files = sorted((auto_dir / "autocut").glob("*.mp4"))
    yield f"  Total: {len(scene_files)} scenes"
    if not scene_files and not no_trim_cams:
        raise RuntimeError("No scenes produced. Check source files and scenedetect output.")

    # Traditional mode never wrote duration_cache.json — that's a CLIP-first
    # (clip_scan.py) / insta360_scan.py artifact only. music_driven.py's
    # Build Timeline dry-run hard-requires it (a missing entry defaults
    # duration to 0.0, filtering the clip out entirely), so ANY
    # traditional-mode project crashed Build Timeline with "No clips
    # available for motion analysis" (confirmed on two separate projects,
    # 2026-10-10). scenedetect's own per-source Scenes.csv already has each
    # scene's "Length (seconds)" — no ffprobe needed, just collect it here.
    _scene_times = {}
    if not clip_first and scene_files:
        _scene_times = _read_scene_times(auto_dir / "csv")
        if _scene_times:
            (auto_dir / "duration_cache.json").write_text(json.dumps(
                {f"{_sc}.mp4": _len for _sc, (_, _len) in _scene_times.items()}))

    # ── [3b] Validate autocut clips, re-encode corrupt ones ──────────────────
    yield ""
    yield "[3b] Validating scene clips..."

    _val_cache = auto_dir / "validation_ok.txt"
    _val_cached = False
    try:
        if _val_cache.exists() and int(_val_cache.read_text().strip()) == len(scene_files):
            _val_cached = True
    except Exception:
        pass

    async def _clip_ok(mp4: Path) -> bool:
        proc = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", str(mp4),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        return proc.returncode == 0 and b"video" in stdout

    async def _reencode_from_source(mp4: Path) -> str:
        # CLIP-first clips (-clip-NNN): no scene CSV available — just remove and
        # let the next analyze re-extract from peaks.
        if re.search(r'-clip-\d+$', mp4.stem):
            mp4.unlink(missing_ok=True)
            for _fsuf in ("_f0.jpg", "_f1.jpg", "_f2.jpg", ".jpg"):
                (auto_dir / "frames" / (mp4.stem + _fsuf)).unlink(missing_ok=True)
            return f"  ⚠ Corrupt CLIP-first clip removed (will re-extract): {mp4.name}"
        m = re.match(r'^(.+)-scene-(\d+)$', mp4.stem)
        if not m:
            mp4.unlink(missing_ok=True)
            for _fsuf in ("_f0.jpg", "_f1.jpg", "_f2.jpg", ".jpg"):
                (auto_dir / "frames" / (mp4.stem + _fsuf)).unlink(missing_ok=True)
            return f"  ⚠ Cannot parse name, removed: {mp4.name}"
        source_stem, scene_num = m.group(1), int(m.group(2))
        scene_csv = auto_dir / "csv" / f"{source_stem}-Scenes.csv"
        if not scene_csv.exists():
            mp4.unlink(missing_ok=True)
            return f"  ⚠ No scene CSV for {source_stem}, removed: {mp4.name}"
        source_file = None
        for sf in source_files:
            if sf.stem == source_stem:
                source_file = sf
                break
        if not source_file:
            mp4.unlink(missing_ok=True)
            return f"  ⚠ Source not found for {mp4.name}, removed"
        try:
            import csv as _csv
            with open(scene_csv, newline="") as f:
                rows = list(_csv.DictReader(f))
            row = rows[scene_num - 1]
            start_sec = float(row["Start Time (seconds)"])
            end_sec   = float(row["End Time (seconds)"])
        except Exception as e:
            mp4.unlink(missing_ok=True)
            return f"  ⚠ Cannot read timestamps for {mp4.name}: {e}, removed"
        tmp = mp4.with_suffix(".reencode.mp4")
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-y", *hwaccel,
            "-ss", f"{start_sec:.3f}", "-to", f"{end_sec:.3f}",
            "-i", str(source_file), *picture_and_sound(source_file, ffprobe),
            "-c:v", vid_codec, *vid_quality,
            "-c:a", "aac", "-b:a", audio_bitrate,
            "-vf", f"scale={resolution}",
            "-r", framerate,
            str(tmp), "-loglevel", "quiet",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await proc.wait()
        except BaseException:
            await _reap(proc)
            raise
        if tmp.exists() and tmp.stat().st_size > 100_000:
            mp4.unlink(missing_ok=True)
            tmp.rename(mp4)
            return f"  ✓ Re-encoded {mp4.name} ({start_sec:.1f}s–{end_sec:.1f}s)"
        tmp.unlink(missing_ok=True)
        mp4.unlink(missing_ok=True)
        return f"  ✗ Re-encode failed for {mp4.name}, removed"

    if _val_cached:
        yield f"  ✓ Cached — {len(scene_files)} clips already validated, skipping"
    else:
        corrupt_clips = []
        total_clips = len(scene_files)
        report_every = max(1, total_clips // 10)
        for i, sf in enumerate(scene_files, 1):
            if not await _clip_ok(sf):
                corrupt_clips.append(sf)
            if i % report_every == 0 or i == total_clips:
                yield f"  [{i}/{total_clips}] checked, {len(corrupt_clips)} corrupt so far"
        if not corrupt_clips:
            yield f"  ✓ All {total_clips} clips OK"
            _val_cache.write_text(str(total_clips))
        else:
            yield f"  {len(corrupt_clips)} corrupt clip(s) — re-encoding..."
            for sf in corrupt_clips:
                yield await _reencode_from_source(sf)
            scene_files = sorted((auto_dir / "autocut").glob("*.mp4"))

    # ── [4/6] Frame extraction (parallel, batched) ───────────────────────────
    # Ensure _safe_env is defined for post-scoring code regardless of mode
    _safe_env = {k: v for k, v in os.environ.items()
                 if k not in ("ANTHROPIC_API_KEY", "LAST_FM_API_KEY")}
    yield ""
    yield "[4/6] Extracting key frames..."
    if clip_first:
        yield "  Skipped (CLIP-first mode — peak frames extracted by clip_scan)"

    # Filter to main-cam scenes only — traditional mode, single-camera case.
    # In CLIP-first mode frames are produced and pruned by clip_scan. When
    # _score_all_cams is set (2+ cameras, or the explicit opt-in) the back
    # cam IS scored, so it must not be filtered out here either — it used to
    # be unconditionally, making the dual-cam SCORE_ALL_CAMS env var further
    # down a no-op (its frames never existed to score).
    _cam_src_csv  = auto_dir / "camera_sources.csv"
    _back_srcs_fe = (_back_cam_sources(_cam_src_csv, cam_a)
                     if (not clip_first and not _score_all_cams) else set())
    if _back_srcs_fe:
        scene_files_main = [sf for sf in scene_files
                            if __import__('scene_id').source_of(sf.stem) not in _back_srcs_fe]
        if len(scene_files_main) < len(scene_files):
            yield f"  Skipping {len(scene_files) - len(scene_files_main)} back-cam scenes"
    else:
        scene_files_main = scene_files

    # Remove stale frames from previous runs that no longer have a matching
    # scene clip (traditional mode only — clip_scan manages its own frames).
    if not clip_first:
        _valid_stems = {sf.stem for sf in scene_files_main} | _i360_protected(auto_dir)
        _stale = [p for p in (auto_dir / "frames").glob("*.jpg")
                  if re.sub(r'_f\d+$', '', p.stem) not in _valid_stems]
        if _stale:
            for p in _stale:
                p.unlink(missing_ok=True)
            yield f"  Removed {len(_stale)} stale frame(s) from previous runs"

    # Upgrade old single-frame format (scene.jpg) to multi-frame (_f0/_f1/_f2)
    # — 360 thumbnails are single-frame BY DESIGN and must survive this.
    _prot360_ff = _i360_protected(auto_dir)
    _old_format = [p for p in (auto_dir / "frames").glob("*.jpg")
                   if not re.search(r'_f\d+$', p.stem)
                   and p.stem not in _prot360_ff]
    if _old_format:
        for p in _old_format:
            p.unlink(missing_ok=True)
        yield f"  Upgrading {len(_old_format)} frames → multi-frame format (re-extracting)"

    async def _extract_frame(sf: Path) -> None:
        if sf.stat().st_size < 5_000_000:
            return
        dur = await _probe_duration(sf, ffprobe)
        if not dur:
            return
        for fi, frac in enumerate([0.25, 0.50, 0.75]):
            out_jpg = auto_dir / "frames" / f"{sf.stem}_f{fi}.jpg"
            if out_jpg.exists():
                continue
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, *hwaccel, "-ss", f"{dur * frac:.3f}", "-i", str(sf),
                "-vframes", "1", "-vf", ",".join(p for p in (
                    "scale=640:-2,crop=iw:ih*0.65:0:0", picture.sdr_vf(str(sf), ffprobe)) if p),
                "-q:v", "4", "-update", "1",
                str(out_jpg), "-y", "-loglevel", "error",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, _err = await proc.communicate()
            except BaseException:
                await _reap(proc)
                raise
            if proc.returncode != 0 or not out_jpg.exists():
                out_jpg.unlink(missing_ok=True)
                print(f"  ! keyframe extraction failed for {sf.name} @{frac}: "
                      f"{_err.decode(errors='replace').strip()[-200:]}", flush=True)

    if not clip_first:
        batch_size = os.cpu_count() or 4
        for i in range(0, len(scene_files_main), batch_size):
            await asyncio.gather(*[_extract_frame(sf) for sf in scene_files_main[i:i + batch_size]])

    _all_jpg = list((auto_dir / "frames").glob("*.jpg"))
    frame_count = len({re.sub(r'_f\d+$', '', p.stem) for p in _all_jpg})
    yield f"  Frames: {frame_count} scenes ({len(_all_jpg)} files)"
    if frame_count == 0 and not no_trim_cams:
        raise RuntimeError("No frames extracted. All scenes may be < 5MB or unreadable.")

    # ── [5/6] CLIP scoring ────────────────────────────────────────────────────
    yield ""
    yield "[5/6] CLIP scoring..."

    scores_csv   = auto_dir / "scene_scores.csv"
    prompts_hash_file = auto_dir / "scores_prompts.hash"
    _safe_env = {k: v for k, v in os.environ.items()
                 if k not in ("ANTHROPIC_API_KEY", "LAST_FM_API_KEY")}

    import hashlib as _hashlib, configparser as _hcfg
    _hconfig = _hcfg.ConfigParser()
    _hconfig.read(SCRIPT_DIR / "config.ini")
    _global_cfg = _hcfg.ConfigParser()
    _global_cfg.read([APP_DIR / "config.ini", SCRIPT_DIR / "config.ini"])
    _mood_enabled = _global_cfg.getboolean("mood_scoring", "enabled", fallback=False)
    _model_tag = (_hconfig.get("clip_scoring", "model",      fallback="ViT-L-14") + "/" +
                  _hconfig.get("clip_scoring", "pretrained", fallback="openai"))
    _cur_hash = _hashlib.sha256(
        (params.get("positive", "") + "\n---\n" + params.get("negative", "") +
         "\n---\n" + _model_tag).encode()
    ).hexdigest()

    if clip_first:
        if _scan_phase is None:
            # Scan skipped — check if prompts changed and re-score if needed
            _saved_hash_cf = prompts_hash_file.read_text().strip() if prompts_hash_file.exists() else ""
            _cur_hash_cf   = _hashlib.sha256(
                (params.get("positive", "") + "\n---\n" + params.get("negative", "")).encode()
            ).hexdigest()
            if _saved_hash_cf != _cur_hash_cf or not scores_csv.exists():
                yield "  Prompts changed — re-scoring existing clips..."
                _score_all_cf = _score_all_cams
                rescore_env = {
                    **_safe_env_cs,
                    "FRAMES_DIR":      str(auto_dir / "frames") + "/",
                    "OUTPUT_CSV":      str(scores_csv),
                    "EMBEDDINGS_FILE": str(auto_dir / "scene_embeddings.npz"),
                    "CAM_SOURCES":     str(_cam_src_csv),
                    "AUDIO_CAM":       cam_a,
                    **({"SCORE_ALL_CAMS":    "1",
                        "OUTPUT_CSV_ALLCAM": str(auto_dir / "scene_scores_allcam.csv")}
                       if _score_all_cf else {}),
                    **({"CLIP_BATCH_SIZE":  str(params["batch_size"])}  if params.get("batch_size")  else {}),
                    **({"CLIP_NUM_WORKERS": str(params["clip_workers"])} if params.get("clip_workers") else {}),
                }
                _gpu_lock_fd = open(_GPU_LOCK_FILE, "w")
                try:
                    yield "  Waiting for GPU..."
                    await asyncio.get_event_loop().run_in_executor(
                        None, lambda: fcntl.flock(_gpu_lock_fd, fcntl.LOCK_EX))
                    rescore_proc = await asyncio.create_subprocess_exec(
                        sys.executable, str(SCRIPT_DIR / "clip_score.py"),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=str(work_dir),
                        env=rescore_env,
                        start_new_session=True,
                    )
                    async for raw in _stream(rescore_proc):
                        line = raw.decode("utf-8", errors="replace").rstrip()
                        if line:
                            yield f"  {line}"
                finally:
                    fcntl.flock(_gpu_lock_fd, fcntl.LOCK_UN)
                    _gpu_lock_fd.close()
                prompts_hash_file.write_text(_cur_hash_cf)
            else:
                _csv_count = len(pd.read_csv(scores_csv)) if scores_csv.exists() else 0
                yield f"  Cached ({_csv_count} scenes)"
                for _ml in await _run_mood_score_if_needed(scores_csv, auto_dir, work_dir, _safe_env, _mood_enabled):
                    yield _ml
        else:
            _csv_count = len(pd.read_csv(scores_csv)) if scores_csv.exists() else 0
            yield f"  Cached ({_csv_count} scenes, from CLIP-first scan)"
            for _ml in await _run_mood_score_if_needed(scores_csv, auto_dir, work_dir, _safe_env, _mood_enabled):
                yield _ml
    if not clip_first and scores_csv.exists():
        try:
            _check_df = pd.read_csv(scores_csv)
            _nan_count = int(_check_df["score"].isna().sum())
            _all_frames = list((auto_dir / "frames").glob("*.jpg"))
            # Count only main-cam frames (same filter as clip_score.py)
            _back_srcs = _back_cam_sources(_cam_src_csv, cam_a)
            if _back_srcs:
                _frame_count = len({
                    re.sub(r'_f\d+$', '', f.stem) for f in _all_frames
                    if __import__('scene_id').source_of(re.sub(r'_f\d+$', '', f.stem)) not in _back_srcs
                })
            else:
                _frame_count = len({re.sub(r'_f\d+$', '', f.stem) for f in _all_frames})
            _csv_count   = len(_check_df)
            _saved_hash  = prompts_hash_file.read_text().strip() if prompts_hash_file.exists() else None
            # scene_scores.csv (above) is ALWAYS main-cam-only by
            # clip_score.py's own design, even with SCORE_ALL_CAMS — so it
            # can look perfectly "fresh" while scene_scores_allcam.csv falls
            # behind (2026-10-10: happened right after fixing frame
            # extraction to stop dropping back-cam scenes — this check kept
            # declaring the main CSV fresh and skipping clip_score.py
            # entirely, so the allcam CSV never picked up the newly
            # extracted back-cam frames). Independently check it when
            # dual-cam scoring is active.
            _allcam_stale = False
            if _score_all_cams:
                _all_frame_count = len({re.sub(r'_f\d+$', '', f.stem) for f in _all_frames})
                _allcam_csv_chk  = auto_dir / "scene_scores_allcam.csv"
                _allcam_count = len(pd.read_csv(_allcam_csv_chk)) if _allcam_csv_chk.exists() else -1
                _allcam_stale = _all_frame_count != _allcam_count
            if _nan_count:
                scores_csv.unlink()
                yield f"  {_nan_count} scene(s) with missing scores — rescoring..."
            elif _frame_count != _csv_count or _allcam_stale:
                scores_csv.unlink()
                if _allcam_stale and _frame_count == _csv_count:
                    yield (f"  scene_scores_allcam.csv stale ({_all_frame_count} frames vs "
                           f"{_allcam_count} scored) — rescoring...")
                else:
                    yield f"  Frame count mismatch ({_frame_count} frames vs {_csv_count} scored) — rescoring..."
            elif _saved_hash != _cur_hash:
                scores_csv.unlink()
                yield "  Prompts changed — rescoring..."
            else:
                yield f"  Cached ({_csv_count} scenes)"
                for _ml in await _run_mood_score_if_needed(scores_csv, auto_dir, work_dir, _safe_env, _mood_enabled):
                    yield _ml
        except Exception:
            scores_csv.unlink()
            yield "  Corrupt scores CSV — rescoring..."
    if not clip_first and not scores_csv.exists() and scene_files:
        clip_env = {
            **_safe_env,
            "FRAMES_DIR":       str(auto_dir / "frames") + "/",
            "OUTPUT_CSV":       str(scores_csv),
            "EMBEDDINGS_FILE":  str(auto_dir / "scene_embeddings.npz"),
            "CAM_SOURCES":      str(auto_dir / "camera_sources.csv"),
            "AUDIO_CAM":        cam_a,
            **({"SCORE_ALL_CAMS":    "1",
                "OUTPUT_CSV_ALLCAM": str(auto_dir / "scene_scores_allcam.csv")} if _score_all_cams else {}),
            **({"CLIP_BATCH_SIZE":   str(params["batch_size"])}   if params.get("batch_size")   else {}),
            **({"CLIP_NUM_WORKERS":  str(params["clip_workers"])}  if params.get("clip_workers")  else {}),
        }
        _gpu_lock_fd = open(_GPU_LOCK_FILE, "w")
        try:
            yield "  Waiting for GPU..."
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: fcntl.flock(_gpu_lock_fd, fcntl.LOCK_EX))
            clip_proc = await asyncio.create_subprocess_exec(
                sys.executable, str(SCRIPT_DIR / "clip_score.py"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(work_dir),
                env=clip_env,
                start_new_session=True,
            )
            async for raw in _stream(clip_proc):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    yield f"  {line}"
        finally:
            fcntl.flock(_gpu_lock_fd, fcntl.LOCK_UN)
            _gpu_lock_fd.close()
        if not scores_csv.exists() and scene_files:
            raise RuntimeError("CLIP scoring failed — no scene_scores.csv produced.")
        try:
            _new_df = pd.read_csv(scores_csv) if scores_csv.exists() else pd.DataFrame()
            if not _new_df.empty and "score" in _new_df.columns and _new_df["score"].isna().all():
                raise RuntimeError(
                    "CLIP scoring produced all-NaN scores. "
                    "Check [clip_prompts] positive/negative in config.ini — both must be non-empty."
                )
        except RuntimeError:
            raise
        except Exception:
            pass
        if not clip_first:
            prompts_hash_file.write_text(_cur_hash)

    # ── No-trim camera injection ──────────────────────────────────────────────
    if no_trim_cams:
        _nt_files = [sf for sf in source_files if any(f"/{c}/" in str(sf) for c in no_trim_cams)]
        if _nt_files:
            yield ""
            yield f"  No-trim: {', '.join(sorted(no_trim_cams))} ({len(_nt_files)} files)"
            _autocut_dir = auto_dir / "autocut"
            _frames_dir  = auto_dir / "frames"
            _nt_rows = []
            for _sf in _nt_files:
                _clip_name = f"{_sf.stem}-clip-001"
                _clip_out  = _autocut_dir / f"{_clip_name}.mp4"
                _frame_out = _frames_dir  / f"{_clip_name}_f0.jpg"
                if not _clip_out.exists():
                    # Re-encode to normalize VFR→CFR; -c copy causes freeze frames
                    # when phone VFR is later concatenated with -vsync cfr.
                    _cp = await asyncio.create_subprocess_exec(
                        ffmpeg, "-y", *hwaccel, "-i", str(_sf), *picture_and_sound(_sf, ffprobe),
                        "-c:v", vid_codec, *vid_quality,
                        "-r", framerate, "-vsync", "cfr",
                        "-video_track_timescale", "15360",
                        "-c:a", "aac", "-b:a", audio_bitrate,
                        "-pix_fmt", "yuv420p",
                        str(_clip_out),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        await _cp.wait()
                    except BaseException:
                        await _reap(_cp)
                        raise
                    if _cp.returncode != 0 or not _clip_out.exists():
                        # A partial file must not be reused as a "cached" clip.
                        _clip_out.unlink(missing_ok=True)
                        yield f"  ⚠ No-trim encode failed for {_sf.name}"
                # Invalidate stale trimmed files so select_scenes recreates from fresh autocut
                _trimmed_dir = _autocut_dir.parent / "trimmed"
                if _trimmed_dir.exists() and _clip_out.exists():
                    _clip_mtime = _clip_out.stat().st_mtime
                    for _stale in _trimmed_dir.glob(f"{_clip_name}*.mp4"):
                        if _stale.stat().st_mtime < _clip_mtime:
                            _stale.unlink(missing_ok=True)
                if not _frame_out.exists():
                    _dur_p = await asyncio.create_subprocess_exec(
                        ffprobe, "-v", "quiet", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(_sf),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    )
                    _dur_raw, _ = await _dur_p.communicate()
                    _dur_sec = float(_dur_raw.decode().strip() or "0")
                    _fp = await asyncio.create_subprocess_exec(
                        ffmpeg, "-y", "-ss", str(_dur_sec / 2), "-i", str(_sf),
                        "-frames:v", "1", "-vf", picture.sdr_vf(str(_sf), ffprobe) or "null",
                        "-q:v", "2", str(_frame_out),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    )
                    await _fp.wait()
                _nt_rows.append({
                    "scene": _clip_name, "score": 1.0,
                    "pos_score": 1.0, "neg_score": 0.0,
                    "aesthetic_score": float("nan"), "offset_sec": 0.0, "avg_brightness": 128.0,
                })
                yield f"    {_sf.name} → {_clip_name}"
            if _nt_rows:
                _nt_df = pd.DataFrame(_nt_rows)
                _nt_names = set(_nt_df["scene"])
                for _csv_path in [scores_csv, auto_dir / "scene_scores_allcam.csv"]:
                    if not _csv_path.exists():
                        if _csv_path == scores_csv:
                            _nt_df.to_csv(_csv_path, index=False)
                        continue
                    _ex = pd.read_csv(_csv_path)
                    _ex = _ex[~_ex["scene"].isin(_nt_names)]
                    pd.concat([_ex, _nt_df], ignore_index=True).to_csv(_csv_path, index=False)
                scene_files = sorted(_autocut_dir.glob("*.mp4"))
                yield f"  No-trim clips: {len(_nt_rows)}, total pool: {len(scene_files)}"

    # ── Photo injection ───────────────────────────────────────────────────────
    _photos_dir_str = cp.get("photos", "dir", fallback="") if cp.has_section("photos") else ""
    if not _photos_dir_str:
        _photos_dir_str = str(Path(work_dir) / "photos")
    _photos_dir = Path(_photos_dir_str)
    _photo_dur_cfg = float(cp.get("photos", "clip_dur", fallback="0") if cp.has_section("photos") else "0")
    _min_take_sec = float(cp.get("scene_selection", "min_take_sec", fallback="3"))
    _photo_dur = _photo_dur_cfg if _photo_dur_cfg >= _min_take_sec else max(3.5, _min_take_sec)
    _sel_photos_json = auto_dir / "selected_photos.json"
    _photo_paths: list[Path] = []
    _sel_explicit_empty = False
    if _sel_photos_json.exists():
        import json as _json_ph
        _sel_raw = _json_ph.loads(_sel_photos_json.read_text())
        _sel_list = _sel_raw if isinstance(_sel_raw, list) else (_sel_raw.get("photos") or [])
        if _sel_list:
            _photo_paths = [Path(p) for p in _sel_list if Path(p).exists()]
        else:
            # The user explicitly deselected every photo — an empty selection
            # must not fall back to "all photos in the directory".
            _sel_explicit_empty = True
    if not _photo_paths and not _sel_explicit_empty and _photos_dir.is_dir():
        _photo_paths = sorted(
            p for p in _photos_dir.iterdir()
            if p.suffix.lower() in {".jpg", ".jpeg", ".png"}
        )
    if _photo_paths:
        yield ""
        yield f"  Photos: {len(_photo_paths)} images → {_photo_dur}s clips"
        _autocut_dir_ph = auto_dir / "autocut"
        _frames_dir_ph  = auto_dir / "frames"
        _frames_dir_ph.mkdir(parents=True, exist_ok=True)
        _res_w, _res_h = resolution.split(":")
        _ph_rows = []
        _ph_sem = asyncio.Semaphore(4)

        async def _encode_photo(ph: Path):
            _clip_name = f"{ph.stem}-photo-001"
            _clip_out  = _autocut_dir_ph / f"{_clip_name}.mp4"
            _frame_out = _frames_dir_ph / f"{_clip_name}_f0.jpg"
            if not _frame_out.exists():
                import shutil as _sh
                _sh.copy2(str(ph), str(_frame_out))
            if not _clip_out.exists():
                _vf = picture.shot_vf(str(ph), int(_res_w), int(_res_h))
                async with _ph_sem:
                    _ph_proc = await asyncio.create_subprocess_exec(
                        ffmpeg, "-y",
                        "-loop", "1", "-t", str(_photo_dur), "-i", str(ph),
                        "-f", "lavfi", "-t", str(_photo_dur), "-i",
                        "anullsrc=r=48000:cl=stereo",
                        "-vf", _vf,
                        "-c:v", vid_codec, *vid_quality,
                        "-r", framerate, "-vsync", "cfr",
                        "-video_track_timescale", "15360",
                        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                        "-pix_fmt", "yuv420p",
                        str(_clip_out),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        await _ph_proc.wait()
                    except BaseException:
                        await _reap(_ph_proc)
                        raise
            return ph.stem, _clip_out.exists()

        _ph_results = await asyncio.gather(*[_encode_photo(ph) for ph in _photo_paths])
        _ph_ok = 0
        for _ph_stem, _ok in _ph_results:
            if _ok:
                _ph_ok += 1
                _clip_name = f"{_ph_stem}-photo-001"
                _ph_rows.append({
                    "scene": _clip_name, "score": 1.0,
                    "pos_score": 1.0, "neg_score": 0.0,
                    "aesthetic_score": float("nan"), "offset_sec": 0.0, "avg_brightness": 128.0,
                })
        if _ph_rows:
            _ph_df = pd.DataFrame(_ph_rows)
            _ph_names = set(_ph_df["scene"])
            for _csv_path in [scores_csv, auto_dir / "scene_scores_allcam.csv"]:
                if not _csv_path.exists():
                    if _csv_path == scores_csv:
                        _ph_df.to_csv(_csv_path, index=False)
                    continue
                _ex = pd.read_csv(_csv_path)
                _ex = _ex[~_ex["scene"].isin(_ph_names)]
                pd.concat([_ex, _ph_df], ignore_index=True).to_csv(_csv_path, index=False)
            scene_files = sorted((auto_dir / "autocut").glob("*.mp4"))
            yield f"  Photo clips: {_ph_ok}/{len(_photo_paths)} encoded, total pool: {len(scene_files)}"
        else:
            yield f"  Photos: 0 clips encoded — check {_photos_dir}"

    # Purge rows/clips of photos that are no longer selected — including an
    # explicitly empty selection. Injection alone only replaces its own rows,
    # so deselected photos would otherwise stay in the CSVs forever.
    _keep_photo_names = {f"{p.stem}-photo-001" for p in _photo_paths}
    for _csv_path in [scores_csv, auto_dir / "scene_scores_allcam.csv"]:
        if _csv_path.exists():
            try:
                _exp = pd.read_csv(_csv_path)
                _mask = (_exp["scene"].astype(str).str.contains(r"-photo-\d+$", regex=True)
                         & ~_exp["scene"].isin(_keep_photo_names))
                if _mask.any():
                    _exp[~_mask].to_csv(_csv_path, index=False)
                    yield f"  Photos: removed {int(_mask.sum())} deselected row(s) from {_csv_path.name}"
            except Exception:
                pass
    for _old_ph in (auto_dir / "autocut").glob("*-photo-*.mp4"):
        if _old_ph.stem not in _keep_photo_names:
            _old_ph.unlink(missing_ok=True)

    # Traditional scenes: position in the source file (clip_scan writes its own)
    if _scene_times:
        for _csv_path in (scores_csv, auto_dir / "scene_scores_allcam.csv"):
            _write_scene_offsets(_csv_path, _scene_times)

    # ── GPS annotation (optional, additive — skipped silently if no GPS data) ──
    if _gps_index is not None:
        try:
            from gps_index import annotate_scores_csv as _gps_annotate
            _allcam = auto_dir / "scene_scores_allcam.csv"
            _gps_ok = False
            for _gps_csv in (_allcam, scores_csv):
                # The main CSV is annotated only without an all-camera one, but
                # columns it already has must not go stale.
                if not _gps_csv.exists() or (
                        _gps_csv != _allcam and _allcam.exists()
                        and "gps_speed_max" not in pd.read_csv(_gps_csv, nrows=0).columns):
                    continue
                _gps_ok |= await asyncio.to_thread(
                    _gps_annotate, _gps_csv, auto_dir / "autocut", _gps_index, ffprobe=ffprobe)
            if _gps_ok:
                yield "  GPS scores annotated"
        except Exception as _gps_err:
            yield f"  GPS annotation skipped: {_gps_err}"

    # ── Auto-threshold from top-10 (first analysis only, no user threshold set)
    if analyze_only and not params.get("threshold"):
        try:
            _scores_df = pd.read_csv(scores_csv).dropna(subset=["score"])
            # Injected rows (photos, no-trim full clips) carry a synthetic
            # score of 1.0 — they would push the auto-threshold to 1.0.
            _real = _scores_df[_scores_df["score"] < 0.999]
            if not _real.empty:
                _scores_df = _real
            _top10_min = float(_scores_df.nlargest(10, "score")["score"].min())
            _auto_threshold = round(_top10_min, 4)
            if threshold != _auto_threshold:
                yield f"  Auto-threshold: {_auto_threshold} (min of top 10; was {threshold})"
                threshold = _auto_threshold
        except Exception:
            pass

    # ── Write analyze_result.json (dry-run select_scenes.py for exact numbers) ──
    try:
        _ar_df = pd.read_csv(scores_csv).dropna(subset=["score"])
        _dry_env = {
            **_safe_env,
            "SCENES_DIR":       str(auto_dir / "autocut") + "/",
            "TRIMMED_DIR":      str(auto_dir / "trimmed") + "/",
            "OUTPUT_CSV":        str(scores_csv),
            "OUTPUT_LIST":       str(auto_dir / "selected_scenes.txt"),
            "CAM_SOURCES":       str(auto_dir / "camera_sources.csv"),
            "CSV_DIR":           str(auto_dir / "csv"),
            "AUDIO_CAM":         cam_a,
            "MANUAL_OVERRIDES":  str(auto_dir / "manual_overrides.json"),
            "EMBEDDINGS_FILE":   str(auto_dir / "scene_embeddings.npz"),
            "DUPLICATES_FILE":   str(auto_dir / "scene_duplicates.json"),
            "DRY_RUN":           "1",
        }
        _dry_args = [str(threshold), str(max_scene), str(per_file)]
        _dry_proc = await asyncio.create_subprocess_exec(
            sys.executable, str(SCRIPT_DIR / "select_scenes.py"), *_dry_args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            cwd=str(work_dir), env=_dry_env,
            start_new_session=True,
        )
        try:
            _dry_out, _ = await _dry_proc.communicate()
        except BaseException:
            await _reap(_dry_proc)
            raise
        _dry_lines = _dry_out.decode("utf-8", errors="replace").splitlines()

        _est_scenes, _est_dur, _est_main = None, None, None
        for _ln in _dry_lines:
            _m = re.search(r'^Selected:\s*(\d+)', _ln)
            if _m:
                _est_scenes = int(_m.group(1))
            _m = re.search(r'^Total:.*\(([\d.]+)s\)', _ln) or re.search(r'^Total:\s*([\d.]+)s', _ln)
            if _m:
                _est_dur = float(_m.group(1))
            _m = re.search(r'Main cam \([^)]+\):\s*(\d+)\s*scenes', _ln)
            if _m:
                _est_main = int(_m.group(1))

        _cam_ratio = round(_est_scenes / _est_main, 4) \
            if (_est_scenes and _est_main and _est_main > 0) else 1.0

        _ar = {
            "scene_count":            int(len(_ar_df)),
            "auto_threshold":         threshold,
            "estimated_scenes":       _est_scenes if _est_scenes is not None else 0,
            "estimated_duration_sec": round(_est_dur, 1) if _est_dur is not None else 0,
            "estimated_main_scenes":  _est_main if _est_main is not None else (_est_scenes or 0),
            "cam_ratio":              _cam_ratio,
            "gps_detected":           _gps_detected,
        }
        (auto_dir / "analyze_result.json").write_text(json.dumps(_ar, indent=2))
    except Exception as _ar_err:
        yield f"  [warn] analyze_result.json not written: {_ar_err}"

    # Before the 360 scan, which cuts its clips of the climb by what this finds
    if analyze_only and clip_first and (cameras_scan or not cameras):
        yield ""
        _gr_proc = await asyncio.create_subprocess_exec(
            sys.executable, str(SCRIPT_DIR / "clip_scan.py"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            cwd=str(work_dir), start_new_session=True, env={**scan_env, "CLIP_SCAN_PHASE": "gravel"})
        async for raw in _stream(_gr_proc):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                yield f"  {line}"
        if _gr_proc.returncode != 0:
            yield f"  ! Looking for a gravel road failed (exit {_gr_proc.returncode}), the film goes without its story"

    # Auto 360 scan: a 360/ dir with stitchable .insv pairs and a configured
    # MediaSDK runs insta360_scan.py as part of analyze, so the 360 clips
    # land in the pool without a separate click ([insta360] auto_scan =
    # false disables; the run is incremental thanks to the module's caches).
    _end360: list[str] = []
    try:
        _d360 = work_dir / "360"
        if (cp.get("insta360", "auto_scan", fallback="true").lower() != "false"
                and _d360.is_dir()):
            import insta360_scan as _i360a
            _sdk360 = _i360a.sdk_binary(cp)
            _pairs360 = _i360a.discover(_d360) if _sdk360 else []
            if not _sdk360:
                yield "  [360] skipped — MediaSDK not configured (docs/insta360.md)"
            elif _pairs360:
                yield f"[360] Auto-scanning {len(_pairs360)} Insta360 pair(s)…"
                _p360 = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(Path(__file__).resolve().parent / "insta360_scan.py"),
                    str(work_dir),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    async for _raw360 in _p360.stdout:
                        _l360 = _raw360.decode("utf-8", errors="replace").rstrip()
                        _low360 = _l360.lower()
                        # hub chatter: "HF Hub" warning has no "huggingface"
                        if _l360 and not any(_t in _low360 for _t in
                                             ("huggingface", "hf hub", "hf_token")):
                            yield f"[360] {_l360}"
                    await _p360.wait()
                except asyncio.CancelledError:
                    # SIGTERM → grace → SIGKILL, same contract as _reap
                    try:
                        os.killpg(os.getpgid(_p360.pid), signal.SIGTERM)
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(_p360.wait(), timeout=5)
                    except Exception:
                        try:
                            os.killpg(os.getpgid(_p360.pid), signal.SIGKILL)
                        except Exception:
                            pass
                    raise
                yield f"[360] scan finished (exit {_p360.returncode})"
                _end360 = _i360a.ending(auto_dir, _p360.pid, _p360.returncode)
    except asyncio.CancelledError:
        raise
    except Exception as _e360a:
        _end360 = [f"! 360 scan: could not be run ({_e360a})"]
        yield f"  [warn] insta360 auto-scan failed: {_e360a}"

    # Re-merge Insta360 rows: the steps above rebuild the shared CSVs and
    # caches from normal sources only, dropping foreign (camera=360) entries.
    try:
        import insta360_scan as _i360mod
        _n360 = _i360mod.reintegrate(auto_dir)
        if _n360:
            yield f"  Insta360: re-merged {_n360} clip row(s) (camera=360)"
    except Exception as _e360:
        yield f"  [warn] insta360 reintegrate failed: {_e360}"

    if analyze_only:
        yield ""
        yield "Scoring frames along every clip..."
        _fr_proc = await asyncio.create_subprocess_exec(
            sys.executable, str(SCRIPT_DIR / "clip_scan.py"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            cwd=str(work_dir), start_new_session=True,
            env={**_safe_env, "WORK_DIR": str(work_dir), "AUTO_DIR": str(auto_dir),
                 "FFMPEG": ffmpeg, "FFPROBE": ffprobe, "CLIP_SCAN_PHASE": "frames",
                 **({"CLIP_BATCH_SIZE":  str(params["batch_size"])}  if params.get("batch_size")  else {}),
                 **({"CLIP_NUM_WORKERS": str(params["clip_workers"])} if params.get("clip_workers") else {})})
        async for raw in _stream(_fr_proc):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                yield f"  {line}"
        if _fr_proc.returncode != 0:
            yield (f"  ! Frame scoring failed (exit {_fr_proc.returncode}) — "
                   f"Build Timeline will use one score per clip")

        # Last, because it needs the whole card and every clip
        _end_events: list[str] = []
        if clip_first and cp.getboolean("events", "enabled", fallback=True):
            import day_events
            yield ""
            _ev_proc = await asyncio.create_subprocess_exec(
                sys.executable, str(SCRIPT_DIR / "events_scan.py"), str(work_dir),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                cwd=str(work_dir), start_new_session=True,
                env={**_safe_env, "PHOTOS": json.dumps([str(p) for p in _photo_paths])})
            async for raw in _stream(_ev_proc):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    yield line
                if line.startswith(day_events.FAILED):
                    _end_events = [line]
            if _ev_proc.returncode and not _end_events:
                _end_events = [f"{day_events.FAILED} there is no new list, the step ended with an error "
                               f"(exit {_ev_proc.returncode}), see above"]
            _cut_proc = await asyncio.create_subprocess_exec(
                sys.executable, str(SCRIPT_DIR / "clip_scan.py"),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                cwd=str(work_dir), start_new_session=True, env={**scan_env, "CLIP_SCAN_PHASE": "events"})
            async for raw in _stream(_cut_proc):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    yield f"  {line}"
            if _cut_proc.returncode:
                _end_events.append(f"{day_events.FAILED} clips for them could not be cut (exit {_cut_proc.returncode}), see above")
        yield ""
        yield (f"{'! Analysis complete, but not for the 360 camera' if _end360 else '✓ Analysis complete'}"
               f" — {len(scene_files)} scenes, threshold {threshold}")
        for line in [*_end360, *_end_events]:
            yield line
        return

    # ── [6/6] Scene selection ─────────────────────────────────────────────────
    yield ""
    yield "[6/6] Selecting scenes and building highlight..."

    _cam_offsets_render = params.get("cam_offsets") or {}
    if isinstance(_cam_offsets_render, str):
        try:
            import json as _json_tmp2; _cam_offsets_render = _json_tmp2.loads(_cam_offsets_render)
        except Exception:
            _cam_offsets_render = {}
    sel_env = {
        **_safe_env,
        "SCENES_DIR":  str(auto_dir / "autocut") + "/",
        "TRIMMED_DIR": str(auto_dir / "trimmed") + "/",
        "OUTPUT_CSV":        str(scores_csv),
        "OUTPUT_LIST":       str(auto_dir / "selected_scenes.txt"),
        "CAM_SOURCES":       str(auto_dir / "camera_sources.csv"),
        "CSV_DIR":           str(auto_dir / "csv"),
        "AUDIO_CAM":         cam_a,
        "MANUAL_OVERRIDES":  str(auto_dir / "manual_overrides.json"),
        "EMBEDDINGS_FILE":   str(auto_dir / "scene_embeddings.npz"),
        "DUPLICATES_FILE":   str(auto_dir / "scene_duplicates.json"),
        **({"MIN_GAP_SEC": str(min_gap_r)} if min_gap_r > 0 else {}),
        **({"CAM_OFFSETS": json.dumps(_cam_offsets_render)} if _cam_offsets_render else {}),
        "TARGET_RESOLUTION": resolution,
        "TARGET_FRAMERATE":  framerate,
        "USE_NVENC": "1" if hwaccel else "0",
    }
    sel_proc = await asyncio.create_subprocess_exec(
        sys.executable, str(SCRIPT_DIR / "select_scenes.py"),
        str(threshold), str(max_scene), str(per_file),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(work_dir),
        env=sel_env,
        start_new_session=True,
    )
    async for raw in _stream(sel_proc):
        line = raw.decode("utf-8", errors="replace").rstrip()
        if line:
            yield f"  {line}"

    selected_txt = auto_dir / "selected_scenes.txt"
    if not selected_txt.exists() or selected_txt.stat().st_size == 0:
        raise RuntimeError(
            f"No scenes selected. Try lowering threshold (current: {threshold})."
        )

    # ── Encode highlight.mp4 ──────────────────────────────────────────────────
    highlight = auto_dir / "highlight.mp4"

    concat_dur = 0.0
    with open(selected_txt) as fh:
        for line in fh:
            m = re.match(r"file '(.+)'", line.strip())
            if m:
                d = await _probe_duration(Path(m.group(1)), ffprobe)
                if d:
                    concat_dur += d

    yield f"  Encoding highlight ({concat_dur:.1f}s)..."
    yield f"[DBG] enc: copy (select_scenes already normalised to {resolution}@{framerate}fps)"

    # Clips are already normalised to target resolution/fps by select_scenes.py prepare_clip().
    # Re-encoding here with hwaccel+scale causes PTS drift → freeze frames.  Use stream copy.
    enc_cmd = [
        ffmpeg, "-f", "concat", "-safe", "0",
        "-i", str(selected_txt),
        "-c", "copy",
        "-movflags", "+faststart",
        "-progress", "pipe:1", "-loglevel", "error",
        str(highlight), "-y",
    ]
    enc_proc2 = await asyncio.create_subprocess_exec(
        *enc_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(work_dir),
    )
    total_s = concat_dur or 1.0

    # stderr must be drained CONCURRENTLY with stdout, not read after stdout
    # hits EOF (2026-10-06 audit: enough stderr output — e.g. a real codec
    # error — can fill the OS pipe buffer and deadlock ffmpeg against a
    # stdout reader that never gets there because it's also stuck).
    async def _drain_enc_stderr():
        buf = bytearray()
        try:
            while True:
                chunk = await enc_proc2.stderr.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
        except Exception:
            pass
        return bytes(buf)

    _enc_stderr_task = asyncio.create_task(_drain_enc_stderr())
    async for raw in _stream(enc_proc2):
        k, _, v = raw.decode("utf-8", errors="replace").strip().partition("=")
        if k == "out_time_ms":
            try:
                cur = int(v) / 1_000_000
                pct = min(int(cur * 100 / total_s), 100)
                filled = pct // 2
                bar = "█" * filled + "░" * (50 - filled)
                yield f"\r  [{bar}] {pct:3d}%  {cur:.1f}/{total_s:.1f}s"
            except Exception:
                pass
    enc_stderr = await _enc_stderr_task
    yield ""

    if not highlight.exists():
        err = enc_stderr.decode("utf-8", errors="replace").strip()
        for ln in err.splitlines():
            yield f"  [ffmpeg] {ln}"
        raise RuntimeError(f"Encoding failed: {err[:200] if err else 'no output'}")

    hl_dur = await _probe_video_duration(highlight, ffprobe) or 0.0

    # Warn if output is significantly shorter than expected (truncated encode)
    if concat_dur > 5 and hl_dur < concat_dur * 0.95:
        gap = concat_dur - hl_dur
        err_txt = enc_stderr.decode("utf-8", errors="replace").strip()
        yield f"  ⚠ highlight.mp4 is {gap:.0f}s shorter than expected ({hl_dur:.0f}s / {concat_dur:.0f}s)"
        if err_txt:
            for ln in err_txt.splitlines()[-5:]:
                yield f"    ffmpeg: {ln}"

    # ── Intro / Outro ─────────────────────────────────────────────────────────
    final: Path | None = None
    if not no_intro:
        yield ""
        yield f"{_ts()} Adding intro/outro..."

        df_scores = pd.read_csv(scores_csv)
        _best_scene = df_scores.iloc[0]['scene']
        _frames_dir = auto_dir / "frames"
        best_frame = next(
            (p for p in [
                _frames_dir / f"{_best_scene}_f1.jpg",
                _frames_dir / f"{_best_scene}_f0.jpg",
                _frames_dir / f"{_best_scene}.jpg",
            ] if p.exists()),
            _frames_dir / f"{_best_scene}_f1.jpg"  # fallback (ffmpeg will error clearly)
        )

        # Get video dimensions
        dim_proc = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "quiet", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0",
            str(highlight),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            dim_out, _ = await dim_proc.communicate()
        except BaseException:
            await _reap(dim_proc)
            raise
        dim_parts = dim_out.decode().strip().split(",")
        width  = dim_parts[0].strip() if len(dim_parts) >= 2 else resolution.split(":")[0]
        height = dim_parts[1].strip() if len(dim_parts) >= 2 else resolution.split(":")[1]

        title_parts = title.split("\n")
        line1 = title_parts[0] if title_parts else ""
        line2 = " ".join(title_parts[1:]) if len(title_parts) > 1 else ""
        fade_out_st = float(intro_dur) - fade_dur
        card_frames = round(float(intro_dur) * Fraction(framerate))

        intro_mp4 = auto_dir / "intro.mp4"
        outro_mp4 = auto_dir / "outro.mp4"
        hl_faded  = auto_dir / "highlight_faded.mp4"
        final     = auto_dir / "highlight_final.mp4"

        yield "  intro/outro [1/3] intro card..."
        # Intro card
        vf_intro = (
            f"{_card_picture(work_dir, _best_scene, best_frame, width, height)},"
            f"drawtext=text='{line1}':fontfile={font}:fontsize={fsize_title}:"
            f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2-80:"
            f"shadowcolor=black:shadowx=4:shadowy=4,"
            f"drawtext=text='{line2}':fontfile={font}:fontsize={fsize_sub}:"
            f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2+60:"
            f"shadowcolor=black:shadowx=4:shadowy=4,"
            f"fade=t=in:st=0:d={fade_dur},fade=t=out:st={fade_out_st:.3f}:d={fade_dur}"
        )
        _ret, _out = await _run([
            ffmpeg, "-loop", "1", "-i", str(best_frame), "-vf", vf_intro,
            "-c:v", vid_codec, *vid_quality, "-pix_fmt", "yuv420p", "-r", framerate,
            "-bf", "0", "-frames:v", str(card_frames), "-map_metadata", "-1",
            str(intro_mp4), "-y", "-loglevel", "quiet",
        ])
        _check_ffmpeg_stage(_ret, _out, "intro", intro_mp4)

        yield "  intro/outro [2/3] fading highlight..."
        yield "  " + await _fade_highlight(
            highlight, hl_faded, hl_dur, fade_dur, ffmpeg, ffprobe,
            ["-c:v", vid_codec, *vid_quality, "-pix_fmt", "yuv420p"], hwaccel)

        yield "  intro/outro [3/3] outro + merge..."
        # Outro card
        vf_outro = (
            f"drawtext=text='{outro_text}':fontfile={font}:fontsize={fsize_outro}:"
            f"fontcolor=white:x=(w-text_w)/2:y=(h-text_h)/2:"
            f"shadowcolor=gray:shadowx=2:shadowy=2,{picture.STANDARD},"
            f"fade=t=in:st=0:d={fade_dur},fade=t=out:st={fade_out_st:.3f}:d={fade_dur}"
        )
        _ret, _out = await _run([
            ffmpeg, "-f", "lavfi",
            "-i", f"color=c=black:s={width}x{height}:d={intro_dur}:r={framerate}",
            "-vf", vf_outro,
            "-c:v", vid_codec, *vid_quality, "-pix_fmt", "yuv420p", "-r", framerate,
            "-bf", "0", "-frames:v", str(card_frames), "-map_metadata", "-1",
            str(outro_mp4), "-y", "-loglevel", "quiet",
        ])
        _check_ffmpeg_stage(_ret, _out, "outro", outro_mp4)

        await _join_cards(intro_mp4, hl_faded, outro_mp4, highlight, final,
                          card_frames / Fraction(framerate), ffmpeg, ffprobe)

        # Only delete the original once `final` is confirmed good.
        highlight.unlink(missing_ok=True)
        hl_faded.unlink(missing_ok=True)
        intro_mp4.unlink(missing_ok=True)
        outro_mp4.unlink(missing_ok=True)

        final_dur = await _probe_duration(final, ffprobe) or 0
        yield f"  Final: {int(final_dur//60)}:{int(final_dur%60):02d} ({final_dur:.1f}s)"

    # ── Music mix ─────────────────────────────────────────────────────────────
    if not no_music and (music_dir.is_dir() or selected_track):
        yield ""
        yield "Adding music..."

        # Pinned track: skip all index/filter logic
        if selected_track:
            _st_path = Path(selected_track)
            if _st_path.exists():
                video_to_mix = final or highlight
                vid_dur      = await _probe_video_duration(video_to_mix, ffprobe) or 0
                yield f"  Track (pinned): {_st_path.stem}"
                yield f"[DBG] music: {_st_path}  fade: {music_fade}s  vol: orig={orig_vol} music={music_vol}"
                output_music = _next_version(work_dir / "highlight.mp4")
                fade_start = vid_dur - music_fade
                _ret, _out = await _run([
                    ffmpeg,
                    "-i", str(video_to_mix),
                    "-i", str(_st_path),
                    "-filter_complex",
                    f"[1:a]atrim=0:{vid_dur:.3f},"
                    f"afade=t=out:st={fade_start:.3f}:d={music_fade},"
                    f"volume={music_vol}[aout]",
                    "-map", "0:v", "-map", "[aout]",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(output_music), "-y", "-loglevel", "quiet",
                ])
                _check_ffmpeg_stage(_ret, _out, "music-mix (pinned)", output_music)
                _om_dur = await _probe_duration(output_music, ffprobe) or 0
                yield f"  → {output_music.name}  {int(_om_dur//60)}:{int(_om_dur%60):02d}"
            else:
                yield f"  ⚠ Pinned track not found: {selected_track}, skipping music"
        else:
            mp3_files = list(music_dir.glob("*.mp3")) + list(music_dir.glob("*.m4a"))
            if not mp3_files:
                yield f"  No MP3 files in {music_dir}, skipping music"
            else:
                music_index = music_dir / "index.json"
                indexed_count = 0
                if music_index.exists():
                    try:
                        indexed_count = len(json.loads(music_index.read_text()))
                    except Exception:
                        pass

                if not music_index.exists() or len(mp3_files) > indexed_count:
                    yield f"  Building music index ({len(mp3_files)} tracks)..."
                    _, idx_out = await _run([
                        sys.executable, str(SCRIPT_DIR / "music_index.py"),
                        str(music_dir), "--output", str(music_index),
                    ])
                    for ln in idx_out.splitlines():
                        if ln.strip():
                            yield f"  {ln}"
                else:
                    yield f"  Music index: {indexed_count} tracks (cached)"

                all_tracks: list[dict] = []
                if music_index.exists():
                    try:
                        all_tracks = json.loads(music_index.read_text())
                    except Exception:
                        pass

                if not all_tracks:
                    yield "  No tracks in index, skipping music"
                else:
                    avg_score     = float(pd.read_csv(scores_csv)["score"].mean())
                    energy_target = min(0.9, max(0.2, (avg_score - 0.14) * 10))

                    video_to_mix = final or highlight
                    vid_dur      = await _probe_video_duration(video_to_mix, ffprobe) or 0

                    tracks = list(all_tracks)
                    if music_genre:
                        f = [t for t in tracks if music_genre.lower() in t.get("genre", "").lower()]
                        if f:
                            tracks = f
                    if music_artist:
                        artists = [a.strip() for a in music_artist.split(",") if a.strip()]
                        f = [t for t in tracks if any(a in t.get("title", "").lower() for a in artists)]
                        if f:
                            tracks = f
                    if music_files_filter:
                        fset = set(str(p) for p in music_files_filter)
                        f = [t for t in tracks if t.get("file", "") in fset]
                        if f:
                            tracks = f

                    long_enough = [t for t in tracks if t["duration"] >= vid_dur]
                    if long_enough:
                        long_enough.sort(key=lambda t: (
                            t["duration"] - vid_dur,
                            abs(t.get("energy_norm", 0.5) - energy_target)
                        ))
                        best_track = random.choice(long_enough[:5])
                    elif tracks:
                        tracks.sort(key=lambda t: (
                            vid_dur - t["duration"],
                            abs(t.get("energy_norm", 0.5) - energy_target)
                        ))
                        best_track = random.choice(tracks[:5])
                    else:
                        best_track = None

                    if best_track is None:
                        yield "  Could not select track, skipping music"
                    else:
                        yield f"  Track: {Path(best_track['file']).stem}"
                        output_music = _next_version(work_dir / "highlight.mp4")
                        fade_start = vid_dur - music_fade
                        _ret, _out = await _run([
                            ffmpeg,
                            "-i", str(video_to_mix),
                            "-i", best_track["file"],
                            "-filter_complex",
                            f"[1:a]atrim=0:{vid_dur:.3f},"
                            f"afade=t=out:st={fade_start:.3f}:d={music_fade},"
                            f"volume={music_vol}[aout]",
                            "-map", "0:v", "-map", "[aout]",
                            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                            "-movflags", "+faststart",
                            str(output_music), "-y", "-loglevel", "quiet",
                        ])
                        _check_ffmpeg_stage(_ret, _out, "music-mix (auto)", output_music)
                        _om_dur = await _probe_duration(output_music, ffprobe) or 0
                        yield f"  → {output_music.name}  {int(_om_dur//60)}:{int(_om_dur%60):02d}"

    # Clean up highlight.mp4 if still present (no_intro path — music used it directly)
    highlight.unlink(missing_ok=True)

    # ── Preview ───────────────────────────────────────────────────────────────
    yield ""
    yield "Generating preview..."
    _prev_candidates = sorted(
        [p for p in work_dir.glob("highlight-v*.mp4") if "_preview" not in p.stem],
        key=lambda p: int(m.group(1)) if (m := re.search(r'_v(\d+)', p.stem)) else 0,
    )
    if _prev_candidates:
        _prev_src = _prev_candidates[-1]
        _prev_out = _prev_src.with_name(_prev_src.stem + "_preview.mp4")
        if _prev_out.exists():
            yield f"  ✓ {_prev_out.name} (cached)"
        else:
            if vid_codec == "h264_nvenc":
                _prev_cmd = [
                    ffmpeg, *hwaccel, "-i", str(_prev_src),
                    "-vf", "scale=-2:1080",
                    "-c:v", "h264_nvenc", "-b:v", "15M", "-maxrate", "20M", "-bufsize", "30M",
                    "-preset", "p4",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(_prev_out), "-y",
                ]
            else:
                _prev_cmd = [
                    ffmpeg, "-i", str(_prev_src),
                    "-vf", "scale=-2:1080",
                    "-c:v", "libx264", "-crf", "20", "-preset", "fast",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(_prev_out), "-y",
                ]
            _prev_ret, _prev_cmd_out = await _run(_prev_cmd)
            if _prev_ret == 0 and _prev_out.exists() and _prev_out.stat().st_size > 0:
                yield f"  ✓ {_prev_out.name}"
            else:
                # Must remove a partial file on failure — the "(cached)"
                # branch above only checks exists(), so a leftover broken
                # file from a failed attempt would be served as valid forever.
                _prev_out.unlink(missing_ok=True)
                yield f"  ⚠ Preview failed (code {_prev_ret}): {_prev_cmd_out.strip()[-300:]}"
    else:
        yield "  ⚠ No output file found"

    # ── Summary ───────────────────────────────────────────────────────────────

    yield ""
    yield "✓ DONE"
