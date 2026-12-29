"""Whether something close to the road hides the view to the side.

While riding, what is close moves through the picture faster than what is far. The road
itself tells how fast: near means closer than NEAR_HEIGHTS times the height of the lens."""
import numpy as np

import bike_view

W, H, FOV = 240, 135, 100.0
EVERY_S = 1.0               # one pair of frames
NEAR_HEIGHTS = 10.0         # about 13 m
MIN_SHIFT = 0.35            # pixels between two frames, less is not told from noise
BAND = (8.0, 30.0)          # degrees above the horizon, where an open side shows sky or what is far
BLOCKED = 0.5               # share of that band, on average over a clip

RULE = [NEAR_HEIGHTS, list(BAND), BLOCKED]    # clips of the sides are made again when it changes

_FOCAL = W / 2 / np.tan(np.radians(FOV / 2))
_RAYS = bike_view.view_rays(FOV, W, H)
_BELOW = np.arange(H) - H / 2 + 0.5       # rows below the horizon
_HEIGHT = np.degrees(np.arctan(-_BELOW / _FOCAL))
_IN_BAND = (_HEIGHT > BAND[0]) & (_HEIGHT < BAND[1])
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
