"""Where the bike and its rider are in the picture of a 360 camera, and the views that
follow from it. While riding they stay in place and everything else moves.

Bike coordinates: x right, y down, z ahead, level; yaw 0 = ahead, 90 = right, 180 = behind."""
import functools
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

W, H = 512, 256             # of the outline, a panorama in bike coordinates
MOMENTS = 40                # looked at in every recording
MIN_RIDING = 8              # of them, or there is nothing to tell the bike from the rest
STAYS = 0.6                 # correlation over time of a part that stays in place
SAME_BIKE = 0.6             # overlap of the outlines of two recordings with one mount
SEATED = 0.2                # rider_there(): below, they stand beside the bike or it is parked
AS_USUAL = 0.8              # share of the usual rider_there(): below, they stand on the pegs or lean over

SENSOR_HZ, LEAN_HZ = 500, 50
FIRST_FRAME_S = 1.35        # the sensors start that much before the picture
RIDING_MS, LEAN_SETTLES_S = 16.0, 12.0
SHAKES = 0.14               # rad/s: 99% of moments of a ride have more, 95% of the stops less

FOV = {"rear": 117.0, "left": 100.0, "right": 100.0}
REAR_PITCH = -8.0           # degrees to the horizon with the rider in the picture: the user's choice, mirror and hand show
SIDE_PITCH = 4.0            # the horizon a little below the middle: less asphalt, the tops of the hills stay in
MIN_SIDE_FOV = 85.0
MAX_TURN = 15.0             # of a side view, away from 90 degrees to the ride
MAX_TRACK_BACK = 40.0       # how far behind 90 degrees tracking may take it
# What may be seen of the bike in a side view: a bit at the lower edge
MAX_SHARE, MAX_HEIGHT = 0.02, 0.15
RIDER_DEG = 25.0            # helmet to shoulders, from the top down
RIDER_MOVES = 3.0           # degrees, room for that around helmet and shoulders beside a side view
EDGE = 0.04                 # of the picture, free around the rider

_TRAILER_END = b"8db42d694ccc418790edff439fe026bf"


# ── how the camera sits ──────────────────────────────────────────────────────

