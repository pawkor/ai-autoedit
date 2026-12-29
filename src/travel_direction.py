"""Where "ahead" is in the panorama of a 360 camera, from the motion of the picture:
while riding everything drifts away from the point the bike is heading for."""
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

W, H = 1024, 512
FRAMES = 7                  # one after another, ~0.2 s
MOMENTS = 8                 # looked at in every recording
AGREE_DEG = 15.0            # moments this close show the same direction
MIN_AGREE = 3


def _rays(points):
    import numpy as np
    lon, lat = (points[:, 0] / W - 0.5) * 2 * np.pi, (points[:, 1] / H - 0.5) * np.pi
    return np.stack([np.sin(lon) * np.cos(lat), np.sin(lat), np.cos(lon) * np.cos(lat)], 1)


def _heading(a, b) -> float | None:
    """
    Degrees (0-360) of the direction of travel out of the directions a of points in one
    frame and b of the same points a moment later (unit vectors, x right, y down,
    z = yaw 0). None when it cannot be told. The turn between the frames is allowed for:
    this is the essential matrix of two spherical pictures, by RANSAC.
    """
    import numpy as np
    moved = np.arccos(np.clip((a * b).sum(1), -1, 1)) > np.radians(0.4)    # not the bike itself
    a, b = a[moved], b[moved]
    if len(a) < 60:
        return None
    rows = (b[:, :, None] * a[:, None, :]).reshape(-1, 9)
    rng = np.random.default_rng(1)
    picks = np.stack([rng.choice(len(a), 8, replace=False) for _ in range(1500)])
    guesses = np.linalg.svd(rows[picks])[2][:, -1].reshape(-1, 3, 3)
    normals = np.einsum("kij,mj->kmi", guesses, a)
    normals /= np.linalg.norm(normals, axis=2, keepdims=True) + 1e-12
    fits = np.abs(np.einsum("kmi,mi->km", normals, b)) < np.radians(0.25)
    good = fits[fits.sum(1).argmax()]
    u, _, vt = np.linalg.svd(np.linalg.svd(rows[good])[2][-1].reshape(3, 3))
    quarter = np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1.0]])
    best = (0.0, None)
    for turn in (u @ quarter @ vt, u @ quarter.T @ vt):
        turn = turn * np.sign(np.linalg.det(turn))
        if np.trace(turn) < 2.8:            # no bike turns 25 degrees in 0.2 s
            continue
        drift = b[good] - a[good] @ turn.T
        for way in (u[:, 2], -u[:, 2]):
            best = max(best, (float((drift @ way < 0).mean()), tuple(way)), key=lambda x: x[0])
    share, way = best
    if share < 0.72 or abs(way[1]) > 0.34:   # points must drift back, the road is level
        return None
    return float(np.degrees(np.arctan2(way[0], way[2])) % 360)


def _at(ffmpeg: str, lrv: Path, equirect: str, t: float) -> float | None:
    import cv2
    import numpy as np
    raw = subprocess.run(
        [ffmpeg, "-v", "quiet", "-ss", f"{t:.2f}", "-i", str(lrv), "-frames:v", str(FRAMES),
         "-vf", f"{equirect}:w={W}:h={H}", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    if len(raw) < FRAMES * W * H:
        return None
    pictures = np.frombuffer(raw, np.uint8)[:FRAMES * W * H].reshape(FRAMES, H, W)
    first = cv2.goodFeaturesToTrack(pictures[0], 2500, 0.005, 6)
    if first is None:
        return None
    now, kept = first, np.ones(len(first), bool)
    flow = {"winSize": (15, 15), "maxLevel": 3}
    for one, other in zip(pictures, pictures[1:]):
        there, ok, _ = cv2.calcOpticalFlowPyrLK(one, other, now, None, **flow)
        back, ok_back, _ = cv2.calcOpticalFlowPyrLK(other, one, there, None, **flow)
        kept &= (ok[:, 0] > 0) & (ok_back[:, 0] > 0) & (np.linalg.norm((back - now)[:, 0], axis=1) < 0.7)
        now = there
    return _heading(_rays(first[kept, 0]), _rays(now[kept, 0])) if kept.any() else None


def _agreed(found: list[float]) -> float | None:
    """The direction most moments agree on."""
    if not found:
        return None
    near = [[y for y in found if abs((y - x + 180) % 360 - 180) < AGREE_DEG] for x in found]
    best = max(near, key=len)
    if len(best) < max(MIN_AGREE, len(found) / 2):
        return None
    turned = sorted((y - best[0] + 180) % 360 - 180 for y in best)
    return round((best[0] + turned[len(turned) // 2]) % 360, 1)


def ahead(ffmpeg: str, lrv: Path, equirect: str, duration: float) -> float | None:
    """Yaw of "ahead" in a recording. equirect: the ffmpeg filter that turns its picture
    into the panorama. None when it hardly moves or the moments do not agree."""
    with ThreadPoolExecutor(4) as pool:
        found = pool.map(lambda k: _at(ffmpeg, lrv, equirect, duration * (k + 0.5) / MOMENTS), range(MOMENTS))
        return _agreed([x for x in found if x is not None])
