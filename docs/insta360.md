# Insta360 360° support / Obsługa nagrań 360

AI-reframing of Insta360 X-series 360° recordings: CLIP scans the footage,
picks the best moments **and the best view direction**, the Insta360 MediaSDK
stitches only those fragments (FlowState stabilization), and flat 16:9 clips
land in the project pool as camera `"360"` — no manual keyframing.

## Requirements

- Insta360 **MediaSDK** for Linux — a free but licensed SDK. Its EULA forbids
  redistribution, so **nothing from the SDK ships with this repo**; you apply
  for it yourself:
  1. Apply at <https://www.insta360.com/sdk/apply> (takes ~3 business days).
  2. Download the Linux package from your account and unzip it anywhere
     (e.g. `insta360-sdk/` in the repo — that directory is gitignored).
  3. Run `./scripts/setup_insta360_sdk.sh path/to/MediaSDK-*-linux-amd64.deb`
     — it unpacks the deb without root and prints the config snippet.
- NVIDIA GPU (the stitcher and the CLIP scan both use it).

## Configuration

```ini
[paths]
insta360_mediasdk = insta360-sdk/opt-extract/opt/MediaSDK-3.1.5-linux/bin/MediaSDKTest
```

```ini
[insta360]
jobs = 2
stitch_size = 3840x1920
clip_size = 1920x1080
forward_yaw_deg = auto
auto_scan = true
```

| Key | Meaning |
|-----|---------|
| `jobs` | Recordings stitched at once (1-8). |
| `stitch_size` | Size of the stitched panorama, 2:1. |
| `clip_size` | Size of the clips cut out of it, 16:9. |
| `forward_yaw_deg` | Where the road ahead is, `auto` or degrees, see below. |
| `auto_scan` | Scan the 360 recordings during Analyze. |

They hold for Analyze and for **Scan 360** alike, and a project can have its own values
in its `config.ini`.

Relative paths resolve against the repo root (which is `/app` inside the
container — the compose file bind-mounts `./insta360-sdk` read-only, and the
image ships the SDK's runtime libraries). Rebuild the image + `docker compose
up -d` after enabling.

When the binary is missing, every 360 control in the UI stays hidden; the
Settings modal always shows the SDK status with a hint.

## Usage

Put the 360 recordings in a `360/` subdir of the project day, as the camera
writes them (dual-file pairs + preview):

```
~/moto/2025/04-Grecja/23/360/
  VID_20250423_082930_00_001.insv   # front lens, 2880x2880
  VID_20250423_082930_10_001.insv   # rear lens
  LRV_20250423_082930_11_001.insv   # dual-fisheye preview (used for the scan)
```

Then either click **⚈ Scan 360** in the Project modal (visible when the SDK
is configured and pairs are detected; output streams to the Log modal), or
run it manually:

```
python3 src/insta360_scan.py <work_dir> \
    [--interval 2] [--yaws 8] [--clip-dur 6] [--min-gap 30] [--per-file 8] \
    [--jobs 2] [--stitch-size 3840x1920] [--clip-size 1920x1080]
```

## How it works

1. **Scan** — the low-res LRV is decoded on the GPU (or the CPU) and projected to equirect (ffmpeg `v360`) and
   the views out of 8 directions that do not look ahead (4 or 5 of them) are
   CLIP-scored every 2 s with your `[clip_prompts]` plus anti-helmet
   negatives. Cached per file (`_autoframe/insta360/raw/`); another direction
   ahead only scores the views that are missing.
2. **Select** — top windows per file (score peaks, min gap), each with its
   winning yaw.
3. **Stitch** — one `MediaSDKTest` call per pair exports the frames of all
   selected windows (the SDK seeks, so cost scales with window count, not
   file length) in `stitch_size` with FlowState. The horizon
   stays level regardless of how the camera was mounted — orientation comes
   from the gyro.
4. **Assemble** — each window becomes an NVENC clip of `clip_size` (BT.709, 4:2:0) with audio from
   the source `.insv` and `creation_time` metadata, so multicam sync and the
   chronological arc work exactly like for any other camera. By default an
   **object-lock tracker** (reproject–track–recenter, CSRT/MIL) follows the
   scan-chosen subject through the window — a hill or landmark stays in
   frame while the bike moves — with an angular-velocity clamp (40°/s) and a
   smoothed trajectory. FlowState gives the stitched picture a heading of its
   own, so the direction the scan picked is first found again by matching it
   with the preview (`heading_shift()`). The centre of the view never turns into the
   hemisphere ahead. When tracking is unreliable the clip falls back to a
   fixed yaw. Disable with `--no-track`. The views are cut out on the GPU,
   or with OpenCV on the CPU when there is no CUDA.
5. **Merge** — `scene_scores_allcam.csv`, `camera_sources.csv`
   (camera=`360`), `duration_cache.json` and a pool thumbnail per clip.

Several recordings are worked on at once (`jobs`). Every line of the log about one of
them starts with its name, and `[ 5/14] recordings ready` counts the finished ones. A
recording that fails does not stop the others; the next scan tries it again.

Re-runs are incremental: scan results and assembled window sets are cached;
changing prompts or parameters invalidates exactly the affected phase.

## Names, clock and role in the film

- Clips are called `<recording>-360-clip-NNN` (`source_name()` in
  `src/cameras.py`), because another camera of the project may have recordings
  of the same name. Clips from before that are renamed by the next Analyze, not
  stitched again; bans and stars follow, and clips of the other camera that had
  been overwritten are cut again from their recordings.
- 360 stays a camera of its own for colours, quality scale, clock and logs. In
  the film it counts as the second camera (`b` in the camera pattern) together
  with `back`; without `back` it is the second camera itself (`film_roles()`).

## Where "ahead" is

The value of the 360 camera is the views the helmet camera does not have, so the
half of the sphere around the direction of travel is never used
(`FORWARD_EXCLUDE_HALF_DEG`). Yaw 0 of the camera is an axis of its body, not the
road, and the camera gets turned on its mount: in one trip (2025/04-Grecja) the road
lies anywhere from 15° to 80°, and on four of ten days it moved by 25-40° after a stop.

So with `forward_yaw_deg = auto` (the default) it is measured in **every recording**
(`src/travel_direction.py`, about 3 s each): while riding, everything in the picture
drifts away from the point the bike is heading for. Eight moments of the preview are
looked at and at least half of them have to agree. A recording that hardly moves takes
the direction of the nearest one. The results are kept in
`_autoframe/insta360/forward.json` and shown in Project next to the 360 camera; the
log of the scan names the direction and its origin for every recording.

A number in **Project > 360 camera > Ahead at** (or `[insta360] forward_yaw_deg`)
replaces the measurement for all recordings of the project. It is only needed when
clips clearly look the wrong way.

## Clips that are made again

The marker of a finished recording (`_autoframe/insta360/done/`) holds everything its
clips depend on: the windows, the length and size of the clips, the size of the
stitched picture, the stitching method, tracking, the direction ahead and the way view
directions are translated (`VIEW` in `src/insta360_scan.py`). When any of it
changes, the next scan makes the clips again and the log says how many and why:

```
106 clip(s) of 14 recording(s) to make: made before the view direction and proportions were corrected
```

The old clips stay until the new ones are ready. Bans and stars move to the new clips
by their place in the recording, like after any other scan.

## Licensing note

The MediaSDK EULA allows using the SDK only to build software for Insta360
products and forbids redistributing it standalone or combining it with
copyleft-licensed code in one program. ai-autoedit (AGPL + Commons Clause)
therefore calls the SDK strictly as an **external user-supplied binary** via
subprocess — do not commit any part of the SDK to the repository.
