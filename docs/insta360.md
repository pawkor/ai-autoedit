# Insta360 360° support / Obsługa nagrań 360

AI-reframing of Insta360 X-series 360° recordings: CLIP scans the footage,
picks the best moments of **three views chosen by where the rider is**, the Insta360 MediaSDK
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
- NVIDIA GPU (the stitcher and the CLIP scan both use it). Stitching on it needs the
  graphics part of the driver on the Docker host, see "Stitching on the GPU".

## Configuration

```ini
[paths]
insta360_mediasdk = insta360-sdk/opt-extract/opt/MediaSDK-3.1.5-linux/bin/MediaSDKTest
```

```ini
[insta360]
clips = rear 4, left 2, right 2
jobs = 3
accel = auto
stitch_size = 5760x2880
clip_size = 2560x1440
forward_yaw_deg = auto
auto_scan = true
```

| Key | Meaning |
|-----|---------|
| `clips` | Clips of a recording by view, see below. A view that is not named or has 0 is not used. |
| `jobs` | Recordings stitched at once (1-8). Each takes about 1.5 GB on the card, so 3 is right for 8 GB. |
| `accel` | `auto`: MediaSDK on the GPU when it works, `cpu`: never. |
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
    [--interval 2] [--clip-dur 6] [--min-gap 30] [--clips "rear 4, left 2, right 2"] \
    [--jobs 3] [--accel auto] [--stitch-size 5760x2880] [--clip-size 2560x1440]
