"""Whether a side is worth showing: not hidden by something close to the road, and not a
black slope with the sun behind it.

While riding, what is close moves through the picture faster than what is far. The road
itself tells how fast: near means closer than NEAR_HEIGHTS times the height of the lens."""
import numpy as np

import bike_view

W, H, FOV = 240, 135, 100.0
EVERY_S = 1.0               # one pair of frames
NEAR_HEIGHTS = 10.0         # about 13 m
MIN_SHIFT = 0.35            # pixels between two frames, less is not told from noise
BAND = (8.0, 30.0)          # degrees above the horizon, where an open side shows sky or what is far
BLOCKED = 0.45              # share of that band, on average over a clip
MEASURE = [NEAR_HEIGHTS, list(BAND)]      # what the near shares kept with a scan depend on

LAND_BAND = (-8.0, 30.0)    # degrees above the horizon, where land is judged by its light
DARK_GRAY = 50              # land in the light is brighter, land in a shadow at least not blue
DARK = 0.10                 # share of that band, on average over a clip
SUN_AHEAD_DEG = 45.0        # further to the side the sun lights up what is seen

_FOCAL = W / 2 / np.tan(np.radians(FOV / 2))
_RAYS = bike_view.view_rays(FOV, W, H)
_BELOW = np.arange(H) - H / 2 + 0.5       # rows below the horizon
_HEIGHT = np.degrees(np.arctan(-_BELOW / _FOCAL))
_IN_BAND = (_HEIGHT > BAND[0]) & (_HEIGHT < BAND[1])
_ON_LAND = (_HEIGHT > LAND_BAND[0]) & (_HEIGHT < LAND_BAND[1])
_ROAD = (_BELOW > 25) & (_BELOW < 62)


def sky(picture: np.ndarray) -> np.ndarray:
    """bool: plain, not dark, no more red than blue, and joined to the upper edge."""
    import cv2
    gray = cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY)
    edges = cv2.morphologyEx(cv2.GaussianBlur(gray, (3, 3), 0), cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
    blue, green, red = (picture[..., k].astype(int) for k in range(3))
    plain = ((edges < 14) & (blue >= red - 4) & (blue >= green - 6) & (gray > 55)).astype(np.uint8)
    _, part = cv2.connectedComponents(plain)
    return np.isin(part, np.setdiff1d(part[:3], [0]))


def near_share(one: np.ndarray, two: np.ndarray, turn: np.ndarray, turning: np.ndarray, dt: float) -> float:
    """
    Share of the band above the horizon taken by something near. one, two: panoramas
    dt apart; turn: rays of the level side view (pitch 0) into one; turning: rad/s of
    the camera then, so that only its way counts and not its shaking.
    """
    import cv2
    a = bike_view._sample(one, _RAYS @ turn)
    b = bike_view._sample(two, _RAYS @ (turn - np.cross(turning, turn) * dt))
    flow = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM).calc(
        cv2.cvtColor(a, cv2.COLOR_BGR2GRAY), cv2.cvtColor(b, cv2.COLOR_BGR2GRAY), None)
    shift = np.linalg.norm(flow, axis=2)
    road = np.median((shift[_ROAD] / _BELOW[_ROAD, None])[:, 40:-40])       # pixels per row below the horizon
    near = shift > max(road * _FOCAL / NEAR_HEIGHTS, MIN_SHIFT)
    return float((near & ~sky(a))[_IN_BAND].mean())


def blocked(near: list, start: float, end: float) -> bool:
    """near: [[ts, near_share()]]. A tree or a pole passing by is not enough."""
    there = [share for ts, share in near if start <= ts <= end]
    return bool(there) and float(np.mean(there)) >= BLOCKED


def sun_yaw(panorama: np.ndarray, axes: np.ndarray) -> float | None:
    """Where the sun or the brightest cloud is, from the way ahead; axes: of the bike as it leans."""
    import cv2
    level = bike_view.to_bike(panorama, axes)
    burnt = (cv2.GaussianBlur(level.min(2), (3, 3), 0) >= 248).astype(np.uint8)
    h, w = burnt.shape
    burnt[h // 2:] = 0
    n, part, _, middle = cv2.connectedComponentsWithStats(burnt)
    if n < 2:
        return None
    size = np.cos(((np.arange(h) + 0.5) / h - 0.5) * np.pi)          # of a pixel in that row
    largest = 1 + np.argmax([(size @ (part == k)).sum() for k in range(1, n)])
    return float((middle[largest][0] + 0.5) / w * 360 - 180)


def dark_share(panorama: np.ndarray, turn: np.ndarray) -> float:
    """Share of the band around the horizon that is land without light. turn: see near_share()."""
    import cv2
    picture = bike_view._sample(panorama, _RAYS @ turn)
    blue, green, red = (picture[..., k].astype(int) for k in range(3))
    unlit = (cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY) < DARK_GRAY) & (np.maximum(green, red) < blue)
    return float((unlit & ~sky(picture))[_ON_LAND].mean())


def against_the_sun(shares: list[float], suns: list[float | None], yaw: float) -> bool:
    """shares: dark_share(), suns: sun_yaw() of the same moments of a clip that looks at yaw."""
    apart = [abs((sun - yaw + 180) % 360 - 180) for sun in suns if sun is not None]
    return bool(apart) and float(np.median(apart)) <= SUN_AHEAD_DEG and float(np.mean(shares)) >= DARK