def _sensors(path: Path) -> np.ndarray | None:
    """n x 6 out of the trailer of an .insv file, SENSOR_HZ of them a second: acceleration
    in g and turning in rad/s, by the camera's own panorama (x right, y down, z = yaw 0)."""
    size = path.stat().st_size
    with open(path, "rb") as f:
        f.seek(-78, 2)
        head = f.read(78)
        if head[-32:] != _TRAILER_END:
            return None
        length, end = struct.unpack_from("<I", head, 38)[0], 78
        while True:
            kind, n = struct.unpack_from("<HI", head)
            end += n
            if end + 6 > min(length, size):
                return None
            f.seek(-end, 2)
            if kind == 0x300:
                data = f.read(n)
                break
            end += 6
            f.seek(-end, 2)
            head = f.read(6)
    for step, kind in ((56, "<f8"), (20, "<u2")):        # two layouts, nothing says which
        rows = np.frombuffer(data[:n // step * step], [("t", "<u8"), ("v", kind, 6)])["v"]
        if step == 20:
            rows = (rows.astype(np.float32) - 32768) / 1000
        with np.errstate(all="ignore"):
            if len(rows) and 0.7 < np.linalg.norm(np.median(rows[:, :3], 0)) < 1.3:
                return rows[:, [2, 0, 1, 5, 3, 4]] * [-1, -1, 1, -1, -1, 1]
    return None


def sensors(path: Path) -> np.ndarray | None:
    try:
        return _sensors(path)
    except (OSError, struct.error):
        return None


def up_in_camera(readings: np.ndarray | None) -> np.ndarray:
    """Up on the bike in the camera's own panorama. A bike leans into its turns, so gravity
    as felt on it always points along its height."""
    if readings is None:
        return np.array([0.0, -1.0, 0.0])
    up = np.median(readings[:, :3], 0)
    return up / np.linalg.norm(up)


def leans(readings: np.ndarray | None, axes: np.ndarray) -> np.ndarray:
    """How far the bike leans to the right, degrees, LEAN_HZ times a second from the first
    frame on. Gravity as felt cannot tell, see up_in_camera(): the turns do, and slowly the
    lean that the speed of the turn calls for."""
    if readings is None:
        return np.zeros(1)
    step = SENSOR_HZ // LEAN_HZ
    n = len(readings) // step
    turning = readings[:n * step, 3:].reshape(n, step, 3).mean(1)
    turning = (turning - np.median(turning, 0)) @ axes.T
    called_for = np.arctan(RIDING_MS * turning[:, 1] / 9.81)
    lean, result = 0.0, np.empty(n)
    for k in range(n):
        lean += (turning[k, 2] + (called_for[k] - lean) / LEAN_SETTLES_S) / LEAN_HZ
        result[k] = lean
    return np.degrees(result[round(FIRST_FRAME_S * LEAN_HZ):])


def lean_at(lean: np.ndarray, t: float) -> float:
    return float(lean[max(0, min(len(lean) - 1, round(t * LEAN_HZ)))])


def moving(readings: np.ndarray | None, start: float, end: float) -> bool:
    """Whether the bike rides from start to end (s): a standing one does not shake."""
    if readings is None:
        return True
    step = SENSOR_HZ // LEAN_HZ
    first, last = (round((t + FIRST_FRAME_S) * LEAN_HZ) * step for t in (start, end))
    turning = readings[first:last, 3:]
    turning = turning[:len(turning) // step * step].reshape(-1, step, 3).mean(1) - np.median(readings[::50, 3:], 0)
    halves = np.array_split((turning ** 2).sum(1), 2)
    return all(len(h) and np.sqrt(h.mean()) >= SHAKES for h in halves)


def turning_at(readings: np.ndarray | None, t: float, dt: float) -> np.ndarray:
    """rad/s of the camera around its own axes, on average from t to t + dt."""
    if readings is None:
        return np.zeros(3)
    first = round((t + FIRST_FRAME_S) * SENSOR_HZ)
    there = readings[first:first + max(1, round(dt * SENSOR_HZ)), 3:]
    return there.mean(0) - np.median(readings[::50, 3:], 0) if len(there) else np.zeros(3)


def ray(yaw: float) -> np.ndarray:
    return np.array([np.sin(np.radians(yaw)), 0.0, np.cos(np.radians(yaw))])


def bike_axes(up: np.ndarray, forward: float) -> np.ndarray:
    """3x3: rows are right, down and ahead of the bike in camera coordinates."""
    ahead = ray(forward)
    ahead = ahead - up * (ahead @ up)
    ahead /= np.linalg.norm(ahead)
    return np.stack([np.cross(-up, ahead), -up, ahead])


# ── the outline ──────────────────────────────────────────────────────────────

def _directions(w: int, h: int) -> np.ndarray:
    lon = ((np.arange(w) + 0.5) / w - 0.5) * 2 * np.pi
    lat = ((np.arange(h) + 0.5) / h - 0.5) * np.pi
    lon, lat = np.meshgrid(lon, lat)
    return np.stack([np.sin(lon) * np.cos(lat), np.sin(lat), np.cos(lon) * np.cos(lat)], -1)


def _sample(panorama: np.ndarray, rays: np.ndarray, nearest: bool = False) -> np.ndarray:
    import cv2
    h, w = panorama.shape[:2]
    x = (np.arctan2(rays[..., 0], rays[..., 2]) / (2 * np.pi) + 0.5) * w - 0.5
    y = (np.arcsin(np.clip(rays[..., 1], -1, 1)) / np.pi + 0.5) * h - 0.5
    return cv2.remap(panorama, x.astype(np.float32), y.astype(np.float32),
                     cv2.INTER_NEAREST if nearest else cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)


def to_bike(panorama: np.ndarray, axes: np.ndarray) -> np.ndarray:
    return _sample(panorama, _directions(W, H) @ axes)


def _moment(ffmpeg: str, lrv: Path, equirect: str, t: float) -> np.ndarray | None:
    """The gray panorama at t, None when the bike stands."""
    import cv2
    w, h = 2 * W, 2 * H
    raw = subprocess.run(
        [ffmpeg, "-v", "quiet", "-threads", "1", "-ss", f"{t:.2f}", "-i", str(lrv), "-frames:v", "4",
         "-vf", f"{equirect}:w={w}:h={h}", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    if len(raw) < 4 * w * h:
        return None
    pictures = np.frombuffer(raw, np.uint8)[:4 * w * h].reshape(4, h, w)
    points = cv2.goodFeaturesToTrack(pictures[0], 800, 0.01, 8)
    if points is None:
        return None
    there, ok, _ = cv2.calcOpticalFlowPyrLK(pictures[0], pictures[3], points, None, winSize=(15, 15), maxLevel=3)
    moved = np.linalg.norm((there - points)[:, 0], axis=1)[ok[:, 0] > 0] > 1
    return pictures[0] if len(moved) and moved.mean() > 0.35 else None


def riding(ffmpeg: str, lrv: Path, equirect: str, duration: float) -> list[np.ndarray]:
    """Gray panoramas (camera coordinates) from all over a recording, taken while riding."""
    with ThreadPoolExecutor(8) as pool:
        found = pool.map(lambda k: _moment(ffmpeg, lrv, equirect, duration * (k + 0.5) / MOMENTS), range(MOMENTS))
        return [x for x in found if x is not None]


def _likeness(picture: np.ndarray, usual: np.ndarray) -> np.ndarray:
    """Per pixel: how much its surroundings look like they usually do, -1 to 1."""
    import cv2
    a, b = picture.astype(np.float32), usual.astype(np.float32)
    mean = lambda x: cv2.blur(x, (7, 7), borderType=cv2.BORDER_REFLECT)
    ma, mb = mean(a), mean(b)
    return (mean(a * b) - ma * mb) / np.sqrt((mean(a * a) - ma * ma + 6) * (mean(b * b) - mb * mb + 6))


def outline_of(pictures: list[np.ndarray]) -> dict | None:
    """
    pictures: panoramas in bike coordinates, taken while riding.
    {"outline": bool, the bike with its rider; "usual": what the panorama mostly looks like}.
    None when they cannot be told from the rest.
    """
    import cv2
    if len(pictures) < MIN_RIDING:
        return None
    stack = np.stack(pictures).astype(np.float32)
    usual = np.median(stack, 0)
    stays = np.median(np.stack([_likeness(p, usual) for p in stack]), 0)
    varies = np.median(np.abs(stack - usual), 0)

    side = W // 4                                   # the picture goes round
    wide = lambda x: np.hstack([x[:, -side:], x, x[:, :side]])
    firm = (stays > STAYS).astype(np.uint8)
    firm[:int(H * 0.52)] = 0                        # the horizon may stay in place as well
    firm = wide(firm)
    count, label, stat, _ = cv2.connectedComponentsWithStats(cv2.dilate(firm, np.ones((5, 5), np.uint8)))
    bike = [i for i in range(1, count) if stat[i, cv2.CC_STAT_AREA] > 0.004 * W * H
            and stat[i, cv2.CC_STAT_TOP] + stat[i, cv2.CC_STAT_HEIGHT] > H * 0.7]
    firm = np.isin(label, bike) & (firm > 0)
    if not firm.any():
        return None

    # Its dark or plain parts and the helmet, which turns, by what they look like
    near = cv2.distanceTransform((~firm).astype(np.uint8), cv2.DIST_L2, 5) < 18 / 180 * H
    between = np.logical_or.accumulate(firm, 0) & np.logical_or.accumulate(firm[::-1], 0)[::-1]
    guess = np.where(firm, cv2.GC_FGD, np.where(between, cv2.GC_PR_FGD, np.where(near, cv2.GC_PR_BGD, cv2.GC_BGD)))
    guess = guess.astype(np.uint8)
    looks = np.dstack([wide(usual), wide(stays).clip(0, 1) * 255, (wide(varies) * 5).clip(0, 255)]).astype(np.uint8)
    cv2.setRNGSeed(1)
    cv2.grabCut(looks, guess, None, np.zeros((1, 65)), np.zeros((1, 65)), 4, cv2.GC_INIT_WITH_MASK)
    found = np.isin(guess, (cv2.GC_FGD, cv2.GC_PR_FGD)).astype(np.uint8)
    disc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))         # strips of the horizon go
    found = cv2.morphologyEx(found, cv2.MORPH_OPEN, disc) | firm
    count, label, stat, _ = cv2.connectedComponentsWithStats(found.astype(np.uint8))
    found = np.isin(label, [i for i in range(1, count) if stat[i, cv2.CC_STAT_AREA] > 0.004 * W * H])[:, side:-side]
    if not 0.03 < found.mean() < 0.35:
        return None
    return {"outline": found, "usual": usual.astype(np.uint8)}


def _overlap(a: np.ndarray, b: np.ndarray) -> float:
    return float((a & b).sum() / max(1, (a | b).sum()))


def agree(outlines: list[np.ndarray | None]) -> list[tuple[int | None, float, np.ndarray | None]]:
    """
    For every recording of a day: (the one whose outline it takes, degrees its direction
    ahead is off, outline). In bike coordinates the bike looks the same in all of them, however the
    camera was turned, so the nearest ones that look alike decide by majority. One that looks
    like no other had its direction ahead wrong, or takes the outline of the nearest.
    """
    known = [i for i, x in enumerate(outlines) if x is not None]
    near = lambda i, among: sorted(among, key=lambda j: (abs(j - i), j > i))
    like = {i: [j for j in known if j != i and _overlap(outlines[i], outlines[j]) >= SAME_BIKE] for i in known}
    sure = [i for i in known if like[i]] or known[:1]
    voted = {i: np.mean([outlines[j] for j in [i, *near(i, like[i])[:4]]], axis=0) > 0.5 for i in sure}
    result = []
    for i, own in enumerate(outlines):
        if i in voted:
            result.append((i, 0.0, voted[i]))
            continue
        if not sure:
            result.append((None, 0.0, None))
            continue
        j = near(i, sure)[0]
        turned = {s: _overlap(np.roll(own, s, 1), voted[j]) for s in range(-W // 2, W // 2, 2)} if own is not None else {0: 0.0}
        best = max(turned, key=turned.get)
        off = best / W * 360 if turned[best] > max(0.5, 2 * turned[0]) else 0.0
        result.append((j, off, voted[j]))
    return result


def rider_mark(outline: np.ndarray, usual: np.ndarray) -> np.ndarray:
    """bool: the lines that make out the rider in the usual picture."""
    import cv2
    _, part = rider_of(outline) or (0.0, outline)
    wide = cv2.dilate(np.hstack([part] * 3).astype(np.uint8), np.ones((9, 9), np.uint8))[:, W:2 * W] > 0
    look = usual.astype(np.float32)
    lines = cv2.magnitude(cv2.Sobel(look, cv2.CV_32F, 1, 0), cv2.Sobel(look, cv2.CV_32F, 0, 1))
    return wide & (lines > np.median(lines[wide]))


def seated(likeness: list[float]) -> float:
    """rider_there() from which on they sit as they do for most of the recording."""
    there = [x for x in likeness if x >= SEATED]
    return max(SEATED, AS_USUAL * float(np.median(there))) if there else SEATED


def rider_there(picture: np.ndarray, usual: np.ndarray, mark: np.ndarray) -> float:
    """How much a panorama (gray, bike coordinates) shows the rider on the bike, see SEATED."""
    return float(_likeness(picture, usual)[mark].mean())


# ── the views ────────────────────────────────────────────────────────────────

def view_rays(fov: float, w: int, h: int) -> np.ndarray:
    """Unit directions of a flat view with square pixels, x right, y down, z into it."""
    reach = np.tan(np.radians(fov / 2))
    x, y = np.meshgrid(np.linspace(-reach, reach, w), np.linspace(-reach, reach, h) * h / w)
    rays = np.stack([x, y, np.ones_like(x)], -1)
    return rays / np.linalg.norm(rays, axis=-1, keepdims=True)


def facing(yaw: float, pitch: float = 0.0) -> np.ndarray:
    """3x3 for rays @ facing(yaw, pitch): a view into its panorama. Pitch up is positive."""
    into, up, tilt = ray(yaw), np.array([0.0, -1.0, 0.0]), np.radians(pitch)
    into, down = into * np.cos(tilt) + up * np.sin(tilt), into * np.sin(tilt) - up * np.cos(tilt)
    return np.stack([ray(yaw + 90), down, into])


def leaning(degrees: float) -> np.ndarray:
    """Pose of a bike that leans to the right: rows are its right, down and ahead in a level
    picture where yaw 0 is the way it goes."""
    c, s = np.cos(np.radians(degrees)), np.sin(np.radians(degrees))
    return np.array([[c, s, 0.0], [-s, c, 0.0], [0.0, 0.0, 1.0]])


UPRIGHT = (np.eye(3),)
_small_rays = functools.cache(lambda fov: view_rays(fov, 160, 90))


def seen_in(outline: np.ndarray, yaw: float, fov: float, pose: np.ndarray = UPRIGHT[0],
            pitch: float = 0.0) -> np.ndarray:
    """bool 90 x 160: where a level view shows the outline of the bike in that pose."""
    return _sample(outline.astype(np.uint8), _small_rays(fov) @ facing(yaw, pitch) @ pose.T, nearest=True) > 0


def clean(shown: np.ndarray) -> bool:
    rows = np.flatnonzero(shown.sum(1) > 1)
    return not len(rows) or (shown.mean() <= MAX_SHARE and 1 - rows[0] / shown.shape[0] <= MAX_HEIGHT)


def rider_of(outline: np.ndarray) -> tuple[float, np.ndarray] | None:
    """(yaw, outline of helmet and shoulders) of the rider: the highest part. None when
    only the bike was found, which stays far below the lens."""
    top = np.where(outline.any(0), outline.argmax(0), H)
    if top.min() > (90 + 30) / 180 * H:
        return None
    level = top.min() + RIDER_DEG / 180 * H
    part = outline & (np.arange(H)[:, None] < level)
    head = part & (np.arange(H)[:, None] < top.min() + 10 / 180 * H)
    lon = ((np.arange(W) + 0.5) / W - 0.5) * 2 * np.pi
    yaw = np.angle((head.sum(0) * np.exp(1j * lon)).sum())
    off = np.abs((lon - yaw + np.pi) % (2 * np.pi) - np.pi)
    return float(np.degrees(yaw)) % 360, part & (off < np.radians(35))


def whole(shown: np.ndarray, edge: float = EDGE) -> bool:
    """Whether a view has all of a part: none of it at the left, right or upper edge."""
    h, w = shown.shape
    x, y = max(1, round(edge * w)), max(1, round(edge * h))
    return bool(shown.any() and not (shown[:, :x].any() or shown[:, -x:].any() or shown[:y].any()))


def rear(outline: np.ndarray, poses=UPRIGHT) -> dict:
    """With the rider in front of the lens: the helmet a little left or right of the middle,
    the road behind on the other side. Straight back when the camera sits behind them."""
    yaw, part = rider_of(outline) or (0.0, None)
    off = yaw % 360 - 180
    if abs(off) > 70:
        return PLAIN["rear"]
    ways = [180 + off * share for share in (0.75, 0.85, 1.0, 0.6, 0.5)]
    yaw = next((y for y in ways if all(whole(seen_in(part, y, FOV["rear"], p, REAR_PITCH)) for p in poses)), ways[0])
    yaw = round(yaw, 1)
    return {"yaw": yaw, "pitch": REAR_PITCH, "fov": FOV["rear"], "low": yaw, "high": yaw, "rider": True}


def _with_room(outline: np.ndarray) -> np.ndarray:
    """The outline with the rider wider, as they do not sit still."""
    import cv2
    rider = rider_of(outline)
    if not rider:
        return outline
    size = 2 * round(RIDER_MOVES / 180 * H) + 1
    disc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
    return outline | (cv2.dilate(np.hstack([rider[1]] * 3).astype(np.uint8), disc)[:, W:2 * W] > 0)


def side(outline: np.ndarray, name: str, poses=UPRIGHT) -> dict | None:
    """Across the ride, turned and narrowed only as far as the rider calls for in all of
    the poses. None when they cannot be kept out."""
    outline = _with_room(outline)
    out = 90.0 if name == "right" else 270.0
    back = 1 if name == "right" else -1            # the way towards the rear
    worst = list(poses)                            # the one that failed last comes first

    def ok(turn: float, fov: float) -> bool:
        for k, pose in enumerate(worst):
            if not clean(seen_in(outline, out + back * turn, fov, pose, SIDE_PITCH)):
                worst.insert(0, worst.pop(k))
                return False
        return True

    turns = sorted(np.arange(-MAX_TURN, MAX_TURN + 1), key=lambda t: (abs(t), t))
    if not any(ok(turn, MIN_SIDE_FOV) for turn in turns):
        return None
    for fov in np.arange(FOV[name], MIN_SIDE_FOV - 1, -1.0):
        for turn in turns:
            if ok(turn, fov):
                first = last = turn
                while first - 1 >= -MAX_TURN and ok(first - 1, fov):
                    first -= 1
                while last + 1 <= MAX_TRACK_BACK and ok(last + 1, fov):
                    last += 1
                low, high = sorted((out + back * first, out + back * last))
                return {"yaw": float(out + back * turn), "pitch": SIDE_PITCH, "fov": float(fov),
                        "low": float(low), "high": float(high)}
    return None


# Without an outline: straight back and straight to the sides
PLAIN = {"rear": {"yaw": 180.0, "pitch": 0.0, "fov": FOV["rear"], "low": 180.0, "high": 180.0, "rider": False},
         "left": {"yaw": 270.0, "pitch": SIDE_PITCH, "fov": FOV["left"], "low": 230.0, "high": 285.0},
         "right": {"yaw": 90.0, "pitch": SIDE_PITCH, "fov": FOV["right"], "low": 75.0, "high": 130.0}}


def view(outline: np.ndarray | None, name: str, poses=UPRIGHT) -> dict | None:
    """yaw from the way ahead, pitch to the horizon, fov and how far (low, high) tracking may turn it; None for a
    side that cannot be shown clean in all of the poses."""
    if outline is None:
        return PLAIN[name]
    return rear(outline, poses) if name == "rear" else side(outline, name, poses)


def views(outline: np.ndarray | None) -> dict[str, dict]:
    return {name: v for name in FOV if (v := view(outline, name))}