```

## How it works

1. **Scan** — where ahead is and where the rider sits is found in the low-res LRV (see
   below). It is then decoded on the GPU (or the CPU), and every 2 s the three views are cut
   out as the clips will show them (same direction, tilt, angle and level) and CLIP-scored with
   your `[clip_prompts]` plus anti-helmet negatives. Every second it is measured how much of
   the side views something close to the road hides (see "Open sides"). Cached per file
   (`_autoframe/insta360/raw/`).
2. **Select** — the best moments of every view, `clips` of each, at least `min-gap` apart
   whatever the view. Scores are compared within a view only: a side always beats a picture
   with the rider in it. A short recording gets fewer clips in the same proportion. Moments
   without the rider on the bike are not used, nor a side while the bike leans so far that
   they would come into it, nor a side hidden by something close. A side without enough good
   moments leaves its clips to the other views; the log says how many and why.
3. **Stitch** — one `MediaSDKTest` call per pair exports the frames of all
   selected windows (the SDK seeks, so cost scales with window count, not
   file length) in `stitch_size` with FlowState. The horizon
   stays level regardless of how the camera was mounted — orientation comes
   from the gyro.
4. **Assemble** — each window becomes an NVENC clip of `clip_size` (BT.709, 4:2:0) with audio from
   the source `.insv` and `creation_time` metadata, so multicam sync and the
   chronological arc work exactly like for any other camera. How the bike
   sits in the stitched picture is first found by matching it with the preview five times a
   second (`attitude()`), because FlowState levels it and gives it a heading of its own.
   The rear view is locked to the bike and follows nothing. In the side views an
   **object-lock tracker** (reproject–track–recenter, CSRT/MIL) follows a hill or landmark,
   sideways only, with a smoothed path and never outside the limits that keep the rider out.
   It turns at most 5° a second (`MAX_DEG_PER_SEC`), 30° in a clip: what is close goes by much
   faster, and following it threw the view from one limit to the other within a second. When it is unreliable the side is locked to the bike as well. Disable with
   `--no-track`. If the bike turns out to lean too far for a side, the same moment is shown in
   another view and the log says so. The views are cut out on the GPU,
   or with OpenCV on the CPU when there is no CUDA.
5. **Merge** — `scene_scores_allcam.csv` (column `view`: rear, left or right), `camera_sources.csv`
   (camera=`360`), `duration_cache.json` and a pool thumbnail per clip.

Several recordings are worked on at once (`jobs`). Every line of the log about one of
them starts with its name, and `[ 5/14] recordings ready` counts the finished ones. A
recording that fails, also while it is scored, does not stop the others, see
"Recordings that fail".

Re-runs are incremental: scan results are cached and only missing clips are stitched, see
"Clips that stay and clips that are made again".

## Recordings that fail

An error stays with its recording: the others are scored and stitched. A failed one keeps the
clips of an earlier scan, with their place in the pool and their bans and stars, and leaves no
incomplete cache. The next scan tries it again. `insta360/last_scan.json` holds the reason per
recording, written from the start of the scan, so it is right as well when the scan breaks off.

`ending()` turns it into the last lines of the log, both after Analyze and after a scan started by
hand: how many recordings have no new clips, which and why, and that Analyze has to run again.
Analyze itself does not fail, as the clips of the other cameras are ready.

Scoring needs about 5 GB on the card. Of SigLIP2 only the picture part stays there, and the person
finder runs on the CPU. When memory runs out anyway, the same pictures are scored again in
smaller batches (64, 32, … `SMALLEST_BATCH` = 4), and only then the recording fails.

## Stitching on the GPU

MediaSDK always decodes and computes the optical flow on the card. But it draws the panorama with
OpenGL, and without NVIDIA's OpenGL driver in the container that is done in software (Mesa) by some
five CPU cores per recording. This part is what "stitching on the CPU" and `accel = cpu` mean.

- **The driver comes from the Docker host.** The container toolkit copies it into the container at
  every start, but only what the host has. A host set up for CUDA alone lacks the package
  `libnvidia-gl`; it must have exactly the version of the other driver packages. The image contains
  no driver, so after a driver update a restart of the container is enough.
- `src/nvidia_egl.json` tells libglvnd to use it, for the MediaSDK process only.
- Vulkan (`-image_processing_accel auto`) is not used: it crashes here, `libMediaSDK.so` hides the
  Vulkan loader with symbols of its own. With `LD_PRELOAD=libvulkan.so.1` it runs, but the pictures
  are black with NVIDIA's OpenGL, and with Mesa's it is no faster than the CPU.

The log says `Stitching on the GPU`, or in one line why not. When MediaSDK crashes, returns black
frames or writes no new frame for 90 s (`STALL_SEC`), it is stopped. Windows that are complete are
kept, the rest of the recording and all later ones are drawn on the CPU until the end of the scan.
The next scan tries the GPU again. Which of the two made a clip does not matter to the next scan.

Without memory on the card MediaSDK hangs, or goes on with a worse seam, so nothing of such a run is
kept. So every start needs 1.8 GB of free memory: recordings start one after the other and wait
for those already running. For other programs a scan waits 5 minutes in all; if there is still no
room, the clip is left out and the next scan tries again.

## Names, clock and role in the film

- Clips are called `<recording>-360-clip-NNN` (`source_name()` in
  `src/cameras.py`), because another camera of the project may have recordings
  of the same name. Clips from before that are renamed by the next Analyze, not
  stitched again; bans and stars follow, and clips of the other camera that had
  been overwritten are cut again from their recordings.
- 360 stays a camera of its own for colours, quality scale, clock and logs. In
  the film it counts as the second camera (`b` in the camera pattern) together
  with `back`; without `back` it is the second camera itself (`film_roles()`).
- The quality of a clip is compared within its view: a rear view always has the
  rider in it and would lose to every side view otherwise.
- The film shows the views in the proportion of `clips`, in every eight 360 shots
  in a row. It is an aim: a view with too few clips leaves its shots to the
  others, and the rules about places, moments and the camera pattern come first.

## The three views

`src/bike_view.py` finds the bike and its rider in every recording: while riding they stay in
place in the picture and everything else moves. 40 moments are compared; the level comes from
the accelerometer in the `.insv`. All recordings of a day show the same bike, so they vote on
the outline, and one whose outline is only turned had its direction ahead measured wrong: it is
corrected, and the log says so. A recording that stands or is too dark takes the outline of the
nearest one. Kept in `_autoframe/insta360/bike/`.

| View | Angle | Direction |
|------|-------|-----------|
| `rear` | 117° | Camera ahead of the rider: turned towards them so that helmet and shoulders are whole, the road behind beside them, and tilted 8° down so that a mirror and the hand show (`REAR_PITCH`). Camera behind the rider: straight back, level. Locked to the bike. |
| `left`, `right` | 100° | 90° to the ride. Turned away from the rider, at most 15° past that line, and if that is not enough narrowed, down to 85°. A bit of the bike at the lower edge may stay. Always tilted 4° up (`SIDE_PITCH`): the horizon a little below the middle, less asphalt. |

The tilt is a choice, not a measurement: InstaStudio exports of the same recordings look 5.2°
down in 12 of 14, but turned more towards the handlebar. Scoring, the check that the rider is whole and the clip all use it, and another value
scores and makes the clips again.

A rider who stands on the pegs would be cut off at the top, and the usual picture does not tell
that reliably. So the scan also looks for the person in the rear view (`cut_off()`, YOLO,
`src/yolo11n.pt`): a moment with the helmet at the upper edge does not count as seated and no
clip, of any view, is taken there. Without the detector the scan goes on and says so in the log.

### Open sides

A rock, a wall, bushes or a lorry right beside the road make a side worthless, a cliff across
the valley does not. The scores cannot tell them apart, the movement can: what is close goes
through the picture faster (`src/roadside.py`). Once a second two frames 1/30 s apart are
compared after taking out the shaking of the camera (gyroscope). The road below the horizon
tells how fast the bike goes, and everything nearer than ten times the height of the lens,
about 13 m, counts as near. A side is refused when near things take, on average over the clip,
45% of the band 8-30° above the horizon, where an open view shows sky or something far. So a
tree or a pole passing by does no harm, and neither does a barrier.

Judged on 262 moments of 15 days seen by eye: 2 of 60 hidden sides get through, 16 of 165
good ones are refused; 37 were neither. What gets through are slopes some 15 m away. At
walking pace and in the dark the movement says less.

A side that looks against the sun shows a slope or a wood without light. It is refused when the
sun, or the brightest cloud, is within 45° of the middle of the view and at least 10% of the band
from 8° below to 30° above the horizon is land that is nearly black and has no colour but the
blue of the haze. The sea, a plain or a valley under the same sun stay. Of the 262 moments this
refuses 10 that were hidden as well, 1 of the unclear ones and 2 of the 165 good ones.

A side that cannot be shown without the rider is dropped and its clips go to the other views.
The view of a clip counts for bans and stars: a clip of the same moment in another view is
another clip and does not take over the mark. Build Timeline logs how many 360 shots of each
view are in the film.

### A gravel road up to a summit

When Analyze has found one (`src/gravel.py`, `[music_driven] climb_story`), the scan adds clips
for the end of the film: every view of the first part and of the rest of the climb, the arrival
and two moments of the summit in the rear view, where the bike may stand and nobody has to sit
on it. They are numbered from 501, do not count in `clips` and change no other clip. When the
road is not found any more, they are removed.

## Where "ahead" is

The value of the 360 camera is the views the helmet camera does not have, so nothing
looks ahead. Yaw 0 of the camera is an axis of its body, not the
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

## Clips that stay and clips that are made again

`_autoframe/insta360/done/<recording>.json` holds the moment, view and score of every clip and
everything it depends on: its length and size, the size of the stitched picture, the stitching
method, tracking, the direction ahead, the angles of its view and the
way views are made (`VIEW` in `src/insta360_scan.py`). A clip for which all of that still holds
stays, unless it shows a side that is refused by now (see "Open sides"), with its score and marks, whatever happens to the others; new moments are chosen around
it and only those go through the MediaSDK. The log says how many stay and why the others are made:

```
52 clip(s) stay as they are
52 clip(s) of 13 recording(s) to make: changed: view angles, tracking
```

When `clips`, the prompts, the interval or the gap change, all moments are chosen again, and a
clip stays when its own is among them. Records of the older kind, one for the whole recording,
are read as well.

The record is written after every clip, and a finished recording goes to the pool at once. So a
scan may be stopped at any point: the next one makes only what is missing.

An old clip stays until its new one is ready. Bans and stars move to the new clips
by their place in the recording, like after any other scan.

## Licensing note

The MediaSDK EULA allows using the SDK only to build software for Insta360
products and forbids redistributing it standalone or combining it with
copyleft-licensed code in one program. ai-autoedit (AGPL + Commons Clause)
therefore calls the SDK strictly as an **external user-supplied binary** via
subprocess — do not commit any part of the SDK to the repository.
