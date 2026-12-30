"""Regression tests for the pure helpers that have bitten us before.

Run: highlight-env/bin/python -m pytest tests/ -q
No GPU, no ffmpeg, no network — everything here must stay runnable on a
bare checkout.
"""
import functools
import os
import time
from pathlib import Path

import numpy as np
import pytest


# ── hf_policy: the "one online check every N days" contract ─────────────────

class TestHfPolicy:
    def _fresh(self, tmp_path, monkeypatch):
        import hf_policy
        monkeypatch.setenv("HF_HOME", str(tmp_path))
        for k in ("HF_ONLINE", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
                  "HF_CHECK_DAYS"):
            monkeypatch.delenv(k, raising=False)
        return hf_policy, tmp_path / ".last_online_check"

    def test_first_run_goes_online_and_creates_marker(self, tmp_path, monkeypatch):
        hp, marker = self._fresh(tmp_path, monkeypatch)
        hp.apply()
        assert os.environ.get("HF_HUB_OFFLINE") is None
        assert marker.exists()

    def test_fresh_marker_forces_offline(self, tmp_path, monkeypatch):
        hp, marker = self._fresh(tmp_path, monkeypatch)
        marker.touch()
        hp.apply()
        assert os.environ.get("HF_HUB_OFFLINE") == "1"
        assert os.environ.get("TRANSFORMERS_OFFLINE") == "1"

    def test_stale_marker_goes_online_and_refreshes(self, tmp_path, monkeypatch):
        hp, marker = self._fresh(tmp_path, monkeypatch)
        marker.touch()
        old = time.time() - 4 * 86400
        os.utime(marker, (old, old))
        hp.apply()
        assert os.environ.get("HF_HUB_OFFLINE") is None
        assert time.time() - marker.stat().st_mtime < 60

    def test_hf_online_overrides_everything(self, tmp_path, monkeypatch):
        hp, marker = self._fresh(tmp_path, monkeypatch)
        marker.touch()
        monkeypatch.setenv("HF_ONLINE", "1")
        hp.apply()
        assert os.environ.get("HF_HUB_OFFLINE") is None

    def test_hf_online_clears_inherited_offline(self, tmp_path, monkeypatch):
        hp, _ = self._fresh(tmp_path, monkeypatch)
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")     # inherited from parent
        monkeypatch.setenv("HF_ONLINE", "1")
        hp.apply()
        assert os.environ.get("HF_HUB_OFFLINE") is None

    def test_importing_insta360_does_not_apply_policy(self, tmp_path, monkeypatch):
        # pipeline imports the module for the ownership manifest only —
        # the import must neither consume the online window nor set the
        # offline env in the long-lived webapp process (audit finding).
        import importlib
        import insta360_scan
        monkeypatch.setenv("HF_HOME", str(tmp_path))
        monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
        importlib.reload(insta360_scan)
        assert os.environ.get("HF_HUB_OFFLINE") is None
        assert not (tmp_path / ".last_online_check").exists()

    def test_hf_online_refreshes_marker(self, tmp_path, monkeypatch):
        # 2026-10-01 production: clip_scan's successful online retry did NOT
        # refresh the marker, so mood_score (a separate subprocess moments
        # later) hit the same stale-but-fresh marker with no retry of its
        # own and crashed. apply() under HF_ONLINE=1 must now refresh the
        # clock so sibling subprocesses in the same batch benefit too.
        hp, marker = self._fresh(tmp_path, monkeypatch)
        monkeypatch.setenv("HF_ONLINE", "1")
        assert not marker.exists()
        hp.apply()
        assert marker.exists()

    def test_check_days_env_is_respected(self, tmp_path, monkeypatch):
        hp, marker = self._fresh(tmp_path, monkeypatch)
        marker.touch()
        old = time.time() - 2 * 86400
        os.utime(marker, (old, old))
        monkeypatch.setenv("HF_CHECK_DAYS", "7")
        hp.apply()
        assert os.environ.get("HF_HUB_OFFLINE") == "1"


# ── critic: sampling and deterministic metrics ───────────────────────────────

# ── device_policy: CUDA/MPS/CPU selection contract ───────────────────────────

class TestDevicePolicy:
    def test_require_cuda_rejects_mps_even_when_allowed(self, monkeypatch):
        # 2026-10-06 audit: require_cuda=True + allow_mps=True used to let
        # MPS silently satisfy "require CUDA" because the MPS branch ran
        # before the require_cuda check. Must raise, not return "mps".
        torch = pytest.importorskip("torch")
        monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
        monkeypatch.setattr(torch.backends.mps, "is_available", lambda: True)
        from device_policy import select_torch_device
        with pytest.raises(RuntimeError, match="CUDA required"):
            select_torch_device("test", allow_mps=True, require_cuda=True)

    def test_mps_still_used_without_require_cuda(self, monkeypatch):
        torch = pytest.importorskip("torch")
        monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
        monkeypatch.setattr(torch.backends.mps, "is_available", lambda: True)
        from device_policy import select_torch_device
        assert select_torch_device("test", allow_mps=True) == "mps"


class TestCritic:
    def test_even_idxs_covers_both_ends(self):
        from critic import _even_idxs
        idxs = _even_idxs(100, 10)
        assert idxs[0] == 0 and idxs[-1] == 99
        assert idxs == sorted(set(idxs))

    def test_even_idxs_small_inputs(self):
        from critic import _even_idxs
        assert _even_idxs(0, 5) == []
        assert _even_idxs(1, 5) == [0]
        assert _even_idxs(3, 10) == [0, 1, 2]

    def test_metrics_camera_and_chronology(self):
        from critic import _metrics
        slots = [
            {"duration": 3.0, "scene": "a-clip-001", "camera": "helmet",
             "clip_time_norm": 0.1, "music_start": 0},
            {"duration": 2.0, "scene": "a-clip-002", "camera": "back",
             "clip_time_norm": 0.3, "music_start": 3},
            {"duration": 4.0, "scene": "b-clip-001", "camera": "back",
             "clip_time_norm": 0.2, "music_start": 5},
        ]
        out = _metrics(slots)
        assert "adjacent same-source pairs=1" in out
        assert "'back': 2" in out and "'helmet': 1" in out
        assert "backward jumps=1" in out
        assert "backward" not in _metrics(slots, chronology=False)


# ── insta360_scan: selection, discovery, geometry, merge, manifest ───────────

class TestDiscover:
    def test_pairs_and_missing_counterpart(self, tmp_path):
        from insta360_scan import discover
        for n in ("VID_20250423_082930_00_001.insv",
                  "VID_20250423_082930_10_001.insv",
                  "LRV_20250423_082930_11_001.insv",
                  "VID_20250423_090000_00_002.insv"):   # no _10_ partner
            (tmp_path / n).touch()
        pairs = discover(tmp_path)
        assert len(pairs) == 1
        assert pairs[0]["stem"] == "VID_20250423_082930_00_001-360"
        assert pairs[0]["lrv"] is not None

    def test_lrv_optional(self, tmp_path):
        from insta360_scan import discover
        (tmp_path / "VID_20250423_082930_00_001.insv").touch()
        (tmp_path / "VID_20250423_082930_10_001.insv").touch()
        pairs = discover(tmp_path)
        assert len(pairs) == 1 and pairs[0]["lrv"] is None


class TestGeometry:
    @staticmethod
    def view(eq, yaw, pitch=0.0):
        pytest.importorskip("cv2")
        from bike_view import facing
        from insta360_scan import Reframer
        return Reframer(64, 32, 100, gpu=False).view(eq, facing(yaw, pitch))

    def test_center_pixel_looks_at_yaw(self):
        import numpy as np
        H, W = 200, 400
        eq = np.zeros((H, W, 3), dtype=np.uint8)
        # paint a band at lon=+90° (x = 3/4 of the width); a 1-px line can
        # fall between sample points of the low-res view grid
        eq[:, int(W * 0.75) - 5:int(W * 0.75) + 5, :] = 255
        view = self.view(eq, 90.0)
        col = int(view[:, :, 0].sum(axis=0).argmax())
        assert abs(col - 31) <= 3
        # opposite yaw must not see it at all
        assert int(self.view(eq, -90.0)[:, :, 0].max()) == 0

    @pytest.mark.parametrize("fov", [85, 100, 117])
    def test_a_clip_keeps_the_proportions(self, fov):
        from bike_view import view_rays
        x, y, z = np.moveaxis(view_rays(fov, 1920, 1080), -1, 0)
        right, down = (x / z)[0, 1] - (x / z)[0, 0], (y / z)[1, 0] - (y / z)[0, 0]
        assert abs(down / right - 1) < 0.01
        wide = np.degrees(np.arccos((view_rays(fov, 1921, 1081)[540, 0] * view_rays(fov, 1921, 1081)[540, -1]).sum()))
        assert wide == pytest.approx(fov, abs=0.1)

    def test_pitch_goes_up(self):
        eq = np.zeros((200, 400, 3), np.uint8)
        eq[50:60] = 255                                          # 40 degrees above the horizon
        assert self.view(eq, 30.0, 40.0)[14:18, 32].max() == 255 and self.view(eq, 30.0)[14:18, 32].max() == 0

    def test_yaw_wraps_across_seam(self):
        import numpy as np
        eq = np.zeros((100, 200, 3), dtype=np.uint8)
        eq[:, 0:8, :] = 255           # content at lon≈-180°
        assert int(self.view(eq, 180.0)[:, :, 0].max()) == 255


def pano(w=512, h=256):
    lon = ((np.arange(w) + 0.5) / w - 0.5) * 360
    lat = (0.5 - (np.arange(h) + 0.5) / h) * 180
    return np.meshgrid(lon % 360, lat)


def bike(rider=150, height=-5, arm=(100, 200)):
    """Outline in bike coordinates: the bike below, arms, a rider whose helmet ends at height."""
    yaw, lat = pano()
    off = np.abs((yaw - rider + 180) % 360 - 180)
    return ((lat < -55) & (yaw > 60) & (yaw < 200)) | ((off < 12) & (lat < height)) | ((off < 25) & (lat < height - 20)) \
        | ((yaw > arm[0]) & (yaw < arm[1]) & (lat < -45))


class TestFindingTheRider:
    """bike_view: what stays in place while the country goes by."""

    def pictures(self, outline, n=14, seed=0):
        cv2 = pytest.importorskip("cv2")
        rng = np.random.default_rng(seed)
        grain = lambda size, lo, hi: cv2.resize(rng.integers(lo, hi, size, np.uint8), (512, 256),
                                                interpolation=cv2.INTER_CUBIC)
        fixed = grain((64, 128), 0, 255)
        return [np.where(outline, np.clip(fixed.astype(int) + rng.integers(-6, 6), 0, 255), grain((43, 85), 60, 255))
                .astype(np.uint8) for _ in range(n)]

    def test_found_where_it_is(self):
        import bike_view as b
        for rider in (150, 200):
            want = bike(rider)
            got = b.outline_of(self.pictures(want))
            assert b._overlap(got["outline"], want) > 0.8
            assert abs(b.rider_of(got["outline"])[0] - rider) < 6

    def test_nothing_that_stays_or_too_few(self):
        import bike_view as b
        assert b.outline_of(self.pictures(np.zeros((256, 512), bool))) is None
        assert b.outline_of(self.pictures(bike(), 5)) is None

    def test_only_the_bike_is_no_rider(self):
        from bike_view import rider_of
        assert rider_of(pano()[1] < -45) is None

    def test_neighbours_decide(self):
        from bike_view import agree
        good, wrong_way = bike(), np.roll(bike(), 60, 1)
        got = agree([good, None, good, wrong_way, good])
        assert [g[0] for g in got] == [0, 0, 2, 2, 4] and [round(g[1]) for g in got] == [0, 0, 0, -42, 0]
        assert all((g[2] == good).all() for g in got)
        assert agree([None, None]) == [(None, 0.0, None)] * 2

    def test_rider_on_the_bike_or_not(self):
        import bike_view as b
        there = self.pictures(bike(height=0), 10)
        usual = np.median(np.stack(there), 0).astype(np.uint8)
        mark = b.rider_mark(bike(height=0), usual)
        empty = np.where(bike(height=-50), there[3], self.pictures(np.zeros((256, 512), bool), 1, 5)[0])
        assert b.rider_there(there[3], usual, mark) > b.SEATED > b.rider_there(empty, usual, mark)

    def test_what_was_found_stays(self, tmp_path, monkeypatch, capsys):
        import bike_view
        import insta360_scan as i
        looked = []
        monkeypatch.setattr(i, "probe_fps_dur_ct", lambda *a: (30, 60, None))
        monkeypatch.setattr(bike_view, "sensors", lambda p: None)
        monkeypatch.setattr(bike_view, "riding", lambda f, lrv, *a: looked.append(lrv.stem) or [np.zeros((512, 1024), np.uint8)])
        monkeypatch.setattr(bike_view, "outline_of", lambda p: {"outline": bike(), "usual": np.zeros((256, 512), np.uint8)}
                            if looked[-1] != "L2" else None)
        pairs = [{"stem": f"V{k}", "lrv": Path(f"L{k}.insv")} for k in (1, 2, 3)]
        ahead = [(70.0, "measured")] * 3
        for _ in range(2):
            got = i.mounts(pairs, ahead, tmp_path, "", "", False)
            assert [m["seen"] for m in got] == ["here", "as in V1", "here"] and len(looked) == 3
            assert all(m["views"]["rear"]["rider"] for m in got)
        i.mounts(pairs, [(75.0, "measured"), *ahead[1:]], tmp_path, "", "", False)
        assert looked[3:] == ["L1"]


class TestThreeViews:
    def test_rider_in_front_of_the_lens(self):
        import bike_view as b
        v = b.views(bike(150))
        assert v["rear"]["rider"] and v["rear"]["fov"] == 117 and 150 <= v["rear"]["yaw"] < 165
        assert b.whole(b.seen_in(b.rider_of(bike(150))[1], v["rear"]["yaw"], 117))
        assert v["rear"]["low"] == v["rear"]["high"] == v["rear"]["yaw"]
        assert (v["left"]["yaw"], v["left"]["fov"]) == (270, 100)

    def test_rider_behind_the_camera_is_not_in_the_rear_view(self):
        from bike_view import views
        v = views(bike(10, arm=(340, 360)))
        assert v["rear"] == {"yaw": 180.0, "pitch": 0.0, "fov": 117.0, "low": 180.0, "high": 180.0, "rider": False}
        assert v["left"]["yaw"] == 270 and v["right"]["yaw"] == 90

    def test_the_rear_view_looks_down_only_at_a_rider(self):
        import bike_view as b
        with_rider, without = b.views(bike(150)), b.views(bike(10, arm=(340, 360)))
        assert with_rider["rear"]["pitch"] == b.REAR_PITCH < 0 and without["rear"]["pitch"] == 0
        assert {v[s]["pitch"] for v in (with_rider, without, b.PLAIN) for s in ("left", "right")} == {b.SIDE_PITCH}
        assert b.PLAIN["rear"]["pitch"] == 0

    def test_looking_down_lifts_the_rider_and_keeps_them_whole(self):
        import bike_view as b
        rider, yaw = b.rider_of(bike(150))[1], b.views(bike(150))["rear"]["yaw"]
        top = lambda shown: np.flatnonzero(shown.any(1))[0] / len(shown)
        level, down = (b.seen_in(rider, yaw, 117, pitch=p) for p in (0.0, b.REAR_PITCH))
        assert 0.02 < top(level) - top(down) < 0.08 and b.whole(down, 0.1)

    def test_whole_is_judged_with_the_tilt(self, monkeypatch):
        import bike_view as b
        asked, seen_in = set(), b.seen_in
        monkeypatch.setattr(b, "seen_in", lambda o, y, f, pose=b.UPRIGHT[0], pitch=0.0:
                            asked.add(pitch) or seen_in(o, y, f, pose, pitch))
        b.rear(bike(150))
        assert asked == {b.REAR_PITCH}

    def test_a_side_gives_way_to_the_rider(self):
        import bike_view as b
        seen = []
        for rider in (155, 145, 138):                             # ever further into the right view
            v = b.side(bike(rider), "right")
            assert b.clean(b.seen_in(bike(rider), v["yaw"], v["fov"], pitch=v["pitch"]))
            assert all(b.clean(b.seen_in(bike(rider), y, v["fov"], pitch=v["pitch"])) for y in np.arange(v["low"], v["high"] + 1))
            assert 75 <= v["low"] <= v["yaw"] <= v["high"] <= 130 and 85 <= v["fov"] <= 100
            seen.append((v["fov"], v["yaw"]))
        assert seen == sorted(seen, reverse=True) and seen[0] == (100, 90) and seen[-1] < (100, 90)
        assert b.side(bike(110), "right") is None and "right" not in b.views(bike(110))

    def test_lean_brings_the_rider_in(self):
        import bike_view as b
        o = bike(150)
        right = b.side(o, "right", [b.leaning(20)])
        assert right["fov"] == 100 and 85 <= right["yaw"] <= 90
        left = b.side(o, "right", [b.leaning(-30)])
        assert left is None or (left["fov"], left["yaw"]) < (100, 90)

    def test_the_rider_has_room_to_move_beside_a_side_view(self):
        import bike_view as b
        o = bike(150)
        room = b._with_room(o)
        assert (room | ~o).all() and room.sum() > o.sum()
        view = b.side(o, "right")
        assert b.clean(b.seen_in(room, view["yaw"], view["fov"], pitch=view["pitch"]))
        assert b._with_room(np.zeros_like(o)).sum() == 0

    def test_pose_and_lean_are_the_same_thing(self):
        import bike_view as b
        from insta360_scan import heading_and_poses
        axes = b.bike_axes(np.array([0.1, -0.95, 0.2]) / np.linalg.norm([0.1, -0.95, 0.2]), 70)
        turns = np.array([(b.leaning(15) @ b.facing(h)).T @ axes for h in (170, 178, 186)])
        heading, poses = heading_and_poses(axes, turns)
        assert heading.tolist() == pytest.approx([170, 178, 186])
        assert all(np.allclose(p, b.leaning(15)) for p in poses)

    def test_lean_out_of_the_gyroscope(self):
        import bike_view as b
        t = np.arange(0, 60, 1 / b.SENSOR_HZ)
        lean = np.where((t > 20) & (t < 28), 25 * np.sin((t - 20) / 8 * np.pi), 0.0)       # one bend to the right
        rows = np.zeros((len(t), 6))
        rows[:, 1] = -1
        rows[:, 5] = np.gradient(np.radians(lean), t) + 0.05                                # and a drift
        rows[:, 4] = 9.81 / b.RIDING_MS * np.tan(np.radians(lean))
        axes = b.bike_axes(b.up_in_camera(rows), 0)
        got = b.leans(rows, axes)
        assert b.lean_at(got, 24 - b.FIRST_FRAME_S) == pytest.approx(25, abs=2)
        assert abs(b.lean_at(got, 10)) < 2 and abs(b.lean_at(got, 45)) < 3
        assert b.lean_at(b.leans(None, axes), 5) == 0 and b.up_in_camera(None).tolist() == [0, -1, 0]


class TestTrackingLimit:
    def follow(self, monkeypatch, tmp_path, push, seconds, sees=True):
        """push: how far beside the middle of the view the object always is, pixels."""
        pytest.importorskip("cv2")
        import insta360_scan as i
        n = seconds * 30

        class Pulls:
            def init(self, *_): pass
            def update(self, _):
                w, h = i.TRACK_W * 0.3, i.TRACK_H * 0.3
                return sees, (i.TRACK_W / 2 - w / 2 + push, i.TRACK_H * 0.1, w, h)     # and far above
        monkeypatch.setattr(i, "_make_tracker", Pulls)
        monkeypatch.setattr("cv2.imread", lambda path: np.zeros((8, 16, 3), np.uint8))
        heading = np.linspace(300, 390, n)                         # the bike turns by 90 degrees
        path = i.track_window(tmp_path, list(range(n)), 30.0, 100, list(heading + 85), list(heading + 75),
                              list(heading + 100), 4.0, gpu=False)
        return path and np.array(path) - np.stack([heading, np.zeros(n)], 1)

    @pytest.mark.parametrize("push", [-300, 300])
    def test_view_stays_within_its_limits(self, monkeypatch, tmp_path, push):
        to_the_ride = self.follow(monkeypatch, tmp_path, push, 10)[:, 0]
        assert to_the_ride.min() >= 75 - 1e-6 and to_the_ride.max() <= 100 + 1e-6
        assert to_the_ride[-1] == pytest.approx(100 if push > 0 else 75, abs=2)

    @pytest.mark.parametrize("push", [-300, 300])
    def test_only_sideways_and_calm(self, monkeypatch, tmp_path, push):
        import insta360_scan as i
        path = self.follow(monkeypatch, tmp_path, push, 6)
        assert set(path[:, 1]) == {4.0}
        assert np.abs(np.diff(path[:, 0])).max() * 30 <= i.MAX_DEG_PER_SEC + 0.01
        assert np.ptp(path[:, 0]) > 9

    def test_nothing_to_follow(self, monkeypatch, tmp_path):
        assert self.follow(monkeypatch, tmp_path, 0, 6, sees=False) is None


class TestOpenSides:
    """roadside: a picture that moves as fast as what is near, or as slowly as what is far."""
    ROAD = 6.0                                     # pixels at 25 rows below the horizon

    def share(self, near_rows, sky_rows=0, speed=1.0):
        """near_rows, sky_rows: of the 67 above the horizon, from below and from above."""
        cv2 = pytest.importorskip("cv2")
        import roadside as r
        rnd = np.random.default_rng(0)
        wide = cv2.GaussianBlur(rnd.integers(0, 255, (r.H, r.W + 80, 3), np.uint8), (0, 0), 2)
        wide = cv2.normalize(wide, None, 0, 255, cv2.NORM_MINMAX)
        shift = np.where(r._BELOW > 0, r._BELOW * self.ROAD / 25, 0.3)
        shift[(r._BELOW <= 0) & (r._BELOW > -near_rows)] = self.ROAD
        x = np.arange(r.W, dtype=np.float32)[None].repeat(r.H, 0)
        y = np.arange(r.H, dtype=np.float32)[:, None].repeat(r.W, 1)
        views = []
        for k in (0, 1):
            v = cv2.remap(wide, x + 40 - np.float32(k * speed * shift)[:, None], y, cv2.INTER_LINEAR)
            v[:sky_rows] = (230, 180, 140)
            views.append(v)
        given = iter(views)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(r.bike_view, "_sample", lambda *a: next(given))
            return r.near_share(None, None, np.eye(3), np.zeros(3), 1 / 30)

    def test_a_wall_beside_the_road(self):
        import roadside as r
        assert self.share(67) > 0.9 > r.BLOCKED
        assert self.share(67, speed=0.4) > 0.9                      # ridden slowly by

    def test_a_far_cliff_and_the_sky(self):
        assert self.share(0) < 0.1                                  # fills the picture, but far away
        assert self.share(0, sky_rows=50) < 0.1
        assert self.share(67, sky_rows=67) == 0

    def test_a_low_barrier_hides_nothing(self):
        assert self.share(12, sky_rows=40) < 0.2

    def test_the_whole_clip_counts(self):
        from roadside import blocked
        tree = [[t, 1.0 if t == 3 else 0.1] for t in range(20)]
        assert not blocked(tree, 0, 6) and blocked([[t, 0.8] for t in range(7)], 0, 6)
        assert blocked([[t, 0.46] for t in range(7)], 0, 6) and not blocked([[t, 0.44] for t in range(7)], 0, 6)
        assert not blocked([], 0, 6) and not blocked([[t, 0.9] for t in range(5)], 10, 16)


class TestSidesAgainstTheSun:
    """A panorama, yaw 0 in its middle: the sun, the ground and what stands on the horizon."""

    @staticmethod
    def refused(yaw, ground, sun=90, rises=20):
        import bike_view
        import roadside as r
        h, w = 256, 512
        pano = np.full((h, w, 3), (235, 200, 170), np.uint8)
        pano[int(h * (0.5 - rises / 180)):] = ground
        x, y = int((sun / 360 + 0.5) * w), int(h * 0.3)
        pano[y - 6:y + 6, x - 6:x + 6] = 255
        axes = np.eye(3)
        assert abs(r.sun_yaw(pano, axes) - sun) < 3
        return r.against_the_sun([r.dark_share(pano, bike_view.facing(yaw) @ axes)] * 6, [r.sun_yaw(pano, axes)] * 6, yaw)

    def test_a_black_slope_under_the_sun(self):
        assert self.refused(90, (40, 30, 25))

    def test_not_the_same_slope_with_the_sun_behind(self):
        assert not self.refused(-90, (40, 30, 25))

    def test_not_the_sea_nor_green_shade(self):
        assert not self.refused(90, (150, 120, 90)) and not self.refused(90, (20, 45, 35))

    def test_no_sun_no_verdict(self):
        import roadside as r
        assert r.sun_yaw(np.full((64, 128, 3), 90, np.uint8), np.eye(3)) is None
        assert not r.against_the_sun([0.9] * 6, [None] * 6, 90)


class TestAttitude:
    def test_turn_of_the_stitched_picture(self, monkeypatch, tmp_path):
        cv2 = pytest.importorskip("cv2")
        from types import SimpleNamespace
        import bike_view as b
        import insta360_scan as i
        rnd = np.random.default_rng(0)
        pano = cv2.resize(rnd.integers(0, 255, (96, 192), np.uint8), (1536, 768), interpolation=cv2.INTER_CUBIC)
        want = [b.leaning(10 + k) @ b.facing(350 + 2 * k) for k in range(13)]        # leans and turns
        for k, turn in enumerate(want):
            cv2.imwrite(str(tmp_path / f"{100 + k}.jpg"), b._sample(pano, b._directions(1536, 768) @ turn))
        monkeypatch.setattr(i.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=pano.tobytes() * 3))
        got = i.attitude("ffmpeg", Path("a.lrv"), tmp_path, list(range(100, 113)), 30.0)
        assert len(got) == 13
        for g, w in zip(got, want):
            assert np.degrees(np.arccos((np.trace(g @ w.T) - 1) / 2)) < 1.0
        monkeypatch.setattr(i.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=bytes(1536 * 768 * 3)))
        assert i.attitude("ffmpeg", Path("a.lrv"), tmp_path, list(range(100, 113)), 30.0) is None


class TestMomentsOfEveryView:
    CLIPS = {"rear": 4, "left": 2, "right": 2}

    def rows(self, dur, views=("rear", "left", "right"), seed=0):
        rnd = np.random.default_rng(seed)
        # A side scores higher by nature
        return [(t, v, float(rnd.random() * 0.1 + (0 if v == "rear" else 0.5)))
                for t in np.arange(1.0, dur, 2) for v in views]

    def pick(self, rows, dur, seated=(), **k):
        from insta360_scan import select_windows
        got = select_windows(rows, seated, dur, 6.0, 30.0, k.pop("clips", self.CLIPS), 2.0, **k)
        assert got == sorted(got, key=lambda w: w["ts"])
        assert all(b["ts"] - a["ts"] >= 24 for a, b in zip(got, got[1:]))
        return got, {v: sum(w["view"] == v for w in got) for v in self.CLIPS}

    def test_four_two_two(self):
        rows = self.rows(1800)
        got, n = self.pick(rows, 1800)
        assert n == self.CLIPS
        best = max(sc for _, v, sc in rows if v == "rear")
        assert max(w["score"] for w in got if w["view"] == "rear") == pytest.approx(best, abs=1e-5)
        assert all(set(w["instead"]) == set(self.CLIPS) - {w["view"]} for w in got)

    def test_window_stays_in_the_file(self):
        got, _ = self.pick([(1.0, "rear", 0.9), (59.0, "rear", 0.8)], 60)
        assert [w["ts"] for w in got] == [0.0, 54.0]

    @pytest.mark.parametrize("dur,total", [(5, 0), (20, 1), (100, 4), (170, 6)])
    def test_short_recordings(self, dur, total):
        for seed in range(5):
            _, n = self.pick(self.rows(dur, seed=seed), dur)
            assert sum(n.values()) <= total and (not total or n["rear"] >= 1)
            assert n["rear"] >= max(n["left"], n["right"]) and abs(n["left"] - n["right"]) <= 1

    def test_a_missing_side_leaves_its_clips(self):
        assert self.pick(self.rows(1800, ("rear", "left")), 1800)[1] == {"rear": 5, "left": 3, "right": 0}

    def test_only_with_the_rider_on_the_bike(self):
        seated = [(t, 0.4 if 600 < t < 900 else 0.05) for t in np.arange(1.0, 1800, 2)]
        got, n = self.pick(self.rows(1800), 1800, seated)
        assert sum(n.values()) == 8 and all(600 < w["ts"] and w["ts"] + 6 < 900 for w in got)
        assert self.pick(self.rows(1800), 1800, [(t, 0.0) for t, _ in seated])[0] == []

    def test_only_where_the_view_is_possible(self):
        got, n = self.pick(self.rows(1800), 1800, refused=lambda v, start: "no" if v == "right" and start <= 1000 else "")
        assert n == self.CLIPS and all(w["ts"] > 1000 for w in got if w["view"] == "right")

    def test_lean_decides_about_a_side(self):
        import bike_view as b
        from insta360_scan import NEAR, RIDER, STANDS, refusals
        rows = np.zeros((100 * b.SENSOR_HZ, 6))
        rows[:, 1] = -1
        shake = 0.3 * np.sin(np.arange(len(rows)) / b.SENSOR_HZ * 2 * np.pi * 5)
        rows[: 80 * b.SENSOR_HZ, 3] = shake[: 80 * b.SENSOR_HZ]                # then it stands
        rows[int(51.35 * b.SENSOR_HZ):int(52.35 * b.SENSOR_HZ), 5] = np.radians(-45)
        mount = {"axes": np.eye(3), "outline": bike(145), "views": b.views(bike(145))}
        near = {"left": [[t, 0.9 if 20 <= t <= 26 else 0.1] for t in range(100)]}
        unlit = lambda start: [(start + k, np.full((90, 180, 3), 128, np.uint8)) for k in range(6)]
        refusals = functools.partial(refusals, pictures=unlit)
        refused = refusals(mount, rows, near, 6.0)
        assert not refused("right", 10) and refused("right", 53) == RIDER and not refused("rear", 53)
        assert refused("rear", 85) == refused("rear", 75) == STANDS
        assert refused("left", 20) == NEAR and not refused("rear", 20) and not refused("right", 20)
        assert not refusals({**mount, "outline": None}, rows, near, 6.0)("right", 53)
        assert not refusals(mount, None, near, 6.0)("rear", 85)

    def test_blocked_sides_leave_their_clips_and_nobody_falls_back_on_them(self):
        from collections import Counter
        tally = Counter()
        got, n = self.pick(self.rows(1800), 1800, refused=lambda v, start: "wall" if v == "left" else "", tally=tally)
        assert n["left"] == 0 and sum(n.values()) == 8 and tally["left", "wall"] > 100
        assert all("left" not in w["instead"] for w in got)

    def test_kept_windows_stay_and_nothing_is_added_to_a_full_set(self):
        rows = self.rows(1800)
        rear = [{"ts": t, "view": "rear", "score": 0.0, "n": str(k)} for k, t in enumerate((100.0, 500.0, 900.0, 1300.0))]
        got, n = self.pick(rows, 1800, kept=rear)
        assert n == self.CLIPS and [w for w in got if "n" in w] == rear
        assert self.pick(rows, 1800, kept=got)[0] == got
        short = self.pick(self.rows(170), 170)[0]                    # full before eight of them
        assert self.pick(self.rows(170), 170, kept=short)[0] == short

    def test_not_while_standing_on_the_pegs(self):
        seated = [(t, 0.28 if t < 900 else 0.45) for t in np.arange(1.0, 1800, 2)]
        seated = [(t, x if t % 9 else 0.5) for t, x in seated]
        assert all(w["ts"] > 890 for w in self.pick(self.rows(1800), 1800, seated + [(1900 + t, 0.45) for t in range(500)])[0])


class TestScanCache:
    def test_views_are_scored_once(self, monkeypatch, tmp_path):
        import bike_view
        import insta360_scan as i
        made, mount = [], {"axes": np.eye(3), "outline": None, "usual": None, "views": bike_view.views(None)}
        monkeypatch.setattr(i, "_panoramas", lambda f, lrv, step: made.append(step) or iter([np.zeros((512, 1024, 3), np.uint8)] * 8))
        monkeypatch.setattr(bike_view, "sensors", lambda p: None)
        scan = lambda key: i.scan_lrv(Path("a.lrv"), tmp_path / "raw" / "a.json", key, 2.0, mount, "",
                                      lambda items: [[t, v, float(p.shape[1])] for p, t, v in items], 30.0)
        got = scan({"view": 3})
        assert got["rows"][:4] == [[1.0, "rear", 480.0], [1.0, "left", 480.0], [1.0, "right", 480.0], [3.0, "rear", 480.0]]
        assert [t for t, _ in got["near"]["left"]] == [0.0, 1.0, 2.0, 3.0] and set(got["near"]) == {"left", "right"}
        assert scan({"view": 3}) == got and made == [30]
        scan({"view": 4})
        assert len(made) == 2

    def test_person_finder_is_loaded_before_the_threads(self, monkeypatch, tmp_path):
        """Its import changes OpenCV's thread count, which crashes OpenCV at work."""
        import bike_view
        import insta360_scan as i
        order = []
        monkeypatch.setattr(i, "_person_finder", lambda: order.append("finder"))
        monkeypatch.setattr(i, "_panoramas", lambda *a: order.append("frames") or iter([np.zeros((512, 1024, 3), np.uint8)] * 4))
        monkeypatch.setattr(bike_view, "sensors", lambda p: None)
        mount = {"axes": np.eye(3), "outline": None, "usual": None, "views": bike_view.views(None)}
        i.scan_lrv(Path("a.lrv"), tmp_path / "a.json", {}, 2.0, mount, "", lambda items: [[t, v, 0.0] for _, t, v in items], 30.0)
        assert order[:2] == ["finder", "frames"]

    def test_a_view_is_scored_with_its_tilt(self, monkeypatch, tmp_path):
        import bike_view
        import insta360_scan as i
        # The number of a pixel's row in the picture: the middle of a view tells where it looks
        rows = np.repeat(np.linspace(0, 255, 512).astype(np.uint8)[:, None, None], 1024, 1).repeat(3, 2)
        monkeypatch.setattr(i, "_panoramas", lambda *a: iter([rows] * 4))
        monkeypatch.setattr(bike_view, "sensors", lambda p: None)
        views = {**bike_view.views(None), "rear": {**bike_view.PLAIN["rear"], "pitch": -20.0}}
        got = i.scan_lrv(Path("a.lrv"), tmp_path / "a.json", {}, 2.0,
                         {"axes": np.eye(3), "outline": None, "usual": None, "views": views}, "",
                         lambda items: [[t, v, float(p[p.shape[0] // 2, p.shape[1] // 2, 0])] for p, t, v in items], 30.0)
        middle = {v: s for _, v, s in got["rows"]}
        assert middle["rear"] - middle["left"] == pytest.approx((20 + bike_view.SIDE_PITCH) / 180 * 255, abs=2)
        assert middle["left"] == pytest.approx(middle["right"], abs=1)

    @pytest.mark.parametrize("batch", [2, 64])
    def test_a_rider_cut_off_at_the_top_is_not_seated(self, monkeypatch, tmp_path, batch):
        import bike_view
        import insta360_scan as i
        tops = [0.3, 0.0, 0.2, bike_view.EDGE / 2, None]
        boxes = iter([t if t is None else [0.4, t, 0.6, 1.0] for t in tops])
        monkeypatch.setattr(i, "BATCH", batch)
        monkeypatch.setattr(i, "_person_finder", lambda: lambda pictures: [next(boxes) for _ in pictures])
        monkeypatch.setattr(i, "_panoramas", lambda *a: iter([np.zeros((512, 1024, 3), np.uint8)] * 4 * len(tops)))
        monkeypatch.setattr(bike_view, "sensors", lambda p: None)
        monkeypatch.setattr(bike_view, "rider_there", lambda *a: 0.5)
        mount = {"axes": np.eye(3), "outline": bike(150), "usual": np.zeros((bike_view.H, bike_view.W), np.uint8),
                 "views": bike_view.views(bike(150))}
        got = i.scan_lrv(Path("a.lrv"), tmp_path / "a.json", {}, 2.0, mount, "",
                         lambda items: [[t, v, 0.1] for _, t, v in items], 30.0)
        assert [like for _, like in got["seated"]] == [0.5, 0.0, 0.5, 0.0, 0.5]

    def test_no_detector_cuts_nobody_off(self, monkeypatch):
        import insta360_scan as i
        monkeypatch.setattr(i, "_person_finder", lambda: None)
        assert i.cut_off([1, 2]) == [False, False]


class TestCameras:
    def test_names(self):
        from cameras import source_name
        assert source_name(Path("back/VID_1_00_004.mp4")) == "VID_1_00_004"
        assert source_name(Path("360/VID_1_00_004.insv")) == "VID_1_00_004-360"
        from scene_id import source_of
        assert source_of("VID_1_00_004-360-clip-003") == "VID_1_00_004-360"

    @pytest.mark.parametrize("cams,phones,roles", [
        (["helmet", "back", "360"], (), {"helmet": "helmet", "back": "back", "360": "back"}),
        (["back", "helmet", "360"], (), {"helmet": "helmet", "back": "back", "360": "back"}),
        (["helmet", "360"], (), {"helmet": "helmet", "360": "360"}),
        (["phone", "helmet", "360"], ("phone",), {"helmet": "helmet", "360": "360", "phone": "phone"}),
        (["helmet", "back", "phone"], ("phone",), {"helmet": "helmet", "back": "back", "phone": "phone"}),
        (["360"], (), {"360": "360"})])
    def test_roles_in_pattern_order(self, cams, phones, roles):
        from cameras import film_roles
        got = film_roles(cams, set(phones))
        assert got == roles and list(dict.fromkeys(got.values())) == list(dict.fromkeys(roles.values()))


class TestRename360:
    """Clips of the 360 camera from before they had names of their own."""
    OLD = "VID_1_00_004"

    @pytest.fixture
    def project(self, tmp_path, monkeypatch):
        import json
        import os
        import numpy as np
        import frame_store
        import insta360_scan as i
        auto = tmp_path / "_autoframe"
        for d in ("autocut", "frames", "trimmed", "insta360/done", tmp_path / "360"):
            (auto / d).mkdir(parents=True)
        (tmp_path / "360" / f"{self.OLD}.insv").touch()
        own, other = [f"{self.OLD}-clip-00{k}" for k in (1, 2)], f"{self.OLD}-clip-003"
        for n, s in enumerate([*own, other]):
            (auto / "autocut" / f"{s}.mp4").write_bytes(b"x" * (n + 1))
            os.utime(auto / "autocut" / f"{s}.mp4", (1000 + n, 1000 + n))
            (auto / "frames" / f"{s}_f0.jpg").write_text("back")
        entry = lambda n: {"mtime": 1000.0 + n, "size": n + 1}
        for s in own:
            (auto / "frames" / f"{s}.jpg").write_text("360")
        (auto / "motion_cache.json").write_text(json.dumps({s: entry(n) for n, s in enumerate([*own, other])}))
        (auto / "frame_scores.json").write_text(json.dumps(
            {"key": "k", "clips": {own[0]: entry(0), own[1]: entry(7), other: entry(2)}}))   # own[1]: of the back clip
        frame_store.save(auto, {s: np.ones((2, 4)) * n for n, s in enumerate([*own, other])}, "m|w")
        (auto / "duration_cache.json").write_text(json.dumps({own[0]: 6.0, f"{own[0]}.mp4": 12.0}))
        (auto / "scene_scores_allcam.csv").write_text(
            f"scene,score,offset_sec\n{own[0]},0.5,100.0\n{own[1]},0.4,200.0\n{other},0.3,300.0\n")
        (auto / "camera_sources.csv").write_text(f"source,camera\n{self.OLD},back\n")
        (auto / "manual_overrides.json").write_text(json.dumps({own[0]: "ban", other: "include"}))
        (auto / "insta360" / "done" / f"{self.OLD}.abc").touch()
        i.save_manifest(auto, [{"scene": s, "score": 1, "offset_sec": 100.0 * (n + 1)} for n, s in enumerate(own)],
                        [self.OLD], {s: 6.0 for s in own})
        monkeypatch.setattr(i, "creation_epoch", lambda f: 5000.0)
        monkeypatch.setattr(i, "_is_360_clip", lambda clip, *_: "clip-003" not in clip.name and clip.exists())
        self.i, self.work, self.auto = i, tmp_path, auto
        return tmp_path

    def state(self):
        import frame_store
        files = {str(f.relative_to(self.auto)): f.read_bytes() for f in sorted(self.auto.rglob("*"))
                 if f.is_file() and f.suffix != ".npz"}
        return files, {k: v.tolist() for k, v in frame_store.load(self.auto).items()}

    def test_everything_moves_and_the_other_camera_keeps_its_own(self, project):
        import json
        log = self.i.rename_old_clips(project)
        assert "2 clip(s) renamed" in log[0] and len(log) == 1
        new = [f"{self.OLD}-360-clip-00{k}" for k in (1, 2)]
        other = f"{self.OLD}-clip-003"
        read = lambda n: json.loads((self.auto / n).read_text())
        assert sorted(f.stem for f in (self.auto / "autocut").iterdir()) == sorted([*new, other])
        assert (self.auto / "frames" / f"{new[0]}.jpg").read_text() == "360"
        assert (self.auto / "frames" / f"{self.OLD}-clip-001_f0.jpg").read_text() == "back"
        assert set(read("motion_cache.json")) == {*new, other}
        # What was measured on the clip of the other camera stays with that name
        assert set(read("frame_scores.json")["clips"]) == {new[0], f"{self.OLD}-clip-002", other}
        assert read("duration_cache.json") == {f"{self.OLD}-clip-001.mp4": 12.0, new[0]: 6.0}
        assert read("manual_overrides.json") == {new[0]: "ban", other: "include"}
        rows = (self.auto / "scene_scores_allcam.csv").read_text().split()
        assert [r.split(",")[0] for r in rows[1:]] == [*new, other]
        assert set((self.auto / "camera_sources.csv").read_text().split()[1:]) == {
            f"{self.OLD},back", f"{self.OLD}-360,360"}
        assert self.i.protected_scenes(self.auto) == set(new)
        assert [m.name for m in (self.auto / "insta360" / "done").iterdir()] == [f"{self.OLD}-360.abc"]
        assert self.i.rename_old_clips(project) == []

    def test_marks_of_the_job_follow(self, project):
        import scene_marks
        self.i.rename_old_clips(project)
        old, other = f"{self.OLD}-clip-001", f"{self.OLD}-clip-003"
        params = {"manual_overrides": {old: "ban", other: "include"},
                  "manual_timeline": [{"scene": old, "clip_path": f"/a/{old}.mp4", "camera": "back",
                                       "frame_path": f"/f/{old}_f0.jpg"}, {"scene": other, "camera": "back"}]}
        scene_marks.rename_marks(params, self.auto)
        new = f"{self.OLD}-360-clip-001"
        assert params["manual_overrides"] == {new: "ban", other: "include"}
        assert params["manual_timeline"] == [{"scene": new, "clip_path": f"/a/{new}.mp4", "camera": "360",
                                              "frame_path": f"/f/{new}.jpg"}, {"scene": other, "camera": "back"}]
        assert not (self.auto / scene_marks.RENAMED_FILE).exists()

    def test_break_at_any_point_and_run_again(self, project, monkeypatch, tmp_path_factory):
        import shutil
        start = tmp_path_factory.mktemp("start") / "p"
        shutil.copytree(project, start)
        self.i.rename_old_clips(project)
        done = self.state()
        write = self.i._rewrite
        for stop in range(30):
            shutil.rmtree(project)
            shutil.copytree(start, project)
            left = [stop]

            def breaks(path, text):
                if not left[0]:
                    raise KeyboardInterrupt
                left[0] -= 1
                write(path, text)
            monkeypatch.setattr(self.i, "_rewrite", breaks)
            try:
                self.i.rename_old_clips(project)
                broken = False
            except KeyboardInterrupt:
                broken = True
            monkeypatch.setattr(self.i, "_rewrite", write)
            self.i.rename_old_clips(project)
            assert self.state() == done, stop
            if not broken:
                break
        assert stop > 5

    def test_clip_overwritten_by_another_camera_is_made_again(self, project, monkeypatch):
        monkeypatch.setattr(self.i, "_is_360_clip", lambda clip, *_: "clip-001" in clip.name)
        log = self.i.rename_old_clips(project)
        assert "1 clip(s) renamed" in log[0] and "made again" in log[1]
        assert (self.auto / "autocut" / f"{self.OLD}-clip-002.mp4").exists()
        assert self.i.protected_scenes(self.auto) == {f"{self.OLD}-360-clip-001"}


class Test360Settings:
    def of(self, **keys):
        import configparser
        from insta360_scan import settings
        cp = configparser.ConfigParser()
        cp.read_dict({"insta360": keys})
        return settings(cp)

    def test_defaults(self):
        assert self.of() == {"jobs": 3, "accel": "auto", "forward": None, "stitch_size": "5760x2880", "clip_size": "2560x1440",
                             "clips": {"rear": 4, "left": 2, "right": 2}}
        assert self.of(jobs="", forward_yaw_deg="auto") == self.of()

    def test_values(self):
        got = self.of(jobs="1", accel="CPU", stitch_size="3840x1920", clip_size="1920x1080", forward_yaw_deg="-60",
                      clips="Rear: 3, right=1")
        assert got == {"jobs": 1, "accel": "cpu", "forward": 300.0, "stitch_size": "3840x1920", "clip_size": "1920x1080",
                       "clips": {"rear": 3, "left": 0, "right": 1}}

    @pytest.mark.parametrize("bad", [{"jobs": "0"}, {"jobs": "many"}, {"accel": "gpu"}, {"stitch_size": "3840x2160"},
                                     {"clip_size": "1920"}, {"clip_size": "1921x1081"}, {"forward_yaw_deg": "left"},
                                     {"clips": "rear 4, up 2"}, {"clips": "8"}, {"clips": "rear 0"}, {"clips": "4, left 2"}])
    def test_nonsense_is_named(self, bad):
        with pytest.raises(ValueError, match=next(iter(bad))):
            self.of(**bad)

    def test_config_ini_is_valid(self):
        import insta360_scan as i
        cp = i.load_cfg(Path("/nonexistent"))
        assert i.settings(cp)["jobs"] == 3 and i.settings(cp)["forward"] is None
        assert all(cp.has_option("insta360", k) for k in ("jobs", "accel", "stitch_size", "clip_size", "clips"))
        assert i.settings(cp) == self.of()


class TestStitching:
    """MediaSDK on the GPU with the CPU as backup, with a script in its place."""

    @pytest.fixture(autouse=True)
    def sdk(self, tmp_path, monkeypatch, capsys):
        import insta360_scan as i
        from PIL import Image
        self.i, self.tmp, self.capsys, self.wait = i, tmp_path, capsys, i.wait_for_room
        Image.new("RGB", (64, 32), (90, 120, 150)).save(tmp_path / "frame.jpg")
        Image.new("RGB", (64, 32)).save(tmp_path / "black.jpg")
        monkeypatch.setattr(i, "STALL_SEC", 1)
        monkeypatch.setattr(i, "wait_for_room", lambda: True)
        self.stitcher = i.Stitcher()

    def stitch(self, on_gpu, name="a", on_cpu="", windows=2):
        """on_gpu, on_cpu: shell commands before a frame $i is written as $f."""
        sdk = self.tmp / "sdk"
        sdk.write_text(f"""#!/bin/sh
while [ $# -gt 0 ]; do case $1 in -image_sequence_dir) d=$2;; -export_frame_index) all=$2;;
  esac; shift; done
case $__EGL_VENDOR_LIBRARY_FILENAMES in *nvidia*) on=gpu;; *) on=cpu;; esac
echo "$on $all" >> {self.tmp}/runs
echo "flowstate: ON"; echo "keyframeCodingPts_ empty"; echo "glGetError: GL_INVALID_VALUE"
for i in $(echo $all | tr - " "); do f={self.tmp}/frame.jpg
  if [ $on = gpu ]; then :; {on_gpu or ":"}; else :; {on_cpu or ":"}; fi
  cp $f $d/$i.jpg; done
""")
        sdk.chmod(0o755)
        (self.tmp / "runs").write_text("")
        ready = self.i.stitch_windows(sdk, {"vid00": "a", "vid10": "b"}, [{"ts": 10.0 * k} for k in range(1, windows + 1)],
                                      1, 3, self.tmp / name, self.stitcher)
        there = {int(f.stem) for f in (self.tmp / name).glob("*.jpg")}
        assert there == {n for idxs in ready.values() for n in idxs}
        self.runs = [line.split() for line in (self.tmp / "runs").read_text().splitlines()]
        return ready, self.capsys.readouterr().out

    BOTH = {0: [10, 11, 12], 1: [20, 21, 22]}

    def test_the_gpu_does_it_all(self):
        ready, out = self.stitch("")
        assert ready == self.BOTH and not out and self.stitcher.on_gpu
        assert self.runs == [["gpu", "10-11-12-20-21-22"]]

    def test_a_failed_gpu_is_not_tried_again(self):
        ready, out = self.stitch("kill -11 $$")
        assert ready == self.BOTH and [r[0] for r in self.runs] == ["gpu", "cpu"]
        assert out.count("\n") == 1 and "MediaSDK crashed (signal 11)" in out and "keyframe" not in out
        ready, out = self.stitch("", "b")
        assert ready == self.BOTH and [r[0] for r in self.runs] == ["cpu"] and not out

    def test_recordings_at_once_share_the_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        self.stitcher.give_up("first")
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(self.stitcher.give_up, "abcd"))
        out = self.capsys.readouterr().out
        assert out.count("GPU cannot be used") == 1 and "first" in out

    def test_a_hanging_gpu_is_stopped_and_the_cpu_makes_the_rest(self):
        ready, out = self.stitch('[ $i = 21 ] && exec sleep 60')
        assert ready == self.BOTH and self.runs[1] == ["cpu", "20-21-22"]
        assert "cannot be used: no new frame for 1 s" in out and out.count("\n") == 1

    @pytest.mark.parametrize("then", ["exec sleep 60", ":"])
    def test_nothing_made_without_memory_is_kept(self, then):
        """The seam is worse then, and MediaSDK may even end as if all was well."""
        ready, out = self.stitch(f'[ $i = 21 ] && echo "cuda error 2 :out of memory cudaMallocPitch" && {then}')
        assert ready == self.BOTH and self.runs[1] == ["cpu", "10-11-12-20-21-22"]
        assert "the card is out of memory" in out and out.count("\n") == 1

    def test_waits_for_memory_but_not_for_ever(self, monkeypatch):
        from types import SimpleNamespace
        free, slept = [500, 500, 4000], []
        monkeypatch.setattr(self.i, "_patience", [self.i.ROOM_WAIT_SEC])
        monkeypatch.setattr(self.i.time, "sleep", slept.append)
        monkeypatch.setattr(self.i.subprocess, "run",
                            lambda *a, **k: SimpleNamespace(returncode=0, stdout=f"{free[0] if len(free) == 1 else free.pop(0)}\n"))
        assert self.wait() and len(slept) == 2 and self.capsys.readouterr().out.count("waiting for") == 1
        free[:] = [500]
        assert not self.wait() and sum(slept) == self.i.ROOM_WAIT_SEC
        assert not self.wait() and sum(slept) == self.i.ROOM_WAIT_SEC    # for the whole scan
        free[:] = [500] * 100 + [4000]                                   # as long as it takes for our own
        monkeypatch.setattr(self.i, "_running", {"another recording"})
        assert self.wait()

    def test_starts_one_after_the_other(self, monkeypatch):
        """Two that look at the same free memory at once would both run out of it."""
        import threading
        from concurrent.futures import ThreadPoolExecutor
        looking, worst, lock = [0], [0], threading.Lock()

        def wait():
            with lock:
                looking[0] += 1
                worst[0] = max(worst[0], looking[0])
            self.i.time.sleep(0.3)
            with lock:
                looking[0] -= 1
            return True
        monkeypatch.setattr(self.i, "wait_for_room", wait)
        dirs = [self.tmp / n for n in "abc"]
        for d in dirs:
            d.mkdir()
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda d: self.i.run_sdk(["sleep", "0.1"], d, self.i.GL_ON_GPU), dirs))
        assert worst == [1] and not self.i._running and not self.i._starting.locked()

    def test_nothing_is_started_without_memory(self, monkeypatch):
        monkeypatch.setattr(self.i, "wait_for_room", lambda: False)
        ready, out = self.stitch(":")
        assert ready == {} and self.runs == [] and out.count("the card is out of memory") == 2

    def test_a_frame_cut_short_does_not_count(self):
        ready, _ = self.stitch('[ $i = 11 ] && head -c 200 $f > $d/$i.jpg && kill -9 $$')
        assert ready == self.BOTH and self.runs[1][1] == "10-11-12-20-21-22"

    def test_black_pictures_are_a_failure(self):
        ready, out = self.stitch(f"f={self.tmp}/black.jpg")
        assert ready == self.BOTH and "missing or black" in out and not self.stitcher.on_gpu

    def test_what_neither_can_do_is_reported(self):
        ready, out = self.stitch("exit 3", on_cpu='[ $i = 22 ] && echo "error: no model" && exit 0')
        assert ready == {} and "2 window(s) not stitched: error: no model" in out
        ready, out = self.stitch("", on_cpu='[ $i = 22 ] && exit 3')
        assert ready == {0: self.BOTH[0]} and "1 window(s) not stitched: MediaSDK ended with code 3" in out

    def test_no_driver_in_the_container(self, monkeypatch):
        driver = self.tmp / "nvidia_egl.json"
        monkeypatch.setattr(self.i, "GL_ON_GPU", str(driver))
        driver.write_text('{"ICD": {"library_path": "libc.so.6"}}')
        self.stitcher.check()
        assert self.stitcher.on_gpu and "Stitching on the GPU" in self.capsys.readouterr().out
        driver.write_text('{"ICD": {"library_path": "libnot_there.so.0"}}')
        self.stitcher.check()
        assert not self.stitcher.on_gpu and "no NVIDIA OpenGL driver" in self.capsys.readouterr().out

    def test_cpu_by_setting(self):
        self.stitcher = self.i.Stitcher("cpu")
        self.stitcher.check()
        assert "accel = cpu" in self.capsys.readouterr().out
        assert self.stitch("")[0] == self.BOTH and [r[0] for r in self.runs] == ["cpu"]


class TestDirectionAhead:
    """travel_direction: which way the bike goes, told from how the picture moves."""

    def rays(self, heading, turn=2.0, n=400, noise=0.0005):
        """Points around a camera that moves 2 m that way and turns a little."""
        rng = np.random.default_rng(0)
        way = np.array([np.sin(np.radians(heading)), 0, np.cos(np.radians(heading))])
        pts = rng.uniform(-30, 30, (n, 3)) * [1, 0.3, 1]
        pts = pts[np.linalg.norm(pts, axis=1) > 6]
        c, s = np.cos(np.radians(turn)), np.sin(np.radians(turn))
        spin = np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])
        seen = [pts, (pts - 2 * way) @ spin.T]
        seen = [v / np.linalg.norm(v, axis=1, keepdims=True) + rng.normal(0, noise, v.shape) for v in seen]
        return [v / np.linalg.norm(v, axis=1, keepdims=True) for v in seen]

    @pytest.mark.parametrize("heading", [0, 72, 180, 301])
    def test_heading_whatever_the_turn(self, heading):
        from travel_direction import _heading
        for turn in (0.0, 3.0, -3.0):
            assert abs((_heading(*self.rays(heading, turn)) - heading + 180) % 360 - 180) < 4

    def test_standing_bike_says_nothing(self):
        from travel_direction import _heading
        a, _ = self.rays(72)
        assert _heading(a, a) is None

    def test_moments_have_to_agree(self):
        from travel_direction import _agreed
        assert _agreed([358, 2, 4, 180]) == 2
        assert _agreed([10, 100, 190, 280]) is None and _agreed([70, 71]) is None and _agreed([]) is None

    def test_a_recording_that_stands_takes_the_nearest(self, tmp_path, monkeypatch):
        import insta360_scan as i
        import travel_direction
        found = {"L1": None, "L2": 16.0, "L3": None, "L4": 54.0}
        asked = []
        monkeypatch.setattr(travel_direction, "ahead", lambda f, lrv, *a: asked.append(lrv.stem) or found[lrv.stem])
        monkeypatch.setattr(i, "probe_fps_dur_ct", lambda *a: (30, 60, None))
        pairs = [{"stem": f"V{k}", "lrv": Path(f"L{k}.insv")} for k in (1, 2, 3, 4)]
        cache = tmp_path / "insta360" / "forward.json"
        want = [(16.0, "as in V2"), (16.0, "measured"), (16.0, "as in V2"), (54.0, "measured")]
        assert i.forward_yaws(None, pairs, cache, "", "") == want
        assert i.forward_yaws(None, pairs, cache, "", "") == want and len(asked) == 4       # kept
        assert {y for y, _ in i.forward_yaws(90.0, pairs, cache, "", "")} == {90.0}


class TestMakingClipsAgain:
    """The whole scan with the slow programs replaced."""

    @pytest.fixture(autouse=True)
    def project(self, tmp_path, monkeypatch, capsys):
        import insta360_scan as i
        self.i, self.work, self.auto, self.capsys, self.mp = i, tmp_path, tmp_path / "_autoframe", capsys, monkeypatch
        (tmp_path / "360").mkdir()
        self.names = [f"VID_2025010{k}_100000_00_00{k}" for k in (1, 2, 3)]
        for n in self.names:
            for f in (n, n.replace("_00_00", "_10_00"), n.replace("VID", "LRV").replace("_00_00", "_11_00")):
                (tmp_path / "360" / f"{f}.insv").write_bytes(b"x")
        self.stitched, self.broken, self.paths, self.keys, self.windows = [], set(), {}, [], []
        monkeypatch.setattr(i.bike_view, "sensors", lambda path: None)
        self.found = {"rows": [(50.0, "rear", 0.3), (150.0, "right", 0.2)], "seated": [], "near": {}}
        self.outline, self.turns = bike(), np.array([np.eye(3)] * 3)

        def stitch(sdk, pair, wins, fps, dur, out, *a):
            self.stitched.append(pair["stem"])
            self.windows += [w["ts"] for w in wins]
            if pair["stem"] in self.broken:
                raise RuntimeError("boom\nof the SDK")
            out.mkdir(parents=True)
            return {k: [0, 1, 2] for k in range(len(wins))}

        def assemble(ffmpeg, d, idxs, fps, path, fov, out, *a, **k):
            out.write_text(f"clip {len(self.stitched)}")
            self.paths[out.stem] = path
            return True
        for name, fake in {
                "sdk_binary": lambda cp: Path("sdk"), "make_scorer": lambda *a: None,
                "probe_fps_dur_ct": lambda *a: (30.0, 300.0, 1.7e9), "stitch_windows": stitch,
                "forward_yaws": lambda given, pairs, *a: [(given or 70.0, "measured")] * len(pairs),
                "mounts": lambda pairs, ahead, *a: [{
                    "axes": np.eye(3), "outline": self.outline, "usual": None, "forward": f, "origin": o, "seen": "here",
                    "views": i.bike_view.views(self.outline)} for f, o in ahead],
                "scan_lrv": lambda *a: self.keys.append(a[2]) or self.found,
                "attitude": lambda *a: self.turns, "track_window": lambda *a: None, "assemble_clip": assemble,
                "extract_pool_frame": lambda f, clip, d, scene: (d.mkdir(exist_ok=True), (d / f"{scene}.jpg").touch()),
                "_write_motion_cache": lambda *a, **k: None}.items():
            monkeypatch.setattr(i, name, fake)
        monkeypatch.setattr(i.hf_policy, "apply", lambda: None)

    def scan(self, *options):
        self.stitched.clear()
        self.windows.clear()
        self.mp.setattr("sys.argv", ["scan", str(self.work), *options])
        assert self.i.main() == 0
        return self.capsys.readouterr().out

    def clip(self, k, n=1):
        return self.auto / "autocut" / f"{self.stem(k)}-clip-{n:03d}.mp4"

    def stem(self, k):
        return self.i.source_name(self.work / "360" / f"{self.names[k]}.insv")

    def test_a_recording_that_gets_no_clips_any_more_leaves_none_behind(self):
        self.scan()
        lrv, usual = self.names[1].replace("VID", "LRV").replace("_00_00", "_11_00"), self.i.scan_lrv
        self.mp.setattr(self.i, "scan_lrv", lambda f, *a: {"rows": [], "seated": []} if f.stem == lrv else usual(f, *a))
        (self.done / f"{self.stem(1)}.json").unlink()
        assert "its clips from an earlier scan are removed" in self.scan()
        stem = f"{self.names[1]}-360"
        clips = [f.stem for f in (self.auto / "autocut").glob("*.mp4")]
        assert len(clips) == 4 and not any(c.startswith(stem) for c in clips)
        assert stem not in (self.auto / "scene_scores_allcam.csv").read_text()
        assert not any(c.startswith(stem) for c in self.i.protected_scenes(self.auto))
        assert "earlier scan" not in self.scan()

    def test_ready_clips_stay(self):
        assert "6 clip(s) of 3 recording(s) to make: new" in self.scan()
        assert len(self.stitched) == 3 and self.clip(0).exists()
        assert "to make" not in self.scan() and not self.stitched

    @property
    def done(self):
        return self.auto / "insta360" / "done"

    def record(self, k=0):
        import json
        return json.loads((self.done / f"{self.stem(k)}.json").read_text())

    def as_before(self, **changed):
        """The records as the scan left them until 2026-12-29: one marker for the whole set."""
        import json
        views = self.i.bike_view.views(self.outline)
        angles = {n: [v["yaw"], 0.0 if n != "rear" else v["pitch"], v["fov"], v["low"], v["high"]] for n, v in views.items()}
        for f in list(self.done.iterdir()):
            clips = json.loads(f.read_text())["clips"]
            f.with_suffix(".0123456789abcdef").write_text(json.dumps({
                "windows": [{k: c[k] for k in ("ts", "view", "score", "instead")} for c in clips.values()],
                "clip length": 6.0, "clip size": self.i.CLIP_SIZE, "stitch size": self.i.STITCH_SIZE,
                "stitch type": "optflow", "tracking": True, "direction ahead": 70, "views": angles, "view": self.i.VIEW,
                "left out": [], "shown": {n: c["shown"] for n, c in clips.items()}, **changed}))
            f.unlink()

    def test_clips_nobody_knows_of_are_made_again(self):
        self.scan()
        for m in list(self.done.iterdir()):       # as the old scan left them
            m.rename(m.with_suffix(".0123456789abcdef")).write_text("")
        (self.auto / "trimmed").mkdir()
        cut = self.auto / "trimmed" / f"{self.clip(0).stem}_t3.000.mp4"
        cut.touch()
        out = self.scan()
        assert "6 clip(s) of 3 recording(s) to make: made before there were views by where the rider is" in out
        assert len(self.stitched) == 3 and not cut.exists()
        assert not self.scan("--jobs", "1").count("to make")

    def test_the_rear_clips_of_the_old_record_stay(self):
        self.scan()
        self.as_before()
        rear, right, marks = self.clip(0), self.clip(0, 2), self.record_rows()
        rear.write_text("made on the 29th")
        out = self.scan()
        assert "3 clip(s) stay as they are" in out and "3 clip(s) of 3 recording(s) to make: changed: view angles, tracking" in out
        assert self.windows == [147.0] * 3 and rear.read_text() == "made on the 29th" != right.read_text()
        assert self.record_rows() == marks and [f.suffix for f in self.done.iterdir()] == [".json"] * 3
        assert "to make" not in self.scan() and not self.stitched

    def record_rows(self):
        import csv
        with open(self.auto / "scene_scores_allcam.csv") as f:
            return {r["scene"]: (r["score"], r["offset_sec"], r["view"]) for r in csv.DictReader(f)}

    def test_clips_stay_whatever_stitched_them(self):
        self.scan("--accel", "cpu")
        assert "accel" not in str(self.record()["clips"])
        for accel in ("auto", "cpu"):
            assert "6 clip(s) stay" in self.scan("--accel", accel) and not self.stitched

    def test_a_window_that_was_not_stitched_is_tried_again(self):
        usual = self.i.stitch_windows
        self.mp.setattr(self.i, "stitch_windows", lambda *a: {0: usual(*a)[0]})
        assert "Not all clips made" in self.scan() and len(self.record_rows()) == 3
        self.mp.setattr(self.i, "stitch_windows", usual)
        assert "3 clip(s) stay" in self.scan() and self.windows == [147.0] * 3

    def test_new_moments_for_a_side_do_not_move_the_rear_clip(self):
        self.scan()
        # Something close at 150 s, open at 200 s, and a rear moment better than the old one
        self.found = {"rows": [(50.0, "rear", 0.3), (100.0, "rear", 0.9), (150.0, "right", 0.2), (200.0, "right", 0.1)],
                      "seated": [], "near": {"right": [[t, 0.9 if t < 180 else 0.1] for t in range(300)]}}
        self.scan("--clips", "rear 1, right 1")                     # another choice: everything is looked at again
        assert sorted(set(self.windows)) == [97.0, 197.0]
        rear = self.clip(0).read_text()
        self.found["rows"].append((250.0, "rear", 2.0))
        assert "to make" not in self.scan("--clips", "rear 1, right 1")     # the same choice, and both clips still hold
        self.found["near"]["right"] = [[t, 0.1 if t < 180 else 0.9] for t in range(300)]
        out = self.scan("--clips", "rear 1, right 1")
        assert set(self.windows) == {147.0} and "3 clip(s) stay" in out and ": " + self.i.NEAR in out
        assert "hidden by something close to the road: right" in out and self.clip(0).read_text() == rear

    def climb(self, start=20.0, stop=120.0, go=260.0, end=295.0):
        """A ride up to a summit in the second recording; its bike stands from stop to go."""
        import json
        me = self.stem(1)
        self.mp.setattr(self.i.gravel, "clock", lambda *a, **k: {self.stem(k): 1000.0 * k for k in range(3)})
        self.auto.mkdir(exist_ok=True)
        (self.auto / "gravel.json").write_text(json.dumps({"ride": {
            "from": [me, start], "start": [me, start], "stop": [me, stop], "go": [me, go], "end": [me, end]}}))

    def test_a_climb_gets_clips_of_its_own_and_the_others_stay(self):
        self.found["rows"] = [(float(t), v, 0.2 + t % 7 / 100) for t in range(1, 300, 2) for v in ("rear", "left", "right")]
        self.scan("--clips", "rear 1, left 1, right 1")
        before = {f.name: f.read_text() for f in (self.auto / "autocut").glob("*.mp4")}
        rows = self.record_rows()
        self.climb()
        out = self.scan("--clips", "rear 1, left 1, right 1")
        clips = {f.name: f.read_text() for f in (self.auto / "autocut").glob("*.mp4")}
        assert {n: clips[n] for n in before} == before and "9 clip(s) stay" in out
        extra = {n: c for n, c in self.record(1)["clips"].items() if self.i.gravel.is_extra(f"x-clip-{n}")}
        assert len(clips) - len(before) == len(extra) >= 4 and set(self.stitched) == {self.stem(1)}
        assert {c["view"] for c in extra.values() if c["ts"] >= 120} == {"rear"}
        assert all(20 <= c["ts"] and c["ts"] + 6 <= 260 for c in extra.values())
        now = self.record_rows()
        assert {n: now[n] for n in rows} == rows and len(now) == len(clips)
        assert "to make" not in self.scan("--clips", "rear 1, left 1, right 1") and not self.stitched
        (self.auto / "gravel.json").write_text('{"ride": {"why": "none"}}')
        self.scan("--clips", "rear 1, left 1, right 1")
        assert {f.name: f.read_text() for f in (self.auto / "autocut").glob("*.mp4")} == before and self.record_rows() == rows

    def test_blocked_sides_are_reported(self):
        self.found = {"rows": [(50.0, "rear", 0.3), (100.0, "rear", 0.2), (150.0, "right", 0.2)], "seated": [],
                      "near": {"right": [[t, 0.9] for t in range(300)]}}
        out = self.scan("--clips", "rear 1, right 1")
        assert "right: 0 clip(s) instead of 1, the other views take over; moments refused: 1 x something close" in out
        assert set(self.windows) == {47.0, 97.0} and set(self.views().values()) == {"rear"}

    def test_a_stopped_scan_goes_on_where_it_was(self):
        usual, count = self.i.assemble_clip, []

        def stops(*a, **k):
            count.append(1)
            if len(count) == 4:
                raise KeyboardInterrupt
            return usual(*a, **k)
        self.mp.setattr(self.i, "assemble_clip", stops)
        with pytest.raises(KeyboardInterrupt):
            self.scan("--jobs", "1")
        assert self.clip(1).exists() and not self.clip(1, 2).exists()
        # The recording that was finished is in the pool, the ready clip of the other is not taken for a stray
        assert {s for s in self.record_rows()} == {self.clip(0).stem, self.clip(0, 2).stem}
        assert self.clip(1).stem in self.i.protected_scenes(self.auto)
        self.mp.setattr(self.i, "assemble_clip", usual)
        out = self.scan("--jobs", "1")
        assert "5 clip(s) stay" in out and self.windows == [147.0] and len(self.record_rows()) == 6

    def test_a_clip_that_fails_leaves_the_old_one(self):
        self.scan()
        old, usual = self.clip(0).write_text("old") and "old", self.i.assemble_clip
        self.mp.setattr(self.i, "assemble_clip", lambda *a, **k: False)
        assert "Not all clips made" in self.scan("--clip-size", "1920x1080") and self.clip(0).read_text() == old
        assert len(self.record_rows()) == 6
        self.mp.setattr(self.i, "assemble_clip", usual)
        assert "6 clip(s) of 3 recording(s) to make: changed: clip size" in self.scan("--clip-size", "1920x1080")
        assert self.clip(0).read_text() != old

    def test_a_new_size_is_a_reason(self):
        self.scan()
        assert "to make: changed: clip size" in self.scan("--clip-size", "1920x1080")
        assert "to make" not in self.scan("--clip-size", "1920x1080")

    def test_the_round_before_is_named(self):
        self.scan()
        self.as_before(view=2)
        assert "6 clip(s) of 3 recording(s) to make: made before there were views by where the rider is" in self.scan()

    def test_other_views_are_a_reason(self):
        self.scan()
        self.outline = bike(140)
        assert "recording(s) to make: changed: view angles" in self.scan()

    def test_the_clips_look_down_as_far_as_the_view(self):
        out = self.scan()
        pitch = {n: {p for _, p in path} for n, path in self.paths.items() if self.names[0] in n}
        assert list(pitch.values()) == [{self.i.bike_view.REAR_PITCH}, {self.i.bike_view.SIDE_PITCH}] \
            and f"wide, tilted {self.i.bike_view.REAR_PITCH:+.1f}°)" in out

    def test_another_tilt_scores_and_makes_the_clips_again(self):
        self.scan()
        before = self.keys[0]
        self.keys.clear()
        self.scan()
        assert self.keys[0] == before and not self.stitched
        self.keys.clear()
        self.mp.setattr(self.i.bike_view, "REAR_PITCH", self.i.bike_view.REAR_PITCH + 2)
        out = self.scan()
        assert self.keys[0] != before and len(self.stitched) == 3
        assert "3 clip(s) stay" in out and "3 clip(s) of 3 recording(s) to make: changed: view angles" in out
        assert set(self.windows) == {47.0}

    def views(self):
        import csv
        with open(self.auto / "scene_scores_allcam.csv") as f:
            return {r["scene"].split("-", 1)[1]: r["view"] for r in csv.DictReader(f) if self.names[0] in r["scene"]}

    def test_every_clip_knows_its_view(self):
        self.scan()
        assert self.views() == {"360-clip-001": "rear", "360-clip-002": "right"}
        self.scan()
        assert self.views() == {"360-clip-001": "rear", "360-clip-002": "right"}

    def test_another_view_when_the_lean_brings_the_rider_in(self):
        from bike_view import leaning
        self.turns = np.array([leaning(-45).T] * 3)
        out = self.scan()
        assert "clip 2: rear instead of right" in out and self.views()["360-clip-002"] == "rear"
        self.scan()
        assert not self.stitched and self.views()["360-clip-002"] == "rear"

    def test_a_clip_without_a_direction_is_left_out(self):
        self.turns = None
        assert "clip 1 left out" in self.scan() and not self.clip(0).exists()
        assert "to make" not in self.scan()

    def test_a_lost_clip_is_made_again(self):
        self.scan()
        self.clip(1).unlink()
        assert "1 clip(s) of 1 recording(s) to make: some of the files are gone" in self.scan()
        assert self.windows == [47.0] and self.clip(1).exists()

    def test_a_shorter_set_leaves_nothing_behind(self):
        self.scan()
        self.scan("--clips", "rear 1")
        assert not self.stitched
        assert self.clip(0).exists() and not self.clip(0, 2).exists()
        for name in ("scene_scores_allcam.csv", "insta360/own_scenes.json"):
            assert "clip-002" not in (self.auto / name).read_text()

    def test_one_broken_recording_does_not_stop_the_others(self):
        self.broken = {self.stem(1)}
        out = self.scan()
        assert f"[{self.stem(1)}] ! failed: boom\n[{self.stem(1)}] of the SDK\n" in out
        assert "[ 3/3] recordings ready, 1 failed" in out and f"try again: {self.stem(1)}" in out
        assert self.clip(0).exists() and self.clip(2).exists() and not self.clip(1).exists()
        self.broken = set()
        self.scan()
        assert self.stitched == [self.stem(1)] and self.clip(1).exists()

    def test_every_line_of_a_recording_names_it(self):
        lines = self.scan().split("recordings ready, 3 at once")[1].splitlines()
        own = [ln for ln in lines if "clip " in ln or "stitching" in ln or "clips:" in ln]
        assert len(own) == 12 and all(ln.startswith("[VID_") for ln in own)


class TestRecordingsThatFail:
    """Pass 1 of the 360 scan: an error stays with its recording."""
    project, scan, clip, stem, done = (TestMakingClipsAgain.__dict__[k] for k in ("project", "scan", "clip", "stem", "done"))

    def fail(self, *which, error=RuntimeError("no picture\nat all")):
        usual = self.i.scan_lrv
        bad = {self.names[k].replace("VID", "LRV").replace("_00_00", "_11_00") for k in which}

        def scan_lrv(lrv, *a):
            if lrv.stem in bad:
                raise error
            return usual(lrv, *a)
        self.mp.setattr(self.i, "scan_lrv", scan_lrv)
        return usual

    def pool(self):
        import csv
        with open(self.auto / "scene_scores_allcam.csv") as f:
            return {r["scene"] for r in csv.DictReader(f)}

    def end(self, code=0):
        return self.i.ending(self.auto, os.getpid(), code)

    def test_the_others_are_scored_and_stitched(self):
        usual = self.fail(1)
        out = self.scan()
        assert self.stitched == [self.stem(0), self.stem(2)] or sorted(self.stitched) == [self.stem(0), self.stem(2)]
        assert "! failed: no picture\n" in out and f"the next scan will try again: {self.stem(1)}" in out
        head, which, what = self.end()
        assert "1 of 3 recording(s)" in head and which.split() == [f"{self.stem(1)}:", "no", "picture"]
        assert "Run Analyze again" in what
        self.mp.setattr(self.i, "scan_lrv", usual)
        assert "2 clip(s) of 1 recording(s) to make: new" in self.scan() and self.stitched == [self.stem(1)]
        assert self.end() == []

    def test_earlier_clips_and_marks_stay(self):
        import scene_marks
        self.scan()
        before = {f.name: f.read_text() for f in (self.auto / "autocut").glob("*.mp4")}
        marks = {self.clip(1).stem: "ban", self.clip(1, 2).stem: "include"}
        for which in ((1,), (0, 1, 2)):
            params = {"manual_overrides": dict(marks)}
            scene_marks.snapshot(self.auto)
            self.fail(*which)
            self.scan("--min-gap", "31")
            self.i.reintegrate(self.auto)                 # as Analyze does afterwards
            scene_marks.transfer(params, self.auto, scene_marks.read_positions(self.auto))
            assert {f.name: f.read_text() for f in (self.auto / "autocut").glob("*.mp4")} == before
            assert self.pool() == {Path(n).stem for n in before} and params["manual_overrides"] == marks
            assert before.keys() <= {f"{s}.mp4" for s in self.i.protected_scenes(self.auto)}

    def test_failures_of_both_passes_are_told_together(self):
        self.fail(0, error=type("OutOfMemoryError", (RuntimeError,), {})("Tried to allocate 304 MiB\n..."))
        self.broken.add(self.stem(2))
        self.scan()
        assert self.end()[1:3] == [f"    {self.stem(0)}: the card is out of memory", f"    {self.stem(2)}: boom"]

    def test_a_scan_that_breaks_off(self):
        self.scan()
        self.mp.setattr(self.i, "Stitcher", lambda accel: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            self.scan()
        end = self.end(1)
        assert "ended with an error (exit 1), 3 of 3" in end[0] and self.i.NOT_DONE in end[1]
        assert len(self.pool()) == 6 and len(list((self.auto / "autocut").glob("*.mp4"))) == 6
        assert "before the first recording (exit 1)" in self.i.ending(self.auto, -1, 1)[0]      # left by another scan
        assert self.i.ending(self.auto, -1, 0) == []

    def test_a_cancelled_scan_is_no_failed_recording(self):
        """Only errors are kept to a recording, a stop gets through."""
        self.fail(0, error=KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            self.scan()
        assert self.stitched == []


class TestScoringWithLittleMemory:
    """make_scorer() with a small model that runs out of memory above a number of pictures."""

    @pytest.fixture(autouse=True)
    def model(self, monkeypatch, capsys):
        torch = pytest.importorskip("torch")
        open_clip = pytest.importorskip("open_clip")
        import insta360_scan as i
        self.i, self.capsys, self.tries, self.room = i, capsys, [], 64
        case = self

        class Model(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.text = torch.nn.Linear(1, 1)

            def encode_text(self, tokens):
                assert self.text
                return torch.eye(2)[tokens]

            def encode_image(self, imgs):
                case.tries.append(len(imgs))
                if len(imgs) > case.room:
                    raise torch.OutOfMemoryError("CUDA out of memory. Tried to allocate 304.00 MiB")
                return torch.stack([imgs, 1 - imgs], 1)
        self.net = Model()
        monkeypatch.setattr(open_clip, "create_model_and_transforms",
                            lambda *a, **k: (self.net, None, lambda im: torch.tensor(im.getpixel((0, 0))[0] / 255)))
        monkeypatch.setattr(i.hf_policy, "get_tokenizer", lambda name: lambda words: torch.tensor([len(w) for w in words]))
        monkeypatch.setattr("device_policy.select_torch_device", lambda who: "cpu")
        self.score = i.make_scorer([""], ["x"], 0.5)

    def rows(self, n):
        return self.score(iter([(np.full((2, 2, 3), k, np.uint8), float(k), "rear") for k in range(n)]))

    def test_the_text_part_is_gone(self):
        assert not hasattr(self.net, "text") and len(self.rows(3)) == 3

    @pytest.mark.parametrize("room", [63, 30, 5])
    def test_smaller_batches_give_the_same_rows(self, room):
        whole = self.rows(150)
        assert [r[0] for r in whole] == list(range(150)) and self.tries == [64, 64, 22]
        self.tries.clear()
        self.capsys.readouterr()
        self.room = room
        assert self.rows(150) == whole
        smaller = [n for n in self.tries if n > room]
        assert self.capsys.readouterr().out.count("the card is out of memory") == len(smaller) <= 4
        assert sum(n for n in self.tries if n <= room) == 150          # none twice, none left out

    def test_gives_up_at_a_sensible_size(self):
        self.room = 1
        with pytest.raises(self.i_error()):
            self.rows(150)
        assert self.tries == [64, 32, 16, 8, 4]

    def i_error(self):
        import torch
        return torch.OutOfMemoryError


class TestPreviewThatFails:
    @pytest.mark.parametrize("frames", [0, 3])
    def test_leaves_no_cache(self, tmp_path, monkeypatch, frames):
        """Also when the preview could be read in part."""
        import insta360_scan as i
        size = i.PANO_W * i.PANO_H * 3
        fake = tmp_path / "ffmpeg"
        fake.write_text(f"#!/bin/sh\nhead -c {size * frames} /dev/zero\necho no memory >&2\nexit 1\n")
        fake.chmod(0o755)
        with pytest.raises(RuntimeError, match="no memory"):
            list(i._panoramas(str(fake), tmp_path / "LRV.insv", 30))
        monkeypatch.setattr(i.bike_view, "sensors", lambda path: None)
        monkeypatch.setattr(i.bike_view, "leans", lambda *a: None)
        monkeypatch.setattr(i.bike_view, "lean_at", lambda *a: 0.0)
        monkeypatch.setattr(i.bike_view, "turning_at", lambda *a: np.eye(3))
        monkeypatch.setattr(i.roadside, "near_share", lambda *a: 0.0)
        cache = tmp_path / "raw" / "LRV.json"
        with pytest.raises(RuntimeError):
            i.scan_lrv(tmp_path / "LRV.insv", cache, {}, 2.0,
                       {"views": i.bike_view.views(None), "axes": np.eye(3), "outline": None, "usual": None},
                       str(fake), lambda items: [[ts, name, 0.0] for _, ts, name in items], 30.0)
        assert not cache.parent.exists() or not list(cache.parent.iterdir())


class TestWaysOf360InTheLog:
    def test_counts_the_views_even_when_clips_carry_a_picture_vector(self):
        from music_driven import ways_of_360
        shot = lambda cam, way: {"camera": cam, "clip": {"way_360": way, "view": np.ones(3)}}
        assert ways_of_360([shot("360", "rear"), shot("helmet", ""), shot("360", "left"), shot("360", "rear")]) \
            == "2 rear, 1 left"
        assert ways_of_360([shot("360", "rear"), shot("360", "")]) == "1 rear, 1 of no known view"
        assert ways_of_360([shot("360", ""), shot("helmet", "")]) == ""


class TestMarksOfAView:
    def test_same_moment_another_view_is_another_clip(self):
        from scene_marks import move_marks
        at = lambda n: f"V-360-clip-00{n}"
        old = {at(1): (10.0, 6.0, "rear"), at(2): (50.0, 6.0, "left"), at(3): (90.0, 6.0), at(4): (130.0, 6.0, "right")}
        new = {at(1): (10.0, 6.0, "left"), at(2): (52.0, 6.0, "left"), at(3): (90.0, 6.0, "rear"),
               at(5): (130.0, 6.0, "right")}
        assert move_marks({k: "ban" for k in old}, old, new)[0] == {at(2): "ban", at(5): "ban"}

    def test_positions_carry_the_view(self, tmp_path):
        from scene_marks import read_positions
        (tmp_path / "scene_scores_allcam.csv").write_text(
            "scene,offset_sec,duration,view\nV-360-clip-001,10,6,rear\nH-clip-001,20,6,\n")
        got = read_positions(tmp_path)
        assert got["V-360-clip-001"][0] == 10 and got["V-360-clip-001"][2] == "rear" and len(got["H-clip-001"]) == 2


class TestCameraListChange:
    def test_finds_the_cameras_of_the_last_scan(self):
        from pipeline import _scan_id, _scanned_cameras
        folders = ["helmet", "back", "360", "photos"]
        old = _scan_id("SO400M|webli", ["helmet", "back"])
        assert _scanned_cameras(old, "SO400M|webli", folders) == {"helmet", "back"}
        assert _scanned_cameras(old, "ViT-H|dfn5b", folders) is None
        assert _scanned_cameras(old, "SO400M|webli", ["helmet", "360"]) is None

    def test_only_what_the_scan_made_goes(self, tmp_path):
        from insta360_scan import save_manifest
        from pipeline import _forget_other_sources
        auto = tmp_path / "_autoframe"
        source = tmp_path / "back" / "B.mp4"
        source.parent.mkdir()
        source.touch()
        made = {"autocut": ["{}-clip-001.mp4"], "frames": ["{}-clip-001.jpg", "{}-clip-001_f0.jpg"],
                "trimmed": ["{}-clip-001_t3.000.mp4"], "frame_raw_scores": ["{}.json"], "selected_peaks": ["{}.json"]}
        for d, names in made.items():
            (auto / d).mkdir(parents=True)
            for n in names:
                for src in ("H", "B"):
                    (auto / d / n.format(src)).touch()
        ours = auto / "autocut" / "B-360-clip-001.mp4"
        photo = auto / "frames" / "P-photo-001.jpg"
        ours.touch(), photo.touch()
        (auto / "insta360").mkdir()
        save_manifest(auto, [{"scene": "B-360-clip-001", "score": 0.1}], ["B-360"], {"B-360-clip-001": 6})
        assert _forget_other_sources(auto, {"H"}) == 1
        left = {f.name for d in made for f in (auto / d).iterdir()}
        assert left == {n.format("H") for names in made.values() for n in names} | {ours.name, photo.name}
        assert source.exists()


class TestDefaultChronology:
    def said(self, own="", common=""):
        import configparser
        from edit_plan import follows_the_day
        cps = configparser.ConfigParser(), configparser.ConfigParser()
        for cp, text in zip(cps, (own, common)):
            cp.read_string("[music_driven]\n" + text)
        return follows_the_day(*cps)

    def test_off_unless_the_project_says_so(self):
        assert self.said() is False and self.said(common="chronology = false") is False
        assert self.said("chronology = true", "chronology = false") is True
        assert self.said("chronology = false", "chronology = true") is False

    def test_former_traditional_follows_the_day(self):
        old = "ui_timeline_method = traditional\n"
        assert self.said(old, "chronology = false") is True
        assert self.said(old + "chronology = false") is False

    def test_config_ini_and_the_window(self, tmp_path):
        import configparser
        root = Path(__file__).parent.parent
        cp = configparser.ConfigParser()
        cp.read(root / "config.ini")
        assert cp.getboolean("music_driven", "chronology") is False
        assert 'id="m-settings-chronology">' in (root / "webapp/static/index.html").read_text()
        from webapp.routers.jobs import read_job_config, save_job_config
        assert read_job_config(tmp_path)["chronology"] is False
        save_job_config(tmp_path, {"chronology": True, "forward_yaw": "72"})
        assert read_job_config(tmp_path)["chronology"] is True and read_job_config(tmp_path)["forward_yaw"] == "72"
        save_job_config(tmp_path, {"forward_yaw": ""})
        assert "forward_yaw_deg" not in (tmp_path / "config.ini").read_text()


class TestScanLock:
    def test_blocks_concurrent_live_process(self, tmp_path):
        # Must be a PID that is NOT our own — self-PID is intentionally a
        # hit (re-audit #1: execve-preserved PID re-acquiring its own
        # lock). Use a real other live process to simulate a genuine
        # concurrent scan.
        import subprocess
        from insta360_scan import acquire_lock, release_lock
        other = subprocess.Popen(["sleep", "5"])
        try:
            lockfile = tmp_path / "insta360" / ".scan.lock"
            lockfile.parent.mkdir(parents=True)
            lockfile.write_text(str(other.pid))
            assert acquire_lock(tmp_path) is None   # other live pid → blocked
        finally:
            other.kill()
            other.wait()
        l = acquire_lock(tmp_path)   # now stale → reclaimable
        assert l is not None
        release_lock(l)
        assert acquire_lock(tmp_path) is not None

    def test_reclaims_stale_dead_pid(self, tmp_path):
        from insta360_scan import acquire_lock, release_lock
        lockfile = tmp_path / "insta360" / ".scan.lock"
        lockfile.parent.mkdir(parents=True)
        lockfile.write_text("999999999")   # not a live pid
        l = acquire_lock(tmp_path)
        assert l is not None
        release_lock(l)

    def test_own_pid_reacquires_after_execve(self, tmp_path):
        # Re-audit High #1 (reproduced in production): hf_policy's offline-
        # retry re-execs via os.execve, which PRESERVES the PID. The
        # re-exec'd process calling acquire_lock() again must see its own
        # PID and succeed — not treat itself as a live blocker and refuse
        # to ever download the model.
        from insta360_scan import acquire_lock
        l1 = acquire_lock(tmp_path)
        assert l1 is not None
        l2 = acquire_lock(tmp_path)   # simulates the post-execve re-call
        assert l2 is not None


class TestMergeAndManifest:
    def _rows(self):
        return [{"scene": "VID_X_00_001-clip-001", "score": 0.5,
                 "offset_sec": 10.0},
                {"scene": "VID_X_00_001-clip-002", "score": 0.6,
                 "offset_sec": 40.0}]

    def test_merge_creates_and_updates(self, tmp_path):
        from insta360_scan import merge_outputs
        merge_outputs(tmp_path, self._rows(), ["VID_X_00_001"],
                      {"VID_X_00_001-clip-001": 6.0})
        csv_text = (tmp_path / "scene_scores_allcam.csv").read_text()
        assert csv_text.count("VID_X_00_001-clip-001") == 1
        # re-merge with a changed score must replace, not duplicate
        rows2 = self._rows()
        rows2[0]["score"] = 0.9
        merge_outputs(tmp_path, rows2, ["VID_X_00_001"], {})
        csv_text = (tmp_path / "scene_scores_allcam.csv").read_text()
        assert csv_text.count("VID_X_00_001-clip-001") == 1
        assert "0.9" in csv_text
        cams = (tmp_path / "camera_sources.csv").read_text()
        assert cams.count("VID_X_00_001") == 1 and ",360" in cams

    def test_manifest_roundtrip_and_reintegrate(self, tmp_path):
        from insta360_scan import (save_manifest, protected_scenes,
                                   reintegrate)
        (tmp_path / "autocut").mkdir()
        (tmp_path / "autocut" / "VID_X_00_001-clip-001.mp4").touch()
        save_manifest(tmp_path, self._rows(), ["VID_X_00_001"],
                      {"VID_X_00_001-clip-001": 6.0,
                       "VID_X_00_001-clip-002": 6.0})
        assert protected_scenes(tmp_path) == {"VID_X_00_001-clip-001",
                                              "VID_X_00_001-clip-002"}
        # clip-002 file is gone → reintegrate must restore only clip-001
        assert reintegrate(tmp_path) == 1
        csv_text = (tmp_path / "scene_scores_allcam.csv").read_text()
        assert "clip-001" in csv_text and "clip-002" not in csv_text

    def test_protected_scenes_empty_without_manifest(self, tmp_path):
        from insta360_scan import protected_scenes
        assert protected_scenes(tmp_path) == set()


# ── music_driven: pure helpers ───────────────────────────────────────────────

class TestMusicDriven:
    def test_parse_cam_pattern(self):
        from music_driven import _parse_cam_pattern
        assert _parse_cam_pattern("aabaab", ["helmet", "back"]) == \
            ["helmet", "helmet", "back", "helmet", "helmet", "back"]
        assert _parse_cam_pattern("", ["helmet", "back"]) is None
        assert _parse_cam_pattern("ab", ["only"]) is None

    def test_clip_source_strips_only_terminal_suffix(self):
        from music_driven import _clip_source
        assert _clip_source("VID_20250423_082930_00_001-clip-001") == \
            "VID_20250423_082930_00_001"
        assert _clip_source("GX01-scene-042") == "GX01"
        assert _clip_source("name-without-suffix") == "name-without-suffix"


class TestMotionCache:
    def test_fingerprint_matches_current_file_and_changes_on_write(self, tmp_path):
        from media_probe import motion_cache_fingerprint
        p = tmp_path / "clip.mp4"
        p.write_bytes(b"abc")
        fp1 = motion_cache_fingerprint(p)
        assert fp1 is not None
        p.write_bytes(b"abcdef")  # size change → fingerprint must change
        fp2 = motion_cache_fingerprint(p)
        assert fp2 != fp1

    def test_fingerprint_none_for_missing_file(self, tmp_path):
        from media_probe import motion_cache_fingerprint
        assert motion_cache_fingerprint(tmp_path / "missing.mp4") is None

    def test_lookup_hit_on_matching_fingerprint(self, tmp_path):
        from media_probe import motion_cache_fingerprint, motion_cache_lookup
        p = tmp_path / "a-clip-001.mp4"
        p.write_bytes(b"fake clip bytes")
        fp = motion_cache_fingerprint(p)
        cache = {"a-clip-001": {"mtime": fp[0], "size": fp[1],
                                "dur": 6.0, "peak": 1.2, "lvl": 3.4}}
        entry = motion_cache_lookup(cache, "a-clip-001", p)
        assert entry is not None and entry["lvl"] == 3.4

    def test_lookup_miss_when_file_changed_since_cache_write(self, tmp_path):
        # The exact scenario motion_cache exists to avoid trusting blindly:
        # a re-extracted clip (new bytes) must NOT reuse a stale motion value.
        from media_probe import motion_cache_fingerprint, motion_cache_lookup
        p = tmp_path / "a-clip-001.mp4"
        p.write_bytes(b"original bytes")
        fp_old = motion_cache_fingerprint(p)
        cache = {"a-clip-001": {"mtime": fp_old[0], "size": fp_old[1],
                                "dur": 6.0, "peak": 1.2, "lvl": 3.4}}
        p.write_bytes(b"re-extracted, different content, different size!!")
        assert motion_cache_lookup(cache, "a-clip-001", p) is None

    def test_lookup_miss_when_scene_absent(self, tmp_path):
        from media_probe import motion_cache_lookup
        p = tmp_path / "a-clip-001.mp4"
        p.write_bytes(b"x")
        assert motion_cache_lookup({}, "a-clip-001", p) is None

    def test_save_and_load_roundtrip(self, tmp_path):
        from media_probe import save_motion_cache, load_motion_cache
        cache_path = tmp_path / "motion_cache.json"
        data = {"scene-001": {"mtime": 1.0, "size": 2, "dur": 6.0,
                              "peak": 0.5, "lvl": 7.0}}
        save_motion_cache(cache_path, data)
        assert load_motion_cache(cache_path) == data

    def test_save_prunes_entries_outside_valid_scenes(self, tmp_path):
        # analyse_clips()/clip_scan.py pass valid_scenes so a cache entry for
        # a since-deleted clip doesn't linger forever.
        from media_probe import save_motion_cache, load_motion_cache
        cache_path = tmp_path / "motion_cache.json"
        data = {"keep": {"mtime": 1.0, "size": 2, "dur": 6.0, "peak": 0.5, "lvl": 7.0},
                "vanished": {"mtime": 1.0, "size": 2, "dur": 6.0, "peak": 0.5, "lvl": 7.0}}
        save_motion_cache(cache_path, data, valid_scenes={"keep"})
        assert set(load_motion_cache(cache_path)) == {"keep"}

    def test_load_missing_cache_returns_empty_dict(self, tmp_path):
        from media_probe import load_motion_cache
        assert load_motion_cache(tmp_path / "nope.json") == {}

    def test_motion_profile_short_clip_skips_ffmpeg(self):
        # Pure guard clause (duration < 0.5s) — must short-circuit before any
        # subprocess call, so this stays runnable without ffmpeg installed.
        from media_probe import motion_profile
        peak, lvl = motion_profile(Path("/nonexistent.mp4"), duration=0.1)
        assert (peak, lvl) == (0.0, 0.0)


# ── webapp.routers.jobs: update_config_ini (2026-10-11) ──────────────────────
# Clearing a numeric field used to write "key = " (empty, present) instead of
# removing the line. configparser's fallback= only applies when a key is
# fully ABSENT — an empty-but-present value raises ValueError in every
# direct cp.getfloat()/cp.getint() call with no try/except (confirmed:
# select_scenes.py crashed on a real project after clearing gps_weight via
# Settings). Deleting the line instead makes fallback= work everywhere.

class TestUpdateConfigIni:
    def test_clearing_existing_key_deletes_the_line(self, tmp_path):
        from webapp.routers.jobs import update_config_ini
        cfg = tmp_path / "config.ini"
        cfg.write_text("[scene_selection]\nthreshold = 0.148\ngps_weight = 0.35\n")
        update_config_ini(cfg, {"scene_selection": {"gps_weight": ""}})
        text = cfg.read_text()
        assert "gps_weight" not in text
        assert "threshold = 0.148" in text

    def test_clearing_absent_key_is_a_noop(self, tmp_path):
        from webapp.routers.jobs import update_config_ini
        cfg = tmp_path / "config.ini"
        cfg.write_text("[scene_selection]\nthreshold = 0.148\n")
        update_config_ini(cfg, {"scene_selection": {"gps_weight": ""}})
        assert cfg.read_text() == "[scene_selection]\nthreshold = 0.148\n"

    def test_delete_and_append_in_same_call_keeps_insertion_point_correct(self, tmp_path):
        # Regression for an index-alignment bug caught while writing this
        # fix: deleting a line shifts every later line's index down by one,
        # which must be accounted for before computing where to insert a
        # brand-new key in the same call — otherwise the new key lands in
        # the wrong section (or past the end of a short file).
        from webapp.routers.jobs import update_config_ini
        cfg = tmp_path / "config.ini"
        cfg.write_text(
            "[scene_selection]\n"
            "threshold = 0.148\n"
            "gps_weight = 0.35\n"
            "\n"
            "[video]\n"
            "x264_crf = 15\n"
        )
        update_config_ini(cfg, {
            "scene_selection": {"gps_weight": ""},   # delete
            "video":           {"x264_preset": "fast"},  # append, new key
        })
        lines = cfg.read_text().splitlines()
        video_idx = lines.index("[video]")
        assert "x264_crf = 15" in lines[video_idx:]
        assert "x264_preset = fast" in lines[video_idx:]
        assert "gps_weight" not in cfg.read_text()

    def test_setting_existing_key_still_overwrites_in_place(self, tmp_path):
        from webapp.routers.jobs import update_config_ini
        cfg = tmp_path / "config.ini"
        cfg.write_text("[scene_selection]\ngps_weight = 0.35\n")
        update_config_ini(cfg, {"scene_selection": {"gps_weight": "0.5"}})
        assert "gps_weight = 0.5" in cfg.read_text()


# ── GPS excitement ───────────────────────────────────────────────────────────

def _gps_track(speeds, t0=1_000_000.0):
    return [{"ts": t0 + i, "lat": 0.0, "lon": 0.0, "alt": 900.0,
             "speed_kmh": v, "turn_deg_s": 20.0, "alt_change_ms": 1.0}
            for i, v in enumerate(speeds)]


def _gps_entry(*args, **kw):
    track = _gps_track(*args, **kw)
    return {"start": track[0]["ts"], "track": track}


class TestGpsExcitement:
    def test_standstill_has_zero_excitement(self):
        from gps_index import gps_excitement_series
        track = _gps_track([60.0] * 20 + [2.0] * 10 + [60.0] * 20)
        exc = gps_excitement_series(track, [float(i) for i in range(50)])
        assert exc[20:30] == [0.0] * 10
        assert min(exc[:20] + exc[30:]) > 0

    def test_threshold_shared_with_metrics(self):
        from gps_index import MOVING_MIN_KMH, _gps_metrics, gps_excitement_series
        below = _gps_track([MOVING_MIN_KMH - 0.1] * 5)
        at = _gps_track([MOVING_MIN_KMH] * 5)
        assert gps_excitement_series(below, [2.0]) == [0.0]
        assert gps_excitement_series(at, [2.0])[0] > 0
        assert _gps_metrics(below, below[0]["ts"], 5)["gps_turn_max"] == 0.0
        assert _gps_metrics(at, at[0]["ts"], 5)["gps_turn_max"] == 20.0

    def test_offsets_count_from_first_gps_sample(self):
        # The camera clock never enters: the same ride at any absolute time
        # gives the same series.
        from gps_index import gps_excitement_series
        speeds = [0.0] * 30 + [70.0] * 30
        offs = [1.5 + 3 * i for i in range(20)]
        a = gps_excitement_series(_gps_track(speeds, t0=0.0), offs)
        b = gps_excitement_series(_gps_track(speeds, t0=1.79e9), offs)
        assert a == b
        assert a[0] == 0.0 and a[-1] > 0


# ── clip_scan helpers ────────────────────────────────────────────────────────
# clip_scan.py is a script: with an unknown phase and no footage it defines
# everything and exits, which is enough to reach its helpers.

@pytest.fixture(scope="module")
def clip_scan(tmp_path_factory):
    pytest.importorskip("torch")
    pytest.importorskip("open_clip")
    import importlib.util
    wd = tmp_path_factory.mktemp("clip_scan")
    (wd / "config.ini").write_text(
        "[clip_prompts]\npositive = road\nnegative = blur\n"
        "[scene_selection]\ngps_weight = 0\n")
    saved = dict(os.environ)
    os.environ.update({"WORK_DIR": str(wd), "AUTO_DIR": str(wd / "_autoframe"),
                       "CAMERAS": "", "CLIP_SCAN_PHASE": "none",
                       "CLIP_SCAN_CLIP_DUR_SEC": "8", "HF_HOME": str(wd / "hf")})
    try:
        src = Path(__file__).resolve().parent.parent / "src" / "clip_scan.py"
        spec = importlib.util.spec_from_file_location("clip_scan_under_test", src)
        mod = importlib.util.module_from_spec(spec)
        with pytest.raises(SystemExit):
            spec.loader.exec_module(mod)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return mod


class TestClipScan:
    RAW = [0.10, 0.12, 0.11, 0.09, 0.13, 0.12, 0.08, 0.10, 0.14, 0.11, 0.10, 0.12, 0.09]
    TS = [1.5 + 3 * i for i in range(13)]

    @staticmethod
    def _peaks_before(scores, gap, floor):
        """Peak picking as it was before GPS ranking was split from CLIP."""
        peaks = []
        for i in range(1, len(scores) - 1):
            if scores[i] < floor or scores[i] < scores[i-1] or scores[i] < scores[i+1]:
                continue
            if peaks and i - peaks[-1] < gap:
                if scores[i] > scores[peaks[-1]]:
                    peaks[-1] = i
            else:
                peaks.append(i)
        return peaks

    def test_peaks_without_gps_unchanged(self, clip_scan, monkeypatch):
        import random
        rnd = random.Random(7)
        moving = {"src": _gps_entry([60.0] * 700)}
        for weight, idx in ((0.0, moving), (0.5, {})):   # weight off / no track
            monkeypatch.setattr(clip_scan, "GPS_PEAK_WEIGHT", weight)
            monkeypatch.setattr(clip_scan, "_gps_idx", idx)
            for _ in range(50):
                raw = [rnd.uniform(-0.05, 0.2) for _ in range(200)]
                ts = [1.5 + 3 * i for i in range(200)]
                smoothed, ranking, peaks = clip_scan._pick_peaks("src", raw, ts, 4)
                assert smoothed == clip_scan._smooth(raw, clip_scan.SMOOTH_WIN) == ranking
                assert peaks == self._peaks_before(smoothed, 4, clip_scan.SCORE_FLOOR)

    def test_gps_moves_peak_but_scores_stay_raw(self, clip_scan, monkeypatch):
        monkeypatch.setattr(clip_scan, "GPS_PEAK_WEIGHT", 0.5)
        monkeypatch.setattr(clip_scan, "_gps_idx",
                            {"src": _gps_entry([0.0] * 9 + [60.0] * 9 + [0.0] * 25)})
        smoothed, _, peaks = clip_scan._pick_peaks("src", self.RAW, self.TS, 20)
        assert 9 <= self.TS[peaks[0]] <= 18            # the ridden part wins
        assert smoothed == clip_scan._smooth(self.RAW, clip_scan.SMOOTH_WIN)

    def test_floor_applies_to_raw_clip_with_gps(self, clip_scan, monkeypatch):
        monkeypatch.setattr(clip_scan, "GPS_PEAK_WEIGHT", 0.5)
        monkeypatch.setattr(clip_scan, "_gps_idx", {"src": _gps_entry([60.0] * 45)})
        monkeypatch.setattr(clip_scan, "SCORE_FLOOR", 0.5)
        # Nothing above the floor: only the best frame, not every GPS peak.
        assert len(clip_scan._pick_peaks("src", self.RAW, self.TS, 1)[2]) == 1

    @pytest.mark.parametrize("raw", [[0.05], [0.03, 0.06], [0.05, 0.06, 0.07], [0.9, 0.5, 0.1],
                                     [-0.3, -0.1, -0.2, -0.4]])
    def test_scored_file_always_gets_a_peak(self, clip_scan, raw):
        smoothed, ranking, peaks = clip_scan._pick_peaks("src", raw, self.TS[:len(raw)], 1)
        assert peaks == [ranking.index(max(ranking))]
        assert clip_scan._pick_peaks("src", [], [], 1)[2] == []

    def test_flat_clip_scores_leave_ranking_to_gps(self, clip_scan, monkeypatch):
        monkeypatch.setattr(clip_scan, "GPS_PEAK_WEIGHT", 0.5)
        monkeypatch.setattr(clip_scan, "_gps_idx", {"src": _gps_entry([0.0] * 45)})
        _, ranking, _ = clip_scan._pick_peaks("src", [0.1, 0.10005] * 6, self.TS[:12], 1)
        assert ranking == pytest.approx([0.5] * 12)

    def test_frame_timestamps_are_interval_midpoints(self):
        from media_probe import sampled_frame_ts
        assert [sampled_frame_ts(i, 3.0, 60.0) for i in range(3)] == [1.5, 4.5, 7.5]
        assert sampled_frame_ts(8, 3.0, 25.0) == 25.0

    def test_clip_window_stays_inside_file(self, clip_scan):
        start = clip_scan._clip_window_start          # clip duration 8 s
        assert start(30.0, 60.0) == 26.0
        assert start(1.5, 60.0) == 0.0
        assert start(58.5, 60.0) == 52.0
        assert start(3.0, 5.0) == 0.0                 # file shorter than the clip
        assert start(58.5, 0.0) == 54.5               # probe failed: no upper bound

    def test_old_peaks_without_clip_start_keep_old_offset(self, clip_scan):
        assert clip_scan._peak_clip_start({"ts": 58.5}) == 54.5
        assert clip_scan._peak_clip_start({"ts": 1.0}) == 0.0
        assert clip_scan._peak_clip_start({"ts": 58.5, "clip_start": 52.0}) == 52.0

    def test_insta360_scan_uses_midpoints(self, tmp_path, monkeypatch):
        import insta360_scan
        import bike_view
        monkeypatch.setattr(insta360_scan, "_panoramas", lambda *a: iter([np.zeros((512, 1024, 3), np.uint8)] * 11))
        monkeypatch.setattr(bike_view, "sensors", lambda p: None)
        mount = {"axes": np.eye(3), "outline": None, "usual": None, "views": {"rear": bike_view.PLAIN["rear"]}}
        found = insta360_scan.scan_lrv(
            tmp_path / "a.insv", tmp_path / "raw" / "a.json", {}, 2.0, mount,
            "ffmpeg", lambda items: [[ts, view, 0.1] for _, ts, view in items], 29.97)
        assert [r[0] for r in found["rows"]] == [1.001, 3.003]


# ── music_driven.assemble(): per-beat energy and manual includes ─────────────

def _music(n=120, beat=0.5, chorus=(60, 90)):
    e = [1.0 if chorus[0] <= i < chorus[1] else 0.0 for i in range(n)]
    return {"duration": n * beat, "tempo": 60 / beat,
            "beat_times": [i * beat for i in range(n)], "downbeat_times": [],
            "section_energy": list(e), "segments": []}


class _Project:
    """Minimal analysed project; no ffmpeg, no footage."""
    def __init__(self, root, monkeypatch, n=130, music=None, config=""):
        import music_driven
        self.md, self.root, self.mp = music_driven, root, monkeypatch
        monkeypatch.setattr("edit_plan._ROUNDS", 100)
        self.auto = root / "_autoframe"
        (self.auto / "autocut").mkdir(parents=True)
        (root / "config.ini").write_text(config or "[music_driven]\ndedup_similarity = 0\n")
        self.rows = {f"S{i % 10}-clip-{i:03d}": {"score": 0.5 - i * 0.001,
                                                "avg_brightness": 120, "offset_sec": i * 40}
                     for i in range(n)}
        self.durs = {s: 10.0 for s in self.rows}
        self.motion = {s: 20.0 for s in self.rows}
        self.no_file = set()
        self.frames = {}
        self.times, self.cams = {}, {}      # per source: start epoch, camera
        monkeypatch.setattr("gps_index.recording_times", lambda *a, **k: dict(self.times))
        music = music or _music()
        monkeypatch.setattr(music_driven, "analyze_music", lambda _p: music)
        monkeypatch.setattr(music_driven, "_probe_clip_duration",
                            lambda p, _f: self.durs[p.stem] if p.exists() else 0.0)

    def run(self, overrides=None, dry_run=True):
        import json
        from media_probe import motion_cache_fingerprint
        cols = ["scene", "score", "avg_brightness", "offset_sec"]
        lines = [",".join(cols)] + [
            ",".join([s] + [str(r[c]) for c in cols[1:]]) for s, r in self.rows.items()]
        (self.auto / "scene_scores.csv").write_text("\n".join(lines) + "\n")
        (self.auto / "manual_overrides.json").write_text(json.dumps(overrides or {}))
        cache = {}
        for s in self.rows:
            f = self.auto / "autocut" / f"{s}.mp4"
            if s in self.no_file:
                continue
            f.write_bytes(b"x")
            mt, sz = motion_cache_fingerprint(f)
            cache[s] = {"mtime": mt, "size": sz, "dur": self.durs[s], "peak": 3.0,
                        "lvl": self.motion[s]}
        (self.auto / "motion_cache.json").write_text(json.dumps(cache))
        (self.auto / "frame_scores.json").write_text(json.dumps({"key": "k", "clips": {
            s: {"mtime": cache[s]["mtime"], "size": cache[s]["size"], "dur": self.durs[s], **v}
            for s, v in self.frames.items()}}))
        for src in self.times:
            (self.root / f"{src}.mp4").write_bytes(b"x")
        if self.cams:
            (self.auto / "camera_sources.csv").write_text("source,camera\n" + "".join(
                f"{s},{c}\n" for s, c in self.cams.items()))
        (self.auto / "duration_cache.json").write_text(
            json.dumps({f"{s}.mp4": d for s, d in self.durs.items()}))
        if dry_run:
            out = self.md.assemble(self.root, Path("song.mp3"), dry_run=True)
            return json.loads(out.read_text())["sequence"]
        got = {}
        self.mp.setattr(self.md, "render", lambda edit, *a, **k: got.update(edit=edit))
        self.md.assemble(self.root, Path("song.mp3"), output=self.root / "o.mp4")
        return got["edit"]


def _check_film(seq, music_ss=0.0, min_shot=3.0):
    """Rules every film keeps: shot length, no repeats, contiguous slots."""
    scenes = [s["scene"] for s in seq if s.get("type") != "photo"]
    assert len(set(scenes)) == len(scenes)
    assert min(s["duration"] for s in seq) >= min_shot - 0.02
    for a, b in zip(seq, seq[1:]):
        assert b["music_start"] == pytest.approx(a["music_start"] + a["duration"], abs=0.03)


class TestManualInclude:
    X = "S9-clip-129"      # lowest score of 130

    @pytest.fixture(params=[True, False], ids=["dry-run", "render"])
    def dry(self, request):
        return request.param

    def _check(self, p, dry):
        assert self.X not in {s["scene"] for s in p.run({}, dry)}
        assert self.X in {s["scene"] for s in p.run({self.X: "include"}, dry)}

    def test_lowest_quality(self, tmp_path, monkeypatch, dry):
        self._check(_Project(tmp_path, monkeypatch), dry)

    def test_dark_means_below_25(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch, n=60)
        for i, r in enumerate(p.rows.values()):
            r["avg_brightness"] = 26 if i % 2 else 24
        p.run(dry_run=dry)
        assert {int(s["scene"][-3:]) % 2 for s in p.run(dry_run=dry)} == {1}

    @pytest.mark.parametrize("dry", [True, False])
    def test_brightness(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch)
        p.rows[self.X].update(score=0.9, avg_brightness=5)
        self._check(p, dry)

    def test_negative_score(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch)
        p.rows[self.X]["score"] = -0.2
        self._check(p, dry)

    def test_dedup(self, tmp_path, monkeypatch, dry):
        np = pytest.importorskip("numpy")
        p = _Project(tmp_path, monkeypatch,
                     config="[music_driven]\ndedup_similarity = 0.9\n")
        # Identical to the best clip of its source, which outranks it.
        p.rows["S9-clip-009"]["score"] = 0.95
        p.rows[self.X]["score"] = 0.9
        names = list(p.rows)
        emb = np.eye(len(names), dtype=np.float32)
        emb[names.index(self.X)] = emb[names.index("S9-clip-009")]
        p.auto.mkdir(exist_ok=True)
        np.savez(str(p.auto / "scene_embeddings.npz"), names=np.array(names), embeddings=emb)
        self._check(p, dry)

    def test_motion_filter(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch)
        p.rows[self.X]["score"] = 0.9
        p.motion[self.X] = 0.1
        self._check(p, dry)

    def test_min_clip_score(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch, config=(
            "[music_driven]\ndedup_similarity = 0\nmin_clip_score = 0.45\n"))
        self._check(p, dry)

    def test_sync_ban_spares_include_but_direct_ban_wins(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch)
        p.times = {f"S{i}": 1000.0 for i in range(10)}
        other = "S0-clip-000"
        p.rows[self.X].update(score=0.9, offset_sec=p.rows[other]["offset_sec"])
        assert self.X not in {s["scene"] for s in p.run({other: "ban"}, dry)}
        got = {s["scene"] for s in p.run({other: "ban", self.X: "include"}, dry)}
        assert self.X in got and other not in got
        assert self.X not in {s["scene"] for s in p.run({self.X: "ban"}, dry)}

    def test_unusable_includes_are_logged(self, tmp_path, monkeypatch, dry, capsys):
        p = _Project(tmp_path, monkeypatch)
        p.no_file.add("S1-clip-001")
        p.durs["S2-clip-002"] = 0.2
        p.run({"S1-clip-001": "include", "S2-clip-002": "include",
               "gone-clip-001": "include"}, dry)
        out = capsys.readouterr().out
        assert "S1-clip-001 — clip file missing" in out
        assert "S2-clip-002 — shorter than the shortest shot" in out
        assert "gone-clip-001 — no usable entry" in out


    def test_more_includes_than_slots(self, tmp_path, monkeypatch, dry, capsys):
        p = _Project(tmp_path, monkeypatch)
        seq = p.run({s: "include" for s in list(p.rows)[:40]}, dry)
        assert {s["scene"] for s in seq} <= set(list(p.rows)[:40])
        assert capsys.readouterr().out.count("more includes than slots") == 40 - len(seq)

    def test_short_include_gets_a_place_of_its_own(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch)
        p.durs[self.X] = 3.6
        got = {s["scene"]: s for s in p.run({self.X: "include"}, dry)}
        assert 3.0 <= got[self.X]["duration"] <= 3.6


# ── gps_index.json: incremental index ────────────────────────────────────────

class TestGpsIndexCache:
    @pytest.fixture
    def proj(self, tmp_path, monkeypatch):
        import gps_index
        (tmp_path / "cam").mkdir()
        self.root, self.reads, self.result = tmp_path, [], {}
        def fake(path, exiftool="exiftool"):
            self.reads.append(path.stem)
            res = self.result.get(path.stem, [])
            if isinstance(res, Exception):
                raise res
            return res
        monkeypatch.setattr(gps_index, "extract_gps_track", fake)
        return self

    def add(self, name, content=b"x"):
        (self.root / "cam" / f"{name}.mp4").write_bytes(content)

    def build(self):
        from gps_index import build_gps_index
        self.reads.clear()
        self.lines = []
        return build_gps_index(self.root, log=self.lines.append)

    def test_only_new_and_changed_files_are_read(self, proj):
        proj.result["a"] = _gps_track([50.0] * 3)
        proj.add("a"); proj.add("b")
        assert set(proj.build()) == {"a"}
        assert proj.reads == ["a", "b"]
        assert set(proj.build()) == {"a"} and proj.reads == []     # "no GPS" remembered
        proj.add("c"); proj.add("b", b"longer")
        proj.result["b"] = _gps_track([50.0] * 3, t0=2e6)
        assert set(proj.build()) == {"a", "b"}
        assert proj.reads == ["b", "c"]
        assert any("[2/2] c.mp4" in l for l in proj.lines)

    def test_deleted_files_leave_the_index(self, proj):
        proj.result.update(a=_gps_track([50.0]), b=_gps_track([50.0], t0=2e6))
        proj.add("a"); proj.add("b"); proj.build()
        (proj.root / "cam" / "a.mp4").unlink()
        assert set(proj.build()) == {"b"} and proj.reads == []

    @pytest.mark.parametrize("failure", [None, FileNotFoundError()])
    def test_failed_read_is_retried(self, proj, failure):
        proj.result["a"] = failure
        proj.add("a")
        assert proj.build() == {}
        assert any("retry" in l for l in proj.lines)
        proj.result["a"] = _gps_track([50.0])
        assert set(proj.build()) == {"a"} and proj.reads == ["a"]

    def test_old_format_keeps_tracks_and_checks_the_rest_once(self, proj):
        import json
        old = _gps_track([50.0] * 3)
        (proj.root / "_autoframe").mkdir()
        (proj.root / "_autoframe" / "gps_index.json").write_text(
            json.dumps({"a": old, "gone": old}))
        proj.add("a"); proj.add("b")
        expected = {"a": {"start": old[0]["ts"], "track": old}}
        assert proj.build() == expected and proj.reads == ["b"]
        assert proj.build() == expected and proj.reads == []

    @pytest.mark.parametrize("effect,expected", [
        ({"returncode": 1, "stdout": ""}, None),
        ({"returncode": 0, "stdout": ""}, []),
        ("timeout", None),
    ])
    def test_exiftool_failure_is_not_missing_gps(self, monkeypatch, effect, expected):
        import subprocess
        import gps_index
        def run(cmd, **_):
            if effect == "timeout":
                raise subprocess.TimeoutExpired(cmd, 180)
            return type("R", (), effect)()
        monkeypatch.setattr(gps_index.subprocess, "run", run)
        assert gps_index.extract_gps_track(Path("a.mp4")) == expected


# ── Film length vs music length ──────────────────────────────────────────────

class TestFilmLength:
    CARD, LEN = 3.0, 90.0

    @pytest.mark.parametrize("photos", [0, 3])
    @pytest.mark.parametrize("first_beat", [0.0, 9.0])
    def test_film_ends_with_the_music(self, tmp_path, monkeypatch, photos, first_beat):
        import json
        music = _music(n=int((self.LEN - first_beat) / 0.5))
        music["duration"] = self.LEN
        music["beat_times"] = [first_beat + t for t in music["beat_times"]]
        music["segments"] = [{"start": 0.0, "end": self.LEN, "energy": 0.5}]
        p = _Project(tmp_path, monkeypatch, music=music, config=(
            "[music_driven]\ndedup_similarity = 0\nbeats_auto = true\nbeats_fast = 1\n"   # old keys
            f"[intro_outro]\nduration = {self.CARD}\n"))
        paths = [tmp_path / f"p{i}.jpg" for i in range(photos)]
        for f in paths:
            f.write_bytes(b"x")
        (p.auto / "photo_selection.json").write_text(
            json.dumps({"photos": [str(f) for f in paths]}))
        seq = p.run()
        music_ss = json.loads((p.auto / "preview_sequence.json").read_text())["music_ss"]
        assert sum(s.get("type") == "photo" for s in seq) == photos
        film = 2 * self.CARD + sum(s["duration"] for s in seq)
        rounding = 0.005 * len(seq) + 0.01
        assert film <= self.LEN - music_ss + rounding
        assert film >= self.LEN - music_ss - rounding
        _check_film(seq)


# ── Traditional scenes: offset_sec from Scenes.csv ───────────────────────────

class TestSceneOffsets:
    HEAD = "Scene Number,Start Time (seconds),End Time (seconds),Length (seconds)\n"

    def test_offsets_written_before_gps_and_other_rows_kept(self, tmp_path):
        import csv
        from gps_index import annotate_scores_csv
        from pipeline import _read_scene_times, _write_scene_offsets
        (tmp_path / "a-Scenes.csv").write_text(self.HEAD + "1,0.0,10.0,10.0\n2,10.0,25.5,15.5\n")
        # scenedetect may put a timecode list above the header
        (tmp_path / "b-Scenes.csv").write_text(
            "Timecode List:,00:00:05.000\n" + self.HEAD + "1,0.0,5.0,5.0\n2,5.0,9.0,4.0\n")
        times = _read_scene_times(tmp_path)
        assert times["a-scene-002"] == (10.0, 15.5) and times["b-scene-002"] == (5.0, 4.0)

        scores = tmp_path / "scene_scores.csv"
        scores.write_text("scene,score,offset_sec\na-scene-001,0.1,\na-scene-002,0.2,\n"
                          "b-scene-002,0.3,\nx-photo-001,1.0,0.0\nv-clip-001,0.4,77.0\n")
        _write_scene_offsets(scores, times)
        _write_scene_offsets(scores, times)                      # idempotent
        _write_scene_offsets(tmp_path / "absent.csv", times)
        rows = {r["scene"]: r for r in csv.DictReader(scores.open())}
        assert {s: float(r["offset_sec"]) for s, r in rows.items()} == {
            "a-scene-001": 0.0, "a-scene-002": 10.0, "b-scene-002": 5.0,
            "x-photo-001": 0.0, "v-clip-001": 77.0}

        annotate_scores_csv(scores, tmp_path, {
            "a": {"start": 1_000_000.0, "track": _gps_track([10.0] * 10 + [80.0] * 20)}})
        rows = {r["scene"]: r for r in csv.DictReader(scores.open())}
        assert float(rows["a-scene-002"]["gps_speed_max"]) == 80.0

    def test_column_added_when_missing(self, tmp_path):
        import csv
        from pipeline import _write_scene_offsets
        scores = tmp_path / "scene_scores.csv"
        scores.write_text("scene,score\na-scene-002,0.2\n")
        _write_scene_offsets(scores, {"a-scene-002": (10.0, 5.0)})
        assert float(next(csv.DictReader(scores.open()))["offset_sec"]) == 10.0


class TestOverridesEndpoint:
    def test_put_updates_params_and_file(self, tmp_path, monkeypatch):
        import asyncio
        import json
        from webapp.routers import jobs as rj
        saved = []
        job = type("J", (), {"params": {}, "auto_dir": lambda s: tmp_path / "_autoframe",
                             "save": lambda s: saved.append(dict(s.params))})()
        monkeypatch.setitem(rj.jobs, "t", job)
        asyncio.run(rj.put_overrides("t", {"a": "include"}))
        assert job.params["manual_overrides"] == {"a": "include"} and saved
        assert json.loads((tmp_path / "_autoframe" / "manual_overrides.json").read_text()) == {
            "a": "include"}


# ── Recording start on the GPS time axis ─────────────────────────────────────

class TestRecordingStarts:
    CLOCK = 5_000_000.0     # camera clock error

    def run(self, **files):
        """files: name=(created, seconds to the first fix, duration)"""
        from gps_index import recording_starts
        self.lines = []
        return recording_starts({
            f"cam/{n}.mp4": {"track": _gps_track([50.0], t0=(c or 0) + self.CLOCK + late),
                             "created": c, "duration": dur}
            for n, (c, late, dur) in files.items()}, log=self.lines.append)

    def test_constant_clock_error_and_late_fix(self):
        starts = self.run(a=(0, 0, 600), b=(1000, 300, 600), c=(2000, 5, 600), d=(3000, 0, 600))
        assert starts == {f"cam/{n}.mp4": self.CLOCK + c
                          for n, c in dict(a=0, b=1000, c=2000, d=3000).items()}
        assert len(self.lines) == 1 and "b.mp4 corrected by 300s" in self.lines[0]

    def test_repeated_track_stays_in_the_earliest_recording(self):
        # The Toskania 22.07 case: the copies outnumber the original.
        starts = self.run(d=(3000, -3000, 1800), b=(1000, -1000, 1800),
                          a=(0, 0, 1800), c=(2000, -2000, 1800))
        assert starts == {"cam/a.mp4": self.CLOCK}
        assert sum("same track as a.mp4" in l for l in self.lines) == 3

    @pytest.mark.parametrize("late,why", [(-61, "before the recording"), (601, "only 600s long")])
    def test_impossible_offset_is_skipped(self, late, why):
        starts = self.run(a=(0, 0, 600), b=(1000, late, 600), c=(2000, 0, 600))
        assert set(starts) == {"cam/a.mp4", "cam/c.mp4"}
        assert len(self.lines) == 1 and "b.mp4 skipped" in self.lines[0] and why in self.lines[0]

    @pytest.mark.parametrize("late", [-60, 600])
    def test_range_limits_are_inclusive(self, late):
        assert "cam/b.mp4" in self.run(a=(0, 0, 600), b=(1000, late, 600), c=(2000, 0, 600))

    def test_single_file_and_missing_creation_time_use_the_first_fix(self):
        assert self.run(a=(0, 90, 600)) == {"cam/a.mp4": self.CLOCK + 90}
        starts = self.run(a=(0, 0, 600), b=(1000, 0, 600), x=(None, 7, 600))
        assert starts["cam/x.mp4"] == self.CLOCK + 7 and self.lines == []

    def test_each_directory_is_one_camera(self):
        from gps_index import recording_starts
        files = {rel: {"track": _gps_track([50.0], t0=t0), "created": 0.0 + i, "duration": 60}
                 for i, (rel, t0) in enumerate({"root.mp4": 10.0, "front/a.mp4": 1e6,
                                                "back/a.mp4": 5e8}.items())}
        assert recording_starts(files, log=lambda _: None) == {
            "root.mp4": 10.0, "front/a.mp4": 1e6, "back/a.mp4": 5e8}

    def test_frames_before_a_late_fix_get_zero(self):
        from gps_index import gps_excitement_series
        track = _gps_track([50.0] * 100, t0=300.0)
        exc = gps_excitement_series(track, [0.0, 299.0, 350.0], start=0.0)
        assert exc[:2] == [0.0, 0.0] and exc[2] > 0

    @pytest.mark.parametrize("index", [{}, {"b": {"start": 0.0, "track": _gps_track([50.0], t0=0.0)}}])
    def test_skipped_file_leaves_no_old_values(self, tmp_path, index):
        import csv
        from gps_index import GPS_COLS, annotate_scores_csv
        scores = tmp_path / "s.csv"
        scores.write_text("scene,score,offset_sec," + ",".join(GPS_COLS)
                          + "\na-clip-001,0.1,0,1,2,3,4,5\nb-clip-001,0.1,0,1,2,3,4,5\n")
        annotate_scores_csv(scores, tmp_path, index)
        rows = list(csv.DictReader(scores.open()))
        assert [rows[0][c] for c in GPS_COLS] == [""] * 5
        assert rows[1]["gps_speed_max"] == ("50.0" if index else "")


# ── Bans, includes and the timeline across a rescan ──────────────────────────

class TestMoveMarks:
    def move(self, marks, old, new):
        from scene_marks import move_marks
        moved, self.lines = move_marks(marks, old, new)
        return moved

    def test_unchanged_and_shifted(self):
        old = {"v-clip-001": (10.0, 6.0), "v-clip-002": (50.0, 6.0), "w-clip-002": (52.0, 6.0)}
        new = {"v-clip-001": (10.0, 6.0), "v-clip-002": (30.0, 6.0), "v-clip-003": (52.0, 6.0),
               "w-clip-002": (52.0, 6.0)}
        assert self.move({"v-clip-001": "ban", "v-clip-002": "include", "w-clip-002": "ban-new"},
                         old, new) == {
            "v-clip-001": "ban", "v-clip-003": "include", "w-clip-002": "ban-new"}
        assert "v-clip-002 -> v-clip-003 (v at 0:50.0)" in self.lines[0]
        assert self.lines[-1] == "  Bans and includes: 2 unchanged, 1 moved, 0 removed"

    def test_no_match_other_file_or_unknown_position(self):
        old = {"v-clip-001": (70.0, 6.0), "v-clip-002": (None, 6.0)}
        new = {"v-clip-001": (73.5, 6.0), "v-clip-002": (200.0, 6.0), "w-clip-001": (70.0, 6.0)}
        marks = {"v-clip-001": "ban", "v-clip-002": "ban", "v-clip-009": "include"}
        assert self.move(marks, old, new) == {}
        assert "ban removed: v-clip-001 (v at 1:10.0)" in self.lines[0]
        assert "unknown position" in self.lines[1] and "unknown position" in self.lines[2]
        assert self.lines[-1].endswith("0 unchanged, 0 moved, 3 removed")

    def test_half_of_the_shorter_scene_is_enough(self):
        old = {"v-clip-001": (10.0, 6.0)}
        assert self.move({"v-clip-001": "ban"}, old, {"v-scene-004": (13.0, 40.0)}) == {
            "v-scene-004": "ban"}
        assert self.move({"v-clip-001": "ban"}, old, {"v-scene-004": (13.1, 40.0)}) == {}

    def test_largest_overlap_wins(self):
        assert self.move({"v-scene-001": "ban"}, {"v-scene-001": (0.0, 30.0)},
                         {"v-clip-001": (26.0, 6.0), "v-clip-002": (12.0, 6.0)}) == {
            "v-clip-002": "ban"}

    @pytest.mark.parametrize("order", [1, -1])
    @pytest.mark.parametrize("ban", ["ban", "ban-new", "exclude"])
    def test_ban_wins_over_include(self, order, ban):
        old = {"v-clip-001": (10.0, 6.0), "v-clip-002": (15.0, 6.0)}
        marks = dict([("v-clip-001", ban), ("v-clip-002", "include")][::order])
        assert self.move(marks, old, {"v-clip-001": (12.0, 6.0)}) == {"v-clip-001": ban}
        assert any("include dropped: v-clip-002" in l for l in self.lines)
        assert self.lines[-1].endswith("1 unchanged, 0 moved, 1 removed")

    def test_new_clip_length_keeps_every_mark(self):
        peaks = [2.0, 32.0, 62.0, 92.0, 117.0]
        def cut(length):
            return {f"v-clip-{i:03d}": (max(0.0, min(p - length / 2, 120.0 - length)), length)
                    for i, p in enumerate(peaks, 1)}
        marks = {s: "ban" for s in cut(6)}
        for a, b in ((6, 60), (60, 6), (6, 15), (90, 3), (6, 7)):
            assert self.move(marks, cut(a), cut(b)) == marks, (a, b)

    def test_photos_stay_by_name(self):
        assert self.move({"IMG_1-photo-001": "ban"}, {}, {"v-clip-001": (0.0, 6.0)}) == {
            "IMG_1-photo-001": "ban"}


class TestMarksAcrossRuns:
    @pytest.fixture
    def job(self, tmp_path, monkeypatch):
        import asyncio
        from webapp import state
        monkeypatch.setattr(state, "JOBS_DIR", tmp_path / "jobs")
        (tmp_path / "jobs").mkdir()
        monkeypatch.setattr(state, "job_semaphore", asyncio.Semaphore(1))
        self.auto = tmp_path / "proj" / "_autoframe"
        (self.auto / "csv").mkdir(parents=True)
        self.job = state.Job("t", {"work_dir": str(tmp_path / "proj"),
                                   "manual_overrides": {"v-clip-002": "ban"}})
        self.pool({"v-clip-001": 10.0, "v-clip-002": 50.0})
        self.state, self.monkeypatch = state, monkeypatch
        return self.job

    def pool(self, starts, length=6.0):
        import json
        (self.auto / "scene_scores.csv").write_text("scene,score,offset_sec\n" + "".join(
            f"{s},0.1,{t}\n" for s, t in starts.items()))
        (self.auto / "duration_cache.json").write_text(
            json.dumps({f"{s}.mp4": length for s in starts}))

    def run(self, rebuild, analyze_only=True):
        import asyncio
        async def pipeline_run(*_, **__):
            rebuild()
            yield "scanning"
        self.monkeypatch.setattr(self.state.pipeline, "run", pipeline_run)
        try:
            asyncio.run(self.state._run_job(self.job, analyze_only=analyze_only))
        except asyncio.CancelledError:
            pass

    SHIFTED = {"v-clip-001": 10.0, "v-clip-002": 30.0, "v-clip-003": 50.0}

    def slots(self, *scenes):
        import json
        self.job.params["manual_timeline"] = [{"scene": s} for s in scenes] + [
            {"type": "photo", "scene": "photo_3"}]
        (self.auto / "preview_sequence.json").write_text(
            json.dumps({"sequence": self.job.params["manual_timeline"]}))

    def test_marks_move_and_ban_made_meanwhile_is_kept(self, job):
        import json
        def rebuild():
            self.pool(self.SHIFTED)
            job.params["manual_overrides"] = {"v-clip-002": "ban", "v-clip-001": "ban-new"}
        self.run(rebuild)
        assert job.status == "done" and job.marks_at
        assert job.params["manual_overrides"] == {"v-clip-003": "ban", "v-clip-001": "ban-new"}
        assert json.loads((self.auto / "manual_overrides.json").read_text()) == \
            job.params["manual_overrides"]
        saved = json.loads((self.state.JOBS_DIR / "t.json").read_text())
        assert saved["params"] == job.params and saved["marks_at"] == job.marks_at
        assert not (self.auto / "scene_positions.json").exists()

    @pytest.mark.parametrize("code, why", [(0, ""), (0, "boom"), (1, "boom")])
    def test_a_360_scan_by_hand_ends_with_what_is_missing(self, job, code, why):
        import asyncio, re
        import webapp.routers.jobs as routes
        job.status = "done"
        work = Path(job.params["work_dir"])
        (work / "360").mkdir()
        (self.auto / "insta360").mkdir()
        script = work / "insta360_scan.py"
        script.write_text(f"import json, os, sys\nopen({str(self.auto / 'insta360' / 'last_scan.json')!r}, 'w').write("
                          f"json.dumps({{'pid': os.getpid(), 'recordings': {{'a': '', 'b': {why!r}}}}}))\nsys.exit({code})\n")
        self.monkeypatch.setattr(routes, "SCRIPT_DIR", work)
        self.monkeypatch.setattr(self.state, "insta360_sdk_path", lambda: "sdk")
        self.monkeypatch.setitem(routes.jobs, "t", job)

        async def scan():
            await routes.insta360_scan("t")
            while job._i360_running:
                await asyncio.sleep(0.02)
        asyncio.run(scan())
        end = list(job.log)[list(job.log).index(f"— 360 scan finished (exit {code}) —") + 1:]
        assert bool(end) == bool(why)
        if why:
            assert "1 of 2 recording(s)" in end[0] and end[1].split() == ["b:", "boom"] and "Run Analyze again" in end[2]
            assert not re.search(r"\[\s*\d+\s*/\s*\d+\s*\]", "".join(end))       # state.py takes that for progress

    @pytest.mark.parametrize("cancel", [False, True])
    def test_failed_run_keeps_positions_for_the_next_one(self, job, cancel):
        import asyncio
        def crash():
            (self.auto / "scene_scores.csv").unlink()
            (self.auto / "duration_cache.json").unlink()
            raise asyncio.CancelledError() if cancel else RuntimeError("scan failed")
        self.run(crash)
        assert job.status == ("killed" if cancel else "failed") and job.marks_at is None
        assert job.params["manual_overrides"] == {"v-clip-002": "ban"}
        self.run(lambda: self.pool(self.SHIFTED))
        assert job.params["manual_overrides"] == {"v-clip-003": "ban"}

    def test_timeline_cleared_when_one_of_its_scenes_moved(self, job):
        self.slots("v-clip-001", "v-clip-002")
        self.run(lambda: self.pool(self.SHIFTED))
        assert job.params["manual_timeline"] is None
        assert not (self.auto / "preview_sequence.json").exists()
        assert any("Build Timeline" in l for l in job.log)

    def test_timeline_kept_when_its_scenes_stayed(self, job):
        self.slots("v-clip-001")
        before = job.params["manual_timeline"]
        self.run(lambda: self.pool(self.SHIFTED))
        assert job.params["manual_timeline"] == before
        assert (self.auto / "preview_sequence.json").exists()

    def test_new_clip_length_keeps_marks_but_clears_timeline(self, job):
        self.slots("v-clip-002")
        self.run(lambda: self.pool({"v-clip-001": 8.0, "v-clip-002": 48.0}, length=10.0))
        assert job.params["manual_overrides"] == {"v-clip-002": "ban"}
        assert job.params["manual_timeline"] is None

    def test_render_without_changes_does_not_reload_studio(self, job):
        self.run(lambda: None, analyze_only=False)
        assert job.status == "done" and job.marks_at is None

    def test_switch_to_clip_first_from_a_project_without_offsets(self, job):
        (self.auto / "scene_scores.csv").write_text("scene,score\nv-scene-002,0.1\n")
        (self.auto / "csv" / "v-Scenes.csv").write_text(
            TestSceneOffsets.HEAD + "1,0.0,45.0,45.0\n2,45.0,60.0,15.0\n")
        job.params["manual_overrides"] = {"v-scene-002": "include"}
        self.run(lambda: self.pool(self.SHIFTED))
        assert job.params["manual_overrides"] == {"v-clip-003": "include"}

    @pytest.mark.parametrize("path", ["rerun", "idle"])
    @pytest.mark.parametrize("marks", [
        {"manual_overrides": {"a": "ban"}, "manual_timeline": [{"scene": "a"}]},
        {"manual_overrides": {}, "manual_timeline": None},
        {},
    ])
    def test_analyze_endpoints_keep_marks(self, job, path, marks):
        import asyncio
        from webapp.routers import jobs as rj
        work_dir = self.auto.parent
        job.params, job.status = {"work_dir": str(work_dir), **marks}, "idle"
        self.monkeypatch.setattr(rj, "jobs", {"t": job})
        self.monkeypatch.setattr(rj, "JOBS_DIR", self.state.JOBS_DIR)
        self.monkeypatch.setattr(rj, "in_browse_root", lambda _: True)
        async def no_run(*_, **__):
            pass
        self.monkeypatch.setattr(rj, "_run_job", no_run)
        params = rj.JobParams(work_dir=str(work_dir))
        async def call():
            if path == "rerun":
                await rj.rerun_job("t", params)
            else:
                await rj.create_job(params, analyze_only=True, draft=False)
            await job._task
        asyncio.run(call())
        assert {k: v for k, v in job.params.items() if k.startswith("manual_")} == marks

    @pytest.mark.parametrize("exit_code", [0, 1])
    def test_360_scan_moves_marks_only_on_success(self, job, exit_code):
        import asyncio
        from webapp.routers import jobs as rj
        (self.auto.parent / "360").mkdir()
        sent, done, test = [], asyncio.Event(), self
        async def broadcast(msg):
            sent.append(msg)
            if msg["type"] == "i360_status":
                done.set()
        class Proc:
            returncode = None
            @property
            async def stdout(self):
                test.pool(test.SHIFTED)
                yield b"scanning\n"
            async def wait(self):
                self.returncode = exit_code
        async def spawn(*_, **__):
            return Proc()
        job.broadcast, job.status = broadcast, "done"
        self.monkeypatch.setattr(rj, "jobs", {"t": job})
        self.monkeypatch.setattr(self.state, "insta360_sdk_path", lambda: Path("/sdk"))
        self.monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        async def call():
            await rj.insta360_scan("t")
            assert (await rj.get_job("t"))["i360_running"]
            await done.wait()
        asyncio.run(call())
        assert sent[-1] == {"type": "i360_status", "running": False} and not job._i360_running
        moved = {"v-clip-003": "ban"} if exit_code == 0 else {"v-clip-002": "ban"}
        assert job.params["manual_overrides"] == moved
        assert bool(job.marks_at) == (exit_code == 0) == (
            not (self.auto / "scene_positions.json").exists())


# ── Scan parameters from footage and track length ────────────────────────────

class TestSuggestClipParams:
    @pytest.mark.parametrize("footage,music,want", [
        (8273, 321.4, (17, 3, 8)),
        (16000, 321.4, (33, 4, 10)),
        (16000, 0, (44, 4, 12)),          # no track → 240 s
        (300, 240, (10, 2, 8)),          # lower limits
        (40000, 200, (60, 4, 12)),       # upper limits
    ])
    def test_formula(self, footage, music, want):
        from webapp.routers.jobs import _clip_params
        got = _clip_params(footage, music)
        assert (got["min_gap"], got["interval"], got["clip_dur"]) == want

    def _suggest(self, tmp_path, monkeypatch, params, by_dir=None):
        import asyncio
        from webapp.routers import jobs as rj
        secs = {"a1.mp4": 1000, "a2.mp4": 2000, "b1.mp4": 2500, "c1.mp4": 9000,
                "out.mp4": 300, "song.mp3": 200}
        for rel in ("a/a1.mp4", "a/a2.mp4", "b/b1.mp4", "c/c1.mp4", "out.mp4", "song.mp3",
                    "_autoframe/x.mp4"):
            (tmp_path / rel).parent.mkdir(exist_ok=True)
            (tmp_path / rel).write_bytes(b"x")
        class Proc:
            def __init__(self, name):
                self.name = name
            async def communicate(self):
                return b'{"format":{"duration":"%d"}}' % secs[self.name], b""
        async def spawn(*cmd, **_):
            return Proc(Path(cmd[-1]).name)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        params = {"work_dir": str(tmp_path), **params}
        if by_dir is None:
            return asyncio.run(rj._suggest_clip_params(tmp_path, params))
        job = type("J", (), {"params": params})()
        monkeypatch.setattr(rj, "jobs", {"t": job})
        monkeypatch.setattr(rj, "in_browse_root", lambda p: True)
        return asyncio.run(rj.suggest_clip_params_by_dir(str(tmp_path), by_dir))

    def test_longest_camera_counts_and_no_trim_does_not(self, tmp_path, monkeypatch):
        got = self._suggest(tmp_path, monkeypatch, {
            "cameras": ["a", "b", "c"], "cam_no_trim": {"c": 1, "a": 0},
            "selected_track": str(tmp_path / "song.mp3")})
        assert got == {"total_sec": 3000, "min_gap": 10, "interval": 2, "clip_dur": 8}

    def test_without_configured_cameras_every_directory_is_one(self, tmp_path, monkeypatch):
        assert self._suggest(tmp_path, monkeypatch, {})["total_sec"] == 9000

    def test_form_cameras_win_over_saved_ones(self, tmp_path, monkeypatch):
        saved = {"cameras": ["a"], "cam_no_trim": {"b": 1},
                 "selected_track": str(tmp_path / "song.mp3")}
        assert self._suggest(tmp_path, monkeypatch, saved, "b,c")["min_gap"] == 30
        assert self._suggest(tmp_path, monkeypatch, saved, "")["total_sec"] == 3000


class TestLowPool:
    def _low(self, p):
        import json
        p.run()
        return json.loads((p.auto / "preview_sequence.json").read_text()).get("low_pool")

    def test_warns_below_two_clips_per_slot(self, tmp_path, monkeypatch, capsys):
        low = self._low(_Project(tmp_path, monkeypatch, n=20))
        assert low["clips"] == 20 and low["slots"] > 10
        assert "Lower Min gap" in capsys.readouterr().out

    def test_static_clips_are_no_choice(self, tmp_path, monkeypatch):
        p = _Project(tmp_path, monkeypatch, n=300)
        assert self._low(p) is None
        for s in list(p.rows)[20:]:
            p.motion[s] = 0.0
        assert self._low(p)["clips"] == 20

    def test_fewer_clips_than_slots_shorten_the_film(self, tmp_path, monkeypatch):
        seq = _Project(tmp_path, monkeypatch, n=6).run()
        assert len(seq) == 6
        _check_film(seq)


# ── The plan of the film ─────────────────────────────────────────────────────

def _clip(name, camera="helmet", time=None, q=0.5, dur=10.0, **kw):
    import numpy as np
    t = np.arange(0.75, dur, 1.5)
    return {"scene": name, "camera": camera, "source": name, "duration": dur, "time": time,
            "end": None if time is None else time + dur, "q_t": t, "q": np.full(len(t), float(q)),
            "emb": None, "static": False, "action_n": 0.5, "scenic_n": 0.5, "motion_n": 0.5,
            "gps_n": 0.0, "scenic_score": 0.2, "upright": False,
            "aes_t": np.full(len(t), kw.pop("aes", 5.0)), **kw}


class TestSchedule:
    BEATS = [i * 0.5 for i in range(241)]           # 120 s, bars of 2 s
    BARS = BEATS[::4]

    def plan(self, energy, beats=BEATS, end=120.0, min_shot=3.0, longest=(99.0,), turn=0):
        import edit_plan
        loud = edit_plan.Loudness(beats, [energy(t) for t in beats])
        return edit_plan.build_schedule(edit_plan.cut_points(beats, 0.0, end), loud,
                                        self.BARS, min_shot, longest, turn)

    def test_length_follows_the_music(self):
        slots = self.plan(lambda t: t // 40)            # calm, middle, loud
        by = {lv: [s["duration"] for s in slots if s["level"] == lv] for lv in ("calm", "mid", "loud")}
        mean = {k: sum(v) / len(v) for k, v in by.items()}
        assert 3.0 <= mean["loud"] <= 4.0 <= mean["mid"] <= 5.0 <= mean["calm"] <= 6.0

    @pytest.mark.parametrize("bpm", [60, 77, 128, 175])
    def test_minimum_and_beats_come_first(self, bpm):
        import random
        beats = [i * 60 / bpm for i in range(int(120 * bpm / 60))]
        rnd = random.Random(1)
        slots = self.plan(lambda t: rnd.random(), beats=beats, end=beats[-1])
        assert min(s["duration"] for s in slots) >= 3.0 - 1e-6
        assert slots[0]["start"] == 0.0 and slots[-1]["end"] == beats[-1]
        for a, b in zip(slots, slots[1:]):
            assert a["end"] == b["start"]
            assert min(abs(b["start"] - t) for t in beats) < 1e-6

    def test_end_between_beats_and_other_minimum(self):
        slots = self.plan(lambda t: 1.0, end=119.8, min_shot=4.0)
        assert slots[-1]["end"] == 119.8
        assert min(s["duration"] for s in slots) >= 4.0 - 1e-6

    def test_no_longer_than_most_clips(self):
        assert max(s["duration"] for s in self.plan(lambda t: 0.0, longest=(4.0,))) <= 4.0

    @pytest.mark.parametrize("turn", [0, 1])
    def test_every_camera_has_shots_as_long_as_its_clips(self, turn):
        slots = self.plan(lambda t: 0.0, longest=(12.0, 3.5), turn=turn)
        length = [[s["duration"] for s in slots[k::2]] for k in (turn, 1 - turn)]        # of the first, the second
        assert max(length[1]) <= 3.5 and np.mean(length[0]) >= 4
        assert min(map(min, length)) >= 3.0 and slots[-1]["end"] == 120.0


class TestClipQuality:
    def rate(self, clips, frames, phone=frozenset(), share=0.5):
        import edit_plan
        clips = [{"scene": s, "camera": c, "duration": 9.0, "score": 0.1, "aesthetic": float("nan")}
                 for s, c in clips]
        self.missing = edit_plan.rate_frames(clips, frames, phone, share)
        return {c["scene"]: c for c in clips}

    @staticmethod
    def frames(clip, aes, sharp=500.0):
        n = len(clip)
        return {"t": [0.75 + 1.5 * i for i in range(n)], "clip": clip, "aes": aes,
                "sharp": [sharp] * n}

    def test_best_window_and_worst_frame(self):
        import edit_plan
        good_part = _clip("a")
        good_part["q"][:] = [.1, .1, .1, .9, .9, .9, .1][:len(good_part["q"])]
        q, ss = edit_plan.best_window(good_part, 3.0, 0.4)
        assert q > 0.8 and 4.0 <= ss <= 6.5 and ss + 3.0 <= 10.0
        spike, even = _clip("b", q=0.3), _clip("c", q=0.55)
        spike["q"][3] = 1.0
        assert edit_plan.best_window(even, 6.0, 0.4)[0] > edit_plan.best_window(spike, 6.0, 0.4)[0]

    def test_cameras_are_scaled_apart(self):
        frames = {f"{cam}{i}": self.frames([base + i * 0.01] * 6, [4 + i * 0.1] * 6)
                  for cam, base in (("h", 0.5), ("b", 0.1)) for i in range(10)}
        got = self.rate([(s, s[0]) for s in frames], frames)
        assert self.missing == 0
        for i in range(10):
            assert got[f"h{i}"]["q"].mean() == pytest.approx(got[f"b{i}"]["q"].mean(), abs=0.02)
        assert got["h9"]["q"].mean() > got["h0"]["q"].mean() + 0.5

    def test_blur_costs_quality_and_phones_ignore_the_prompts(self):
        frames = {f"p{i}": self.frames([-0.5 if i % 2 else 0.5] * 6, [4 + i * 0.1] * 6) for i in range(10)}
        got = self.rate([(s, "phone") for s in frames], frames, {"phone"})
        means = [got[f"p{i}"]["q"].mean() for i in range(10)]
        assert means == sorted(means)
        frames = {f"h{i}": self.frames([0.1 + i * 0.01] * 6, [5.0] * 6) for i in range(20)}
        sharp = self.rate([(s, "h") for s in frames], frames)["h10"]["q"].mean()
        frames["h10"]["sharp"] = [1.0] * 6
        assert self.rate([(s, "h") for s in frames], frames)["h10"]["q"].mean() < sharp

    def test_old_projects_use_one_score_and_say_so(self, tmp_path, monkeypatch, capsys):
        _check_film(_Project(tmp_path, monkeypatch).run())
        assert "130 of 130 clips have one score" in capsys.readouterr().out

    def test_film_plays_the_best_part_of_a_clip(self, tmp_path, monkeypatch, capsys):
        p = _Project(tmp_path, monkeypatch)
        for s in p.rows:
            p.frames[s] = self.frames([.1, .1, .1, .1, .5, .5], [4, 4, 4, 4, 6, 6])
        seq = p.run()
        assert all(s["clip_ss"] >= 3.0 for s in seq)
        assert all(s["clip_ss"] + s["duration"] <= 10.01 for s in seq)
        assert "have one score" not in capsys.readouterr().out


class TestPlanFilm:
    def slots(self, n, level="mid", dur=4.0):
        lv = level if isinstance(level, list) else [level] * n
        e = {"calm": 0.1, "mid": 0.5, "loud": 0.9}
        return [{"start": i * dur, "end": (i + 1) * dur, "duration": dur, "level": x, "energy": e[x]}
                for i, x in enumerate(lv)]

    def plan(self, slots, clips, **kw):
        import edit_plan
        kw.setdefault("rounds", 300)
        got = edit_plan.plan_film(slots, clips, {**edit_plan.WEIGHTS, **kw.pop("w", {})}, **kw)
        assert len(set(got)) == len(slots)
        return [clips[k] for k in got]

    def day(self, n=120, cams=("helmet", "back"), seed=3, **kw):
        import random
        rnd = random.Random(seed)
        return [_clip(f"c{i:03d}", cams[i % len(cams)], time=i * 300.0, q=rnd.random(), **kw)
                for i in range(n)]

    def test_opening_stays_and_the_rest_is_in_order(self):
        clips = self.day()
        slots = self.slots(24)
        for i, k in enumerate((90, 3, 60, 31)):
            slots[i]["fixed"], clips[k]["reserved"] = k, True
        film = self.plan(slots, clips, n_open=4)
        assert [c["scene"] for c in film[:4]] == ["c090", "c003", "c060", "c031"]
        times = [c["time"] for c in film[4:]]
        back = [a - b for a, b in zip(times, times[1:])]
        assert max(back[:-3]) <= 1800 and max(back) <= 3600 + 600
        assert times[0] < 0.2 * 120 * 300 and times[-1] - times[0] > 0.6 * 120 * 300

    def test_loudest_and_last_shots_get_the_best(self):
        levels = ["mid"] * 6 + ["loud"] * 6 + ["mid"] * 12
        # A finale out of the last quarter of the day needs something to choose from.
        clips = self.day(200, seed=1)
        for c in clips:
            c["q"] = c["q"] ** 3                        # few very good ones
        film = self.plan(self.slots(24, levels), clips)
        q = [float(c["q"][0]) for c in film]
        mid = q[:6] + q[12:21]
        assert sum(q[6:12]) / 6 > sum(mid) / len(mid)
        assert sum(q[-3:]) / 3 > sum(mid) / len(mid)

    def test_calm_music_gets_views(self):
        clips = [_clip(f"c{i}", "ab"[i // 2 % 2], q=0.5, scenic_n=float(i % 2), action_n=float(1 - i % 2),
                       motion_n=float(1 - i % 2)) for i in range(40)]
        levels = ["calm"] * 6 + ["loud"] * 6
        film = self.plan(self.slots(12, levels), clips)
        assert all(c["scenic_n"] == 1 for c in film[:6]) and all(c["action_n"] == 1 for c in film[6:])

    @pytest.mark.parametrize("limit", [1, 2])
    def test_cameras_take_turns(self, limit):
        clips = self.day()
        for c in clips:                                # one camera is much better
            c["q"] = c["q"] * 0.3 + (0.7 if c["camera"] == "helmet" else 0.0)
        cams = [c["camera"] for c in self.plan(self.slots(24), clips, max_cam_run=limit)]
        assert all(len(set(cams[i:i + limit + 1])) > 1 for i in range(24 - limit))

    def test_camera_alone_in_the_afternoon_may_go_on(self):
        clips = [_clip(f"{c}{i}", c, time=i * 300.0 + d, q=0.5) for c, d, n in
                 (("helmet", 0, 40), ("back", 100, 120)) for i in range(n)]
        for pattern in (None, ["helmet", "back"]):
            film = self.plan(self.slots(24), clips, cam_pattern=pattern)
            assert film[-1]["time"] > 0.75 * 120 * 300
            both = [c["camera"] for c in film[4:] if c["time"] < 40 * 300 - 1800]
            assert all(len(set(both[i:i + 3])) > 1 for i in range(len(both) - 2))

    def test_same_moment_only_once(self):
        clips = [_clip(f"{cam}{i}", cam, time=i * 600.0 + d, q=1.0 if i < 8 else 0.4)
                 for i in range(20) for cam, d in (("helmet", 0.0), ("back", 5.0))]
        times = sorted(c["time"] for c in self.plan(self.slots(12), clips))
        assert min(b - a for a, b in zip(times, times[1:])) >= 15

    def test_late_photo_does_not_drag_the_film_to_the_night(self):
        clips = self.day() + [{**_clip("photo", None, time=60 * 3600.0), "reserved": True}]
        slots = self.slots(24)
        plain = self.plan([dict(s) for s in slots], clips)
        slots[20]["fixed"] = len(clips) - 1
        film = self.plan(slots, clips)
        assert film[20]["scene"] == "photo"
        q = lambda f: sum(float(c["q"][0]) for c in f[-3:]) / 3
        assert q(film) > q(plain) - 0.1

    def test_neighbours_do_not_look_alike(self):
        import numpy as np
        rng = np.random.default_rng(0)
        looks = rng.normal(size=(3, 32))
        clips = [_clip(f"c{i}", "ab"[i % 2], q=0.5, emb=looks[i % 3] + 0.05 * rng.normal(size=32), kind=i % 3)
                 for i in range(60)]
        kinds = [c["kind"] for c in self.plan(self.slots(12), clips)]
        assert all(a != b for a, b in zip(kinds, kinds[1:]))

    def test_static_only_when_nothing_else(self):
        clips = [_clip(f"c{i}", q=1.0, static=True) for i in range(8)] + [
                 _clip(f"d{i}", q=0.1) for i in range(8)]
        assert not any(c["static"] for c in self.plan(self.slots(8), clips))
        assert sum(c["static"] for c in self.plan(self.slots(10), clips)) == 2

    def test_includes_always_play_and_unmeasured_is_not_static(self, tmp_path, monkeypatch):
        clips = self.day(60)
        worst = sorted(clips, key=lambda c: c["q"][0])[:5]
        for c in worst:
            c["static"] = True
        names = {c["scene"] for c in worst}
        assert names <= {c["scene"] for c in self.plan(self.slots(12), clips, included=names)}
        p = _Project(tmp_path, monkeypatch, n=40)
        p.motion = {s: float("nan") for s in p.rows}
        p.run()

    def test_same_input_same_film_within_the_time_limit(self):
        import time
        clips, slots = self.day(900), self.slots(60)
        t0 = time.time()
        first = self.plan(slots, clips, rounds=1500)
        assert time.time() - t0 < 30
        assert [c["scene"] for c in first] == [c["scene"] for c in self.plan(slots, clips, rounds=1500)]


class TestPattern:
    """A written pattern holds for every shot of a camera on the bike."""
    slots, plan = TestPlanFilm.slots, TestPlanFilm.plan

    @staticmethod
    def day(n=120, b=("back", "360"), **kw):
        import random
        rnd = random.Random(5)
        cams = ["helmet", *b]
        return [_clip(f"c{i:03d}", cams[i % len(cams)], time=i * 300.0, q=rnd.random(),
                      role="helmet" if i % len(cams) == 0 else "back", **kw) for i in range(n)]

    def test_every_shot_and_both_second_cameras(self):
        left = []
        film = self.plan(self.slots(30), self.day(), cam_pattern=["helmet", "back"], departures=left)
        assert [c["role"] for c in film] == ["helmet", "back"] * 15 and not left
        assert {c["camera"] for c in film} == {"helmet", "back", "360"}

    def test_stronger_than_the_limits(self):
        film = self.plan(self.slots(24), self.day(), cam_pattern=["back", "back", "back", "helmet"],
                         max_cam_run=1, uniform={"back"})
        assert [c["role"] for c in film] == ["back", "back", "back", "helmet"] * 6

    def test_goes_on_after_the_opening_and_photos(self):
        clips = self.day() + [{**_clip(f"p{i}", None, time=5000.0 * i), "reserved": True} for i in range(3)]
        slots = self.slots(24)
        for i, k in {0: 0, 1: 120, 2: 1, 3: 3, 9: 121, 10: 122}.items():      # helmet, photo, back, helmet
            slots[i]["fixed"], clips[k]["reserved"] = k, True
        film = self.plan(slots, clips, n_open=4, cam_pattern=["helmet", "back"])
        riding = [c["role"] for c in film if c["camera"]]
        assert riding == (["helmet", "back"] * 11)[:len(riding)] and len(riding) == 21

    @pytest.mark.parametrize("chronology", [True, False])
    def test_departs_only_when_the_camera_has_nothing(self, chronology):
        # back ran in the first third of the day only
        clips = [c for c in self.day(240) if c["role"] == "helmet" or c["time"] < 240 * 100]
        left = []
        film = self.plan(self.slots(30), clips, cam_pattern=["helmet", "back"], chronology=chronology, departures=left)
        wrong = [i for i, c in enumerate(film) if c["role"] != ("helmet", "back")[i % 2]]
        assert [d["slot"] for d in left] == wrong
        if chronology:
            assert wrong and all(film[i]["time"] >= 240 * 100 - 1800 for i in wrong)
            assert all(d["want"] == "back" and "no clip around that time" in d["why"] for d in left)
        else:
            assert not wrong

    def test_starred_shot_takes_a_slot_of_its_camera(self):
        clips = self.day()
        worst = {c["scene"] for c in sorted(clips, key=lambda c: c["q"][0])[:6]}
        left = []
        film = self.plan(self.slots(24), clips, included=worst, cam_pattern=["helmet", "back"], departures=left)
        assert worst <= {c["scene"] for c in film} and not left
        only = {c["scene"] for c in clips if c["role"] == "back"}
        film = self.plan(self.slots(4), [c for c in clips if c["scene"] in only or c["role"] == "helmet"],
                         included=set(sorted(only)[:3]), cam_pattern=["helmet", "back"], departures=left)
        assert len(left) == 1 and "starred" in left[0]["why"]

    @pytest.mark.parametrize("length,why", [(3.0, "too short for 4.0s"), (9.0, "of a moment or place shown already")])
    def test_the_reason_tells_short_clips_from_places_shown_already(self, length, why):
        clips = self.day(60, b=("back",))
        for c in clips[1::2]:
            c["duration"] = length
        same = np.eye(60, dtype=bool)
        same[1::2, 1::2] = True                          # one place in all clips of back
        left = []
        self.plan(self.slots(12), clips, cam_pattern=["helmet", "back"], departures=left, chronology=False,
                  **({} if length == 3.0 else {"same": same}))
        other = {"too short for 4.0s", "of a moment or place shown already"} - {why}
        assert left and all(why in d["why"] and not any(x in d["why"] for x in other) for d in left)

    def test_opening_keeps_it_with_the_best_views(self):
        import edit_plan
        clips = [_clip(f"{cam}{i}", cam, time=i * 1800.0 + d, role=role, aes=4 + 0.01 * i + (role == "helmet"))
                 for i in range(20) for cam, role, d in (("helmet", "helmet", 0), ("back", "back", 60), ("360", "back", 90))]
        clips[4]["aes_t"][:] = 9.0                       # the best of all: back
        got = edit_plan.choose_opening([4.0] * 4, clips, [], set(), set(), 0.4, ["helmet", "back"])
        assert [o["cam"] for o in got] == ["helmet", "back"] * 2
        assert "back1" in {o["clip"]["scene"] for o in got}
        assert min(o["value"] for o in got[::2]) > 5.1
        photo = {"name": "a.jpg", "path": "/a.jpg", "time": 9e6, "aes": 9.5, "upright": False}
        got = edit_plan.choose_opening([4.0] * 4, clips, [photo], set(), set(), 0.4, ["helmet", "back"])
        assert sum("photo" in o for o in got) == 1
        assert [o["cam"] for o in got if o["cam"]] == ["helmet", "back", "helmet"]

    def test_empty_pattern_counts_back_and_360_as_one(self):
        film = self.plan(self.slots(24), self.day(), max_cam_run=2)
        roles = [c["role"] for c in film]
        assert all(len(set(roles[i:i + 3])) > 1 for i in range(22))


class TestWithoutChronology:
    slots, plan = TestPlanFilm.slots, TestPlanFilm.plan

    def test_the_best_of_the_whole_day_goes_to_the_loudest_and_last(self):
        clips = TestPattern.day(200)
        for i, c in enumerate(clips):
            c["q"][:] = 0.3 + 0.0001 * i
        best = [3, 10, 24, 40, 51, 61]                  # all in the first third of the day
        for k in best:
            clips[k]["q"][:] = 1.0
        slots = self.slots(18, ["mid"] * 6 + ["loud"] * 3 + ["mid"] * 9)
        film = self.plan(slots, clips, chronology=False)
        assert len({c["scene"] for c in film[6:9] + film[-3:]} & {clips[k]["scene"] for k in best}) >= 5
        times = [c["time"] for c in film]
        assert sum(b < a for a, b in zip(times, times[1:])) > 3

    def test_the_other_rules_hold(self):
        import numpy as np
        clips = [_clip(f"{cam}{i}", cam, time=i * 600.0 + d, q=1.0 if i < 8 else 0.4, spot=i % 15)
                 for i in range(60) for cam, d in (("helmet", 0.0), ("back", 5.0))]
        same = np.array([[a is not b and a["spot"] == b["spot"] for b in clips] for a in clips])
        slots = self.slots(18, dur=5.0)
        film = self.plan(slots, clips, chronology=False, same=same)
        times = sorted(c["time"] for c in film)
        assert min(b - a for a, b in zip(times, times[1:])) >= 15
        at = {}
        for s, c in zip(slots, film):
            at.setdefault(c["spot"], []).append(s["start"])
        assert all(len(v) <= 2 for v in at.values())
        assert all(v[1] - v[0] >= 60 for v in at.values() if len(v) == 2)

    def test_photos_go_where_the_music_is_calm(self, tmp_path, monkeypatch, capsys):
        import json
        t0 = 1.79e9
        photos = [(f"p{i}.jpg", t0 + 9.5 * 3600 + i * 3000) for i in range(4)]      # all late
        film = TestPlaces.film
        for on in (True, False):
            d = tmp_path / str(on)
            d.mkdir()
            run = type("T", (), {})()
            film(run, d, monkeypatch, ["helmet", "back"], photos)
            cfg = d / "config.ini"
            cfg.write_text(cfg.read_text().replace("chronology = true", f"chronology = {str(on).lower()}"))
            capsys.readouterr()
            seq = run.p.run()
            _check_film(seq)
            out = capsys.readouterr().out
            assert ("Chronology: on" if on else "Chronology: off") in out
            assert json.loads((d / "_autoframe" / "preview_sequence.json").read_text())["chronology"] is on
            at = [s["music_start"] / seq[-1]["music_start"] for s in seq if s.get("type") == "photo"]
            assert len(at) == 4 and (min(at) > 0.55 if on else min(at) < 0.4)


class TestTwins:
    """Photos and phone clips of one moment."""

    @staticmethod
    def shot(name, time, view, pretty, keep=False):
        import numpy as np
        v = np.array(view, float)
        return {"name": name, "time": time, "view": v / np.linalg.norm(v), "look": None, "pretty": pretty, "keep": keep}

    def left(self, *shots):
        import edit_plan
        return [(a["name"], b["name"]) for a, b in edit_plan.drop_twins(list(shots))]

    def test_only_the_prettier_of_two_alike(self):
        a, b = self.shot("a", 0.0, [1, 0], 5.0), self.shot("b", 60.0, [1, 0.1], 6.0)
        assert self.left(a, b) == [("a", "b")]
        assert self.left(a, self.shot("lake", 60.0, [0, 1], 6.0)) == []       # something else: both
        assert self.left(a, self.shot("b", 7200.0, [1, 0], 6.0)) == []        # another moment

    def test_starred_and_the_opening_stay(self):
        a = self.shot("a", 0.0, [1, 0], 5.0, keep=True)
        assert self.left(a, self.shot("b", 60.0, [1, 0], 6.0)) == [("b", "a")]
        assert self.left(a, self.shot("b", 60.0, [1, 0], 6.0, keep=True)) == []


class TestOpening:
    """The first shots: the most beautiful ones of all sources."""

    def choose(self, clips, photos=(), phone=(), included=(), n=4):
        import edit_plan
        return edit_plan.choose_opening([4.0] * n, clips, list(photos), set(phone), set(included), 0.4)

    @staticmethod
    def names(got):
        return {(o.get("clip") or o["photo"]).get("scene") or o["photo"]["name"] for o in got}

    def day(self, **kw):
        return [_clip(f"{cam}{i}", cam, time=i * 1800.0 + d, aes=4.0 + 0.01 * i, scenic_score=0.1 + 0.001 * i, **kw)
                for i in range(20) for cam, d in (("helmet", 0.0), ("back", 60.0), ("phone", 120.0))]

    @staticmethod
    def photo(name, time, aes, upright=False):
        return {"name": name, "path": f"/{name}", "time": time, "aes": aes, "upright": upright}

    def test_most_beautiful_of_all_sources_from_different_places(self):
        clips = self.day()
        by = {c["scene"]: c for c in clips}
        for n, v in (("helmet3", 6.0), ("back3", 5.9), ("back9", 5.5), ("phone14", 5.8)):
            by[n]["aes_t"][:] = v                       # back3 shows the place of helmet3
        by["helmet3"]["scenic_score"] = 0.9
        got = self.choose(clips, [self.photo("a.jpg", 17 * 1800.0, 5.7), self.photo("b.jpg", 6 * 1800.0, 5.6)],
                          phone=["phone"])
        assert self.names(got) == {"helmet3", "phone14", "a.jpg", "back9"}
        assert got[0]["value"] == max(o["value"] for o in got)

    def test_nothing_upright_static_or_too_short(self):
        clips = self.day()
        for c, kw in zip(clips, ({"upright": True}, {"static": True}, {"duration": 3.5})):
            c.update(kw)
            c["aes_t"][:] = 9.0
        got = self.choose(clips, [self.photo("a.jpg", 0.0, 9.0, upright=True)])
        assert len(got) == 4 and max(o["value"] for o in got) < 5
        assert "helmet0" not in self.names(got) and "back0" in self.names(self.choose(clips, included=["back0"]))

    def test_one_wide_view_even_when_it_is_not_the_most_beautiful(self):
        clips = self.day()
        for c in clips:
            c["scenic_score"] = 0.1
        view = next(c for c in clips if c["scene"] == "helmet2")
        view["scenic_score"], view["aes_t"][:] = 0.9, 3.0
        assert "helmet2" in self.names(self.choose(clips))

    def test_camera_with_similar_shots_gets_one_place(self):
        import numpy as np
        import edit_plan
        rnd = np.random.default_rng(1)
        clips = self.day()
        for c in clips:
            v = np.eye(64)[0] * (6 if c["camera"] == "back" else 1) + rnd.normal(size=64) * 0.3
            c["emb"] = v / np.linalg.norm(v)
            c["aes_t"] += c["camera"] == "back"
        assert edit_plan.uniform_cameras(clips, {"phone"}) == {"back"}
        assert sum(o["cam"] == "back" for o in self.choose(clips, phone=["phone"])) == 1
        assert not edit_plan.uniform_cameras([c for c in clips if c["camera"] == "back"], set())

    def test_short_day_gets_closer_places(self):
        got = self.choose([_clip(f"c{i}", time=i * 240.0) for i in range(8)])
        times = sorted(o["time"] for o in got)
        assert len(got) == 4 and min(b - a for a, b in zip(times, times[1:])) >= 180

    def test_without_aesthetics_goes_by_quality(self):
        clips = [_clip(f"c{i}", time=i * 3600.0, aes=float("nan"), q=i / 10) for i in range(8)]
        assert self.names(self.choose(clips)) == {"c4", "c5", "c6", "c7"}

    def test_in_the_film(self, tmp_path, monkeypatch):
        p = _Project(tmp_path, monkeypatch, n=130)
        p.cams = {f"S{i}": "helmet" for i in range(10)}
        p.times = {f"S{i}": 1.8e9 + i * 7200 for i in range(10)}
        best = {"S2-clip-002", "S4-clip-014", "S7-clip-027", "S9-clip-039"}
        p.frames = {s: {"t": [2.0, 5.0, 8.0], "clip": [0.1] * 3, "sharp": [100.0] * 3,
                        "aes": [4.0, 7.0, 7.0] if s in best else [4.0, 4.1, 4.2]} for s in p.rows}
        seq = p.run()                                   # 14 slots, a quarter of them opens
        assert {s["scene"] for s in seq[:3]} < best
        assert all(s["clip_ss"] > 2.0 for s in seq[:3])
        _check_film(seq)
        assert [s["scene"] for s in p.run(dry_run=False)] == [s["scene"] for s in seq]


class TestPhoneStops:
    def pick(self, clips, taken=(), room=9):
        import edit_plan
        return [c["scene"] for c in edit_plan.pick_phone_clips(clips, list(taken), room)]

    @staticmethod
    def clips():
        import numpy as np
        rnd = np.random.default_rng(2)
        out = []
        for i, (t, q) in enumerate([(0, .9), (120, .8), (300, .7), (4000, .6), (4500, .5),
                                    *((9000 + 3600 * k, .4 - .01 * k) for k in range(5))]):
            v = rnd.normal(size=32) + 1.5
            out.append(_clip(f"p{i}", "phone", time=float(t), q=q, emb=v / np.linalg.norm(v)))
        out[1]["emb"] = out[0]["emb"]                   # the same waterfall twice
        out[4]["emb"] = out[3]["emb"]
        return out

    def test_one_per_stop(self):
        clips = self.clips()
        clips[2]["emb"] = clips[0]["emb"]
        assert self.pick(clips) == ["p0", "p3", *(f"p{i}" for i in range(5, 10))]
        assert self.pick(clips, room=3) == ["p0", "p3", "p5"]

    def test_second_one_when_it_shows_something_else(self):
        clips = self.clips()
        clips[2]["emb"] = -clips[0]["emb"]
        clips[4]["emb"], clips[4]["time"] = -clips[3]["emb"], 4000 + 601.0
        got = self.pick(clips)
        assert got[:2] == ["p0", "p2"] and "p1" not in got and "p4" in got

    def test_include_or_opening_counts_for_its_stop(self):
        clips = self.clips()
        assert "p0" not in self.pick([clips[0], *clips[2:]], taken=[clips[1]])

    def test_two_recordings_only_without_a_clock(self):
        clips = [_clip("a", "phone"), {**_clip("b", "phone"), "source": "a"}, _clip("c", "phone")]
        assert self.pick(clips) == ["a", "c"]


# ── The picture: one look per camera, the frame filled ───────────────────────

def _still(path, rgb, size=(320, 180), sky=None):
    import numpy as np
    from PIL import Image
    a = np.zeros((size[1], size[0], 3), np.uint8)
    a[:] = rgb
    a[:size[1] // 3] = rgb if sky is None else sky
    Image.fromarray(a).save(path)
    return path


def _pixels(path, vf):
    import numpy as np
    import subprocess
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf",
                          f"{vf},scale=in_color_matrix=bt709:in_range=tv:out_range=pc,format=rgb24",
                          "-frames:v", "1", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).astype(int)


class TestCameraLook:
    @staticmethod
    def frames(road, green, n=20):
        import numpy as np
        f = {"road": np.array(road) / 255, "green": np.tile(np.array(green) / 255, (50, 1)),
             "all": np.tile(np.array(road) / 255, (50, 1))}
        return [f] * n

    def test_cameras_meet(self):
        import numpy as np
        import picture
        src = {"helmet": self.frames([135, 132, 141], [90, 105, 60]), "back": self.frames([96, 97, 94], [50, 60, 36])}
        looks = picture.match_cameras(src)
        road = {c: picture._apply(src[c][0]["road"], looks[c]) * 255 for c in src}
        assert np.ptp(road["helmet"]) < 3 < np.ptp([135, 132, 141])
        assert abs(road["helmet"].mean() - road["back"].mean()) < 6 < 135 - 96
        sat = {c: picture._saturation(picture._apply(src[c][0]["green"], looks[c])) for c in src}
        assert abs(sat["helmet"] - sat["back"]) < 0.05
        assert looks["back"]["gamma"] > 1.3 and looks["back"]["vibrance"] > 0

    def test_limits(self):
        import picture
        looks = picture.match_cameras({"a": self.frames([250, 200, 120], [90, 120, 40]),
                                       "b": self.frames([20, 22, 40], [30, 31, 29])})
        for k in looks.values():
            assert 0.92 <= k["gamma"] <= 1.5 and -0.25 <= k["vibrance"] <= 0.5
            assert all(0.85 < g < 1.15 for g in k["gain"])
        assert picture._curve(0.0, 1.5) == 0 and picture._curve(0.02, 1.5) < 0.04      # black stays

    def test_good_pictures_stay(self):
        import picture
        looks = picture.match_cameras({c: self.frames([128, 128, 128], [80, 100, 64]) for c in "ab"})
        for k in looks.values():
            assert k["gamma"] == pytest.approx(1, abs=0.02) and abs(k["vibrance"]) <= 0.05
            assert k["gain"] == pytest.approx([1, 1, 1], abs=0.01)

    def test_one_camera_or_too_little_daylight(self):
        import picture
        f = self.frames([96, 97, 94], [50, 56, 40])
        assert picture.match_cameras({"a": f}) == {} == picture.match_cameras({"a": f, "b": f[:5]})

    def test_night_and_tunnel_are_not_measured(self, tmp_path):
        import picture
        assert picture._measure(_still(tmp_path / "n.png", (15, 15, 20))) is None
        assert picture._measure(_still(tmp_path / "d.png", (128, 128, 128))) is not None

    def project(self, tmp_path, cams, config=""):
        auto = tmp_path / "_autoframe"
        (auto / "frames").mkdir(parents=True)
        (tmp_path / "config.ini").write_text(config)
        rows = []
        for cam, rgb in cams.items():
            for i in range(15):
                rows.append(f"{cam}-clip-{i:03d}")
                _still(auto / "frames" / f"{rows[-1]}_f1.jpg", rgb, sky=(200, 200, 200))
        (auto / "scene_scores.csv").write_text("scene,score\n" + "".join(f"{r},0.5\n" for r in rows))
        (auto / "camera_sources.csv").write_text("source,camera\n" + "".join(f"{c},{c}\n" for c in cams))
        return tmp_path

    def test_project(self, tmp_path, monkeypatch):
        import picture
        w = self.project(tmp_path, {"helmet": (135, 130, 142), "back": (95, 95, 95), "phone": (60, 60, 60)})
        log = []
        looks = picture.camera_looks(w, log.append)
        assert set(looks) == {"helmet", "back"} and looks["back"]["gamma"] > 1.2
        assert len(log) == 2 and all("gamma" in x and "white balance" in x and "vibrance" in x for x in log)
        monkeypatch.setattr(picture, "match_cameras", lambda f: pytest.fail("measured again"))
        assert picture.camera_looks(w) == looks
        (w / "config.ini").write_text("[color_correct]\nmatch_cameras = false\n")
        assert picture.camera_looks(w) == {}

    def test_one_riding_camera_is_left_alone(self, tmp_path):
        import picture
        assert picture.camera_looks(self.project(tmp_path, {"helmet": (95,) * 3, "phone": (140,) * 3})) == {}

    def test_ffmpeg_does_what_was_measured(self, tmp_path):
        import numpy as np
        import picture
        look = {"gain": [0.97, 1.01, 1.03], "gamma": 1.4, "vibrance": 0.3}
        for rgb in ((100, 105, 90), (40, 60, 30), (90, 130, 200), (0, 0, 0), (250, 250, 250)):
            f = _still(tmp_path / "x.png", rgb)
            got = _pixels(f, picture.shot_vf(str(f), 320, 180, look=look))[:3]
            assert got == pytest.approx(picture._apply(np.array(rgb) / 255, look) * 255, abs=5), rgb


class TestShotFrame:
    def test_upright_picture_gets_a_darker_copy_behind(self, tmp_path):
        import picture
        f = _still(tmp_path / "up.png", (200, 120, 60), (180, 320))
        img = _pixels(f, picture.shot_vf(str(f), 320, 180)).reshape(180, 320, 3)
        assert img[90, 160] == pytest.approx([200, 120, 60], abs=4)
        for side in (img[90, 10], img[90, 310]):
            assert 60 < side.mean() < 126.7 - 10
        inside = abs(img[90] - [200, 120, 60]).max(-1) < 8
        assert 99 <= inside.sum() <= 105                    # the whole picture, not cut

    def test_crop_goes_first(self, tmp_path):
        import picture
        f = _still(tmp_path / "43.png", (200, 120, 60), (320, 240))
        vf = picture.shot_vf(str(f), 320, 180, crop=True)
        assert "gblur" not in vf and "gblur" in picture.shot_vf(str(f), 320, 180)
        assert abs(_pixels(f, vf).reshape(-1, 3) - [200, 120, 60]).max() < 5

    def test_full_frame_is_only_scaled(self, tmp_path):
        import picture
        assert "gblur" not in picture.shot_vf(str(_still(tmp_path / "a.png", (9, 9, 9))), 640, 360)

    def test_sliders_go_on_top(self, tmp_path):
        import picture
        vf = picture.shot_vf(str(_still(tmp_path / "a.png", (9, 9, 9))), 640, 360, sliders="eq=brightness=0.1",
                             look={"gain": [1, 1, 1], "gamma": 1.2, "vibrance": 0})
        assert vf.index("curves") < vf.index("scale") < vf.index("eq=brightness=0.1")

    def test_film_has_one_colour_description(self, tmp_path):
        import subprocess
        import music_driven
        edit = []
        for i, args in enumerate((["-pix_fmt", "yuvj420p", "-color_range", "pc"],
                                  ["-pix_fmt", "yuv420p", "-color_range", "tv", "-colorspace", "bt709"])):
            src = tmp_path / f"c{i}.mp4"
            _ff("-f", "lavfi", "-i", "color=c=0xC87840:s=320x180:r=30:d=2", "-f", "lavfi", "-i", "anullsrc",
                "-shortest", *args, src)
            edit.append({"scene": src.stem, "clip_path": str(src), "clip_ss": 0.0, "duration": 0.5})
        photo = _still(tmp_path / "p.jpg", (200, 120, 64))
        edit.append({"type": "photo", "path": str(photo), "duration": 1.0})
        out = tmp_path / "film.mp4"
        music_driven.render(edit, tmp_path / "none", 0.0, out, "ffmpeg", nvenc=False, resolution="320:180")
        info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "frame=color_range,color_space",
                               "-select_streams", "v", "-of", "csv=p=0", str(out)],
                              capture_output=True, text=True).stdout.split()
        assert {x.strip(",") for x in info} == {"tv,bt709"}

    def test_preview_and_film_share_the_filters(self, tmp_path, monkeypatch):
        import picture
        from webapp.routers import jobs
        look = {"gain": [1, 1, 1], "gamma": 1.3, "vibrance": 0.2}
        monkeypatch.setattr(picture, "camera_looks", lambda *a, **k: {"back": look})
        auto = tmp_path / "_autoframe"
        auto.mkdir()
        (auto / "camera_sources.csv").write_text("source,camera\nDJI,back\nVID,helmet\n")
        (tmp_path / "config.ini").write_text("[color_correct]\nbrightness = 0.1\n")
        job = type("Job", (), {"params": {"work_dir": str(tmp_path)}})()
        f = jobs._preview_filter(job)
        for name, has in (("DJI-clip-001", True), ("VID-clip-001", False)):
            clip = _still(tmp_path / f"{name}.png", (9, 9, 9))
            vf = f({}, str(clip), 30)
            assert (picture.look_vf(look) in vf) == has and "eq=" in vf and "end_frame=30" in vf
        assert "eq=" not in f({"type": "photo"}, str(clip), 30)


class TestPlaces:
    """Photos, phone clips and short includes."""
    BEATS = [i * 0.5 for i in range(401)]           # 200 s

    def place(self, events, energy=lambda t: 0.5):
        import edit_plan
        got, self.log = edit_plan.place_events(
            events, self.BEATS, edit_plan.Loudness(self.BEATS, [energy(t) for t in self.BEATS]), 3.0)
        return got

    @staticmethod
    def event(kind, want, score=0.5, radius=10.0, name=None):
        lo, ideal, hi = (3.0, 3.5, 4.5) if kind == "photo" else (3.0, 4.0, 5.0)
        return {"kind": kind, "name": name or f"{kind}{want}", "want": want, "radius": radius,
                "calm": 1.0, "lo": lo, "ideal": ideal, "hi": hi, "score": score}

    def test_none_in_the_opening(self):
        import edit_plan
        loud = edit_plan.Loudness(self.BEATS, [0.5] * len(self.BEATS))
        got, _ = edit_plan.place_events([self.event("photo", 5.0)], self.BEATS, loud, 3.0, 18.5)
        assert got[0]["start"] >= 21.5

    def check(self, got, gap):
        assert got[0]["start"] >= 15 and got[-1]["end"] <= 190
        for e in got:
            assert e["start"] in self.BEATS and e["lo"] <= e["end"] - e["start"] <= e["hi"]
        assert all(b["start"] - a["end"] >= gap - 1e-6 for a, b in zip(got, got[1:]))

    def test_near_their_time_in_the_calmest_place(self):
        got = self.place([self.event("photo", 100, radius=15), self.event("phone", 40)],
                         lambda t: 0.0 if 106 <= t < 111 else 1.0)
        self.check(got, 10)
        assert [e["kind"] for e in got] == ["phone", "photo"]
        assert 106 <= got[1]["start"] and got[1]["end"] <= 111
        assert abs(got[0]["start"] - 40) <= 12 and not self.log

    def test_spacing_shrinks_first_then_the_worst_phone_goes(self):
        photos = [self.event("photo", 15 + 175 / 12 * (i + .5)) for i in range(12)]
        got = self.place(photos + [self.event("phone", 60 + i, score=i / 10) for i in range(4)])
        assert len(got) == 16 and "spacing reduced" in self.log[0]
        self.check(got, 4)
        got = self.place(photos + [self.event("phone", 60 + i * 5, score=(i * 7 % 13) / 13, name=f"p{i}")
                                   for i in range(13)])
        self.check(got, 4)
        left = [e["score"] for e in got if e["kind"] == "phone"]
        gone = len(photos) + 13 - len(got)
        assert sum(e["kind"] == "photo" for e in got) == 12 and gone > 0
        assert min(left) >= gone / 13 - 1e-6
        assert sum("Phone skipped" in x for x in self.log) == gone

    def test_same_place_keeps_the_order_of_the_day(self):
        got = self.place([{**self.event(k, 15), "time": t} for k, t in
                          (("photo", 100), ("photo", 300), ("phone", 200))])
        assert [e["time"] for e in got] == [100, 200, 300]

    def test_day_position(self):
        import edit_plan
        at = edit_plan.day_position([0.0, 100.0, 200.0, 300.0, 1000.0])
        assert at(-50) <= at(100) < at(250) < at(5000) and 0 <= at(-50) and at(5000) <= 1

    def film(self, tmp_path, monkeypatch, cams, photos=()):
        import json
        p = _Project(tmp_path, monkeypatch, n=200, music=_music(n=400), config=(
            "[music_driven]\ndedup_similarity = 0\nchronology = true\n[intro_outro]\nduration = 3\n"))
        p.cams = {f"S{i}": cams[i % len(cams)] for i in range(10)}
        p.times = {f"S{i}": 1.79e9 + i * 3600 for i in range(10)}
        for i, s in enumerate(p.rows):
            p.rows[s]["offset_sec"] = (i // 10) * 60
            if p.cams[s[:2]] == "phone":
                p.rows[s]["score"] = -0.1                 # the prompts are about riding
                p.durs[s] = 5.0
        files = []
        for name, t in photos:
            f = tmp_path / name
            f.write_bytes(b"x")
            files.append((str(f), t))
        monkeypatch.setattr("media_probe.photo_epoch", lambda f: dict(files)[str(f)])
        (p.auto / "photo_selection.json").write_text(json.dumps({"photos": [f for f, _ in files]}))
        self.p = p
        return p.run()

    def test_phones_have_places_in_the_day(self, tmp_path, monkeypatch, capsys):
        seq = self.film(tmp_path, monkeypatch, ["helmet", "back", "phone"],
                        [("late.jpg", 1.79e9 + 8.2 * 3600), ("early.jpg", 1.79e9 + 3600), ("none.jpg", None)])
        _check_film(seq)
        phones = [s for s in seq if s.get("camera") == "phone"]
        assert len(phones) == 3 and len({s["scene"][:2] for s in phones}) == 3     # S2, S5, S8
        assert [s["scene"][:2] for s in phones] == ["S2", "S5", "S8"]
        shots = [s["frame_path"].rsplit("/")[-1] for s in seq if s.get("type") == "photo"]
        assert len(shots) == 3 and shots.index("early.jpg") < shots.index("late.jpg")
        out = capsys.readouterr().out
        assert "phone=3" in out and "Shot at:" in out and "Quality" in out

    def test_phone_ban_holds(self, tmp_path, monkeypatch):
        self.film(tmp_path, monkeypatch, ["helmet", "back", "phone"])
        bans = {s: "ban" for s in self.p.rows if self.p.cams[s[:2]] == "phone"}
        assert not any(s.get("camera") == "phone" for s in self.p.run(bans))

    def test_phone_alone_is_an_ordinary_camera(self, tmp_path, monkeypatch):
        self.film(tmp_path, monkeypatch, ["phone"])
        (tmp_path / "config.ini").write_text("[music_driven]\nmin_clip_score = 0\n")
        with pytest.raises(RuntimeError, match="No usable clips"):
            self.p.run()                                             # its scores count again
        for s in self.p.rows:
            self.p.rows[s]["score"], self.p.durs[s] = 0.3, 10.0
        seq = self.p.run()
        assert len(seq) > 20
        _check_film(seq)

    def test_photo_time_needs_a_time_zone(self, tmp_path):
        from PIL import Image
        from media_probe import photo_epoch, parse_creation_time
        for name, tags in (("a.jpg", {0x9003: "2026:06:22 14:30:00", 0x9011: "+02:00"}),
                           ("b.jpg", {0x9003: "2026:06:22 14:30:00"}), ("c.jpg", {})):
            exif = Image.Exif()
            exif.get_ifd(0x8769).update(tags)
            Image.new("RGB", (8, 8)).save(tmp_path / name, exif=exif)
        assert photo_epoch(tmp_path / "a.jpg") == parse_creation_time("2026-06-22T12:30:00Z")
        assert photo_epoch(tmp_path / "b.jpg") is None and photo_epoch(tmp_path / "c.jpg") is None


# ── When recordings really began ─────────────────────────────────────────────

class TestRecordingTimes:
    T0 = 1.79e9

    def run(self, monkeypatch, tmp_path, cams, gps, offsets=None):
        """cams: camera → [(name, clock epoch, seconds)]; gps: name → true start"""
        import gps_index
        info = {}
        for cam, files in cams.items():
            (tmp_path / cam).mkdir()
            for name, created, dur in files:
                (tmp_path / cam / f"{name}.mp4").write_bytes(b"x")
                info[name] = {"created": created, "duration": dur}
        monkeypatch.setattr(gps_index, "_probe_times", lambda f, _p: info[f.stem])
        monkeypatch.setattr(gps_index, "build_gps_index",
                            lambda *a, **k: {n: {"start": t, "track": []} for n, t in gps.items()})
        self.log = []
        return gps_index.recording_times(tmp_path, {}, offsets, log=self.log.append)

    def rides(self, wrong, seed=1, n=8):
        import random
        rnd = random.Random(seed)
        starts = [self.T0 + i * 2400 + rnd.uniform(0, 1500) for i in range(n)]
        return ([(f"h{i}", t - 8 * 365 * 86400, 300.0) for i, t in enumerate(starts)],
                [(f"b{i}", t + wrong + rnd.uniform(0, 2), 300.0) for i, t in enumerate(starts)],
                {f"h{i}": t for i, t in enumerate(starts)})

    def test_gps_time_and_camera_error_for_the_rest(self, monkeypatch, tmp_path):
        helmet, _, gps = self.rides(0)
        lost = gps.pop("h3")
        got = self.run(monkeypatch, tmp_path, {"helmet": helmet}, gps)
        assert got["h0"] == gps["h0"] and got["h3"] == pytest.approx(lost, abs=1)

    def test_manual_offset_wins_and_is_applied_once(self, monkeypatch, tmp_path):
        helmet, back, gps = self.rides(513)
        got = self.run(monkeypatch, tmp_path, {"helmet": helmet, "back": back}, gps,
                       {"helmet": 100.0, "Back": -513.0})
        assert got["h0"] == helmet[0][1] + 100 and got["b0"] == back[0][1] - 513

    @pytest.mark.parametrize("wrong", [513.0, 7200.0])
    def test_clear_match_corrects_a_camera_without_gps(self, monkeypatch, tmp_path, wrong):
        helmet, back, gps = self.rides(wrong)
        got = self.run(monkeypatch, tmp_path, {"helmet": helmet, "back": back}, gps)
        assert all(abs(got[f"b{i}"] - got[f"h{i}"]) < 3 for i in range(8))
        assert "8 of 8" in self.log[-1]

    def project(self, tmp_path, cameras):
        (tmp_path / "config.ini").write_text(f"[job]\ncameras = {cameras}\n")

    def test_no_gps_at_all_the_first_camera_is_the_reference(self, monkeypatch, tmp_path):
        helmet, back, _ = self.rides(10800, n=5)
        self.project(tmp_path, "helmet, back")
        got = self.run(monkeypatch, tmp_path, {"back": back, "helmet": helmet, "old": back[:0]}, {})
        assert all(got[f"h{i}"] == helmet[i][1] and abs(got[f"b{i}"] - got[f"h{i}"]) < 3 for i in range(5))
        assert "back corrected by" in self.log[-1] and "helmet, the reference" in self.log[-1]

    def test_no_gps_and_no_clear_match(self, monkeypatch, tmp_path):
        helmet, _, _ = self.rides(0)
        _, other, _ = self.rides(0, seed=9)
        self.project(tmp_path, "helmet, back")
        got = self.run(monkeypatch, tmp_path, {"helmet": helmet, "back": other}, {})
        assert all(got[n] == t for n, t, _ in helmet + other)
        assert "back has no GPS and no clear match with helmet" in self.log[-1]

    def test_two_starts_are_not_a_match(self):
        from gps_index import clock_error
        assert clock_error([100.0, 5000.0], [0.0, 4900.0]) is None
        assert clock_error([100.0, 5000.0, 9100.0], [0.0, 4900.0, 9000.0]) == (100.0, 3)

    def test_chapters_of_one_recording_count_once(self):
        from gps_index import _begun
        assert _begun([(1800.0, 1800.0), (0.0, 1800.0), (3601.0, 60.0), (9000.0, 5.0)]) == [0.0, 9000.0]

    def test_360_follows_the_offset_set_for_back(self, monkeypatch, tmp_path):
        """Same clock as back; helmet was started at other times, so only back can tell."""
        helmet, _, _ = self.rides(0, seed=9)
        _, back, _ = self.rides(10800)
        self.project(tmp_path, "helmet, back")
        got = self.run(monkeypatch, tmp_path, {
            "helmet": helmet, "back": back, "360": [(f"s{n[1:]}", t, d) for n, t, d in back]}, {}, {"back": -10800.0})
        assert all(got[f"s{i}"] == pytest.approx(got[f"b{i}"], abs=1) for i in range(8))

    def test_unclear_match_is_only_logged(self, monkeypatch, tmp_path):
        helmet, _, gps = self.rides(0)
        _, other, _ = self.rides(0, seed=9)
        got = self.run(monkeypatch, tmp_path, {"helmet": helmet, "phone": other}, gps)
        assert all(got[n] == t for n, t, _ in other) and "no clear match" in self.log[-1]


# ── Frame scores: only new and changed clips ─────────────────────────────────

class TestFrameScores:
    def test_cache(self, clip_scan, tmp_path, monkeypatch, capsys):
        import json
        import frame_store
        import numpy as np
        cut = tmp_path / "autocut"
        cut.mkdir()
        for n in ("A-clip-000", "B-clip-000", "P-photo-001"):
            (cut / f"{n}.mp4").write_bytes(b"1")
        seen = []
        monkeypatch.setattr(clip_scan, "AUTO_DIR", tmp_path)
        monkeypatch.setattr(clip_scan, "_probe_duration", lambda f: 6.0)
        monkeypatch.setattr(clip_scan, "sdr_vf", lambda *a: "")

        def score(ps, keep):
            seen.extend(ps)
            keep.update({str(p): np.ones(3, np.float16) for p in ps})
            return [0.2] * len(ps)
        monkeypatch.setattr(clip_scan, "_score_frames", score)
        monkeypatch.setattr(clip_scan, "_aesthetic_scores", lambda ps, e=None: [5.0] * len(ps))
        monkeypatch.setattr(clip_scan, "_release_model", lambda: None)
        monkeypatch.setattr(clip_scan, "_write_motion_cache", lambda *a, **k: None)
        monkeypatch.setattr(clip_scan, "_active_scan_model", clip_scan._SCAN_MODEL)
        def ffmpeg(cmd, **_):
            for i in range(1, 5):
                Path(cmd[-1] % i).write_bytes(b"x")
        monkeypatch.setattr(clip_scan.subprocess, "run", ffmpeg)
        monkeypatch.setattr(clip_scan, "_sharpness", lambda p: 100.0)
        def run():
            seen.clear()
            clip_scan._score_clip_frames()
            return json.loads((tmp_path / "frame_scores.json").read_text())["clips"]
        (tmp_path / "frames").mkdir()
        for n in ("P-photo-001", "A-clip-000"):
            (tmp_path / "frames" / f"{n}_f0.jpg").write_bytes(b"1")
        got = run()
        assert set(got) == {"A-clip-000", "B-clip-000", "P-photo-001"} and len(seen) == 9
        assert got["P-photo-001"]["aes"] == [5.0]
        assert got["A-clip-000"]["t"] == [0.75, 2.25, 3.75, 5.25] and got["A-clip-000"]["dur"] == 6.0
        assert {n: len(e) for n, e in frame_store.load(tmp_path).items()} == {
            "A-clip-000": 4, "B-clip-000": 4, "P-photo-001": 1}
        assert run() == got and not seen
        (tmp_path / frame_store.NAME).unlink()          # scores from before the embeddings
        run()
        assert len(seen) == 9
        (cut / "B-clip-000.mp4").write_bytes(b"22")
        run()
        assert len(seen) == 4
        monkeypatch.setattr(clip_scan, "PROMPTS_HASH", "other")
        run()
        assert len(seen) == 9


# ── Chronology ───────────────────────────────────────────────────────────────

class TestChronology:
    DAY = 86400.0

    def test_apple_date_wins_over_export_date(self):
        from media_probe import epoch_from_tags, parse_creation_time
        export = {"creation_time": "2026-09-27T12:47:12.000000Z"}
        apple = {"com.apple.quicktime.creationdate": "2026-07-23T12:41:19+02:00"}
        assert epoch_from_tags({**export, **apple}) == parse_creation_time("2026-07-23T10:41:19Z")
        assert epoch_from_tags({**export, "com.apple.quicktime.creationdate": "?"}) == \
            epoch_from_tags(export) == parse_creation_time("2026-09-27T12:47:12Z")
        assert epoch_from_tags({}) is None

    def test_main_session(self):
        from music_driven import main_session
        dur = {"a": 10, "b": 10, "x": 50, "y": 50}.get
        day = self.DAY
        assert main_session({}, dur) == set()
        assert main_session({"a": 0, "b": day, "x": 2 * day, "y": 3 * day}, dur) == {"a", "b", "x", "y"}
        assert main_session({"a": 0, "b": 10, "x": 90 * day}, dur) == {"a", "b"}
        assert main_session({"a": 0, "b": 10, "x": 90 * day, "y": 90 * day + 5}, dur) == {"x", "y"}

    def test_outlier_has_no_place_on_the_time_axis(self, tmp_path, monkeypatch, capsys):
        p = _Project(tmp_path, monkeypatch, n=20)
        p.times = {f"S{i}": 1.79e9 + i * 600 for i in range(10)}
        p.times["S9"] += 60 * self.DAY
        for s in p.rows:                              # S9 is by far the best
            p.rows[s]["score"] = 0.9 if s.startswith("S9") else 0.5
        seq = p.run()
        norm = {s["scene"][:2]: s["clip_time_norm"] for s in seq}
        assert norm.pop("S9") is None and None not in norm.values()
        assert "S9.mp4" in capsys.readouterr().out


# ── One Build Timeline per project ───────────────────────────────────────────

class TestBuildLock:
    @pytest.fixture
    def build(self, tmp_path, monkeypatch):
        import asyncio
        from webapp.routers import jobs as rj
        self.job = type("J", (), {"log": [], "params": {}})()
        monkeypatch.setattr(rj, "jobs", {"t": self.job})
        self.gate, self.stopped, self.gone = asyncio.Event(), [], False
        async def inner(_):
            try:
                await self.gate.wait()
                if self.fail:
                    raise self.fail
                return {"sequence": []}
            except asyncio.CancelledError:
                self.stopped.append(True)
                raise
        self.fail = None
        monkeypatch.setattr(rj, "_preview_sequence_inner", inner)
        messages = [{"type": "http.request"}]
        async def receive():
            if messages:
                return messages.pop()
            if not self.gone:
                await asyncio.Event().wait()
            return {"type": "http.disconnect"}
        req = type("R", (), {"receive": staticmethod(receive)})()
        return lambda: rj.preview_sequence("t", req)

    def test_second_request_gets_409(self, build):
        import asyncio
        from fastapi import HTTPException
        async def go():
            first = asyncio.create_task(build())
            await asyncio.sleep(0)
            with pytest.raises(HTTPException) as e:
                await build()
            assert e.value.status_code == 409 and "already running" in e.value.detail
            self.gate.set()
            assert await first == {"sequence": []}
            assert await build() == {"sequence": []}           # free again
        asyncio.run(go())

    def test_released_after_error(self, build):
        import asyncio
        from fastapi import HTTPException
        self.fail = HTTPException(504, "timed out")
        self.gate.set()
        async def go():
            for _ in range(2):
                with pytest.raises(HTTPException) as e:
                    await build()
                assert e.value.status_code == 504
        asyncio.run(go())
        assert not self.job._timeline_building

    def test_closed_page_stops_the_build(self, build):
        import asyncio
        from fastapi import HTTPException
        self.gone = True
        with pytest.raises(HTTPException):
            asyncio.run(build())
        assert self.stopped == [True] and not self.job._timeline_building


class TestOfflineTokenizer:
    @pytest.mark.parametrize("missing", [True, False])
    def test_known_missing_config_is_not_asked_for(self, monkeypatch, missing):
        import huggingface_hub
        import open_clip
        import hf_policy
        monkeypatch.setattr(open_clip, "get_model_config", lambda n: (
            {"text_cfg": {"hf_tokenizer_name": "org/repo"}} if n == "sig" else {"text_cfg": {}}))
        monkeypatch.setattr(open_clip, "get_tokenizer", lambda n, **kw: (n, sorted(kw)))
        monkeypatch.setattr(huggingface_hub, "try_to_load_from_cache",
                            lambda *_: huggingface_hub._CACHED_NO_EXIST if missing else None)
        assert hf_policy.get_tokenizer("sig") == ("sig", ["config"] if missing else [])
        assert hf_policy.get_tokenizer("ViT-L-14") == ("ViT-L-14", [])


# ── Keyframe sampling ────────────────────────────────────────────────────────

class TestKeyframeSampling:
    def test_one_frame_per_interval_closest_to_its_middle(self):
        from media_probe import nearest_keyframes
        keys = [i * 0.534 for i in range(188)]                    # 100 s, Ace Pro 2 spacing
        got = nearest_keyframes(keys, 3.0, 100.0)
        assert len(got) == 33 and set(got) <= set(keys)
        for i, t in enumerate(got):
            assert i * 3 <= t < (i + 1) * 3
            assert abs(t - (i + 0.5) * 3) <= 0.267 + 1e-9

    @pytest.mark.parametrize("keys,interval,dur", [
        ([i * 1.06 for i in range(57)], 2.0, 60.0),                # over half + 5%
        ([0.0, 1.0, 4.0, 5.0], 3.0, 6.0),                          # one long gap
        ([2.0, 3.0, 4.0], 3.0, 5.0),                               # starts late
        ([0.0, 1.0], 3.0, 4.0),                                    # nothing at the end
        ([], 3.0, 9.0),
    ])
    def test_sparse_keyframes_are_refused(self, keys, interval, dur):
        from media_probe import nearest_keyframes
        assert nearest_keyframes(keys, interval, dur) is None

    @pytest.mark.parametrize("dur", [60.0, 60.9, 931.2, 3.0, 2.0])
    def test_keyframe_every_1001_ms_is_enough_for_2_s(self, dur):
        from media_probe import nearest_keyframes
        got = nearest_keyframes([i * 1.001 for i in range(int(dur / 1.001) + 1)], 2.0, dur)
        assert len(got) == max(1, int(dur / 2 + 0.5)) == len(set(got))
        assert all(i * 2 <= t < (i + 1) * 2 for i, t in enumerate(got))

    def test_keyframe_list_skips_other_packets(self, monkeypatch):
        import media_probe
        out = ("#tb 0: 1/600\n#codec_id 0: hevc\n"
               "0,  -21,    0, 10, 360905, 0x3499d314\n"
               "0,  -11,   40, 10,  48306, 0xa7f65be7, F=0x0\n"
               "0,  560,  600, 10, 360905, 0x3499d315, S=1, 4, 0x1\n")
        monkeypatch.setattr(media_probe.subprocess, "run",
                            lambda *a, **k: type("R", (), {"returncode": 0, "stdout": out})())
        assert media_probe.keyframe_times("x") == [0.0, 1.0]


# ── Fade without re-encoding the film ────────────────────────────────────────

class TestFadeFramePlan:
    @staticmethod
    def plan(*clips):
        """clips: (start in frames, frame count), each starting with a keyframe."""
        import pipeline
        from fractions import Fraction
        pts = [Fraction(s).limit_denominator(1000) + i for s, n in clips for i in range(n)]
        keys = [i == 0 for _, n in clips for i in range(n)]
        order = sorted(range(len(pts)), key=lambda i: (pts[i], i))
        assert order == list(range(len(pts))), "test films are in order"
        return pipeline._frame_plan(pts, keys)

    def test_exact_joins_keep_every_frame(self):
        drop, pos = self.plan((0, 5), (5, 5))
        assert drop == [] and pos == list(range(10))

    def test_gap_is_kept(self):
        assert self.plan((0, 5), (7, 3)) == ([], [0, 1, 2, 3, 4, 7, 8, 9])

    def test_overlap_drops_the_last_frame_of_a_clip_never_a_keyframe(self):
        # Every clip is a quarter of a frame early: the lag adds up to one drop.
        clips = [(0, 5)] + [(5 * i - i * 0.25 + 0.0, 5) for i in range(1, 9)]
        import pipeline
        from fractions import Fraction
        pts, keys = [], []
        for s, n in clips:
            for i in range(n):
                pts.append(max(Fraction(s) + i, pts[-1] if pts else Fraction(0)))
                keys.append(i == 0)
        drop, pos = pipeline._frame_plan(pts, keys)
        assert drop and all(i % 5 == 4 for i in drop)
        assert len(pos) == len(pts) - len(drop) and pos == sorted(set(pos))

    def test_falls_back_to_full_encode(self, monkeypatch, tmp_path):
        import asyncio
        import pipeline
        calls = []

        async def edges(*a):
            raise ValueError("no suitable keyframes")

        async def run(cmd):
            calls.append(cmd)
            return 0, ""
        monkeypatch.setattr(pipeline, "_fade_only_edges", edges)
        monkeypatch.setattr(pipeline, "_run", run)
        monkeypatch.setattr(pipeline, "_check_ffmpeg_stage", lambda *a: None)
        line = asyncio.run(pipeline._fade_highlight(
            tmp_path / "a.mp4", tmp_path / "b.mp4", 30.0, 1.0, "ffmpeg", "ffprobe", [], []))
        assert "whole film (no suitable keyframes)" in line
        assert "fade=t=in:st=0:d=1.0,fade=t=out:st=29.000:d=1.0" in " ".join(calls[0])


# ── The film ends with the music that is heard ───────────────────────────────

class TestMusicEnd:
    """Tracks are built from (seconds, start dB, end dB) pieces."""
    CARD = 3.0
    CASES = {
        "plays to the end": [(90, 0, 0)],
        "silence":          [(80, 0, 0), (10, -120, -120)],
        "fade":             [(80, 0, 0), (6, 0, -36), (4, -120, -120)],
        "long fade":        [(50, 0, 0), (40, 0, -40)],
        "quiet ending":     [(75, 0, 0), (12, -18, -18), (3, -120, -120)],
    }

    @staticmethod
    def track(monkeypatch, pieces):
        """Make ffmpeg "decode" the pieces as noise. None = decoding fails."""
        import subprocess
        import numpy as np
        real = subprocess.run
        if pieces is not None:
            db = np.concatenate([np.linspace(a, b, int(sec * 8000)) for sec, a, b in pieces])
            y = np.random.default_rng(1).normal(0, 0.2, len(db)) * 10 ** (db / 20)
            raw = y.astype(np.float32).tobytes()

        def run(cmd, *a, **k):
            if "f32le" not in cmd:
                return real(cmd, *a, **k)
            ok = pieces is not None
            return subprocess.CompletedProcess(cmd, 0 if ok else 1, raw if ok else b"", b"")
        monkeypatch.setattr(subprocess, "run", run)

    def end(self, monkeypatch, case, card=CARD, beats=()):
        import music_driven
        self.track(monkeypatch, self.CASES[case])
        return (music_driven.measure_music_end(Path("x.mp3")),
                music_driven.last_shot_end(Path("x.mp3"), 90.0, card, list(beats)))

    def test_track_without_silence_is_unchanged(self, monkeypatch):
        got, end = self.end(monkeypatch, "plays to the end", beats=[86.5, 87.2])
        assert got == (90.0, 90.0, 90.0) and end == 87.0

    def test_silence_after_a_sudden_stop(self, monkeypatch):
        (fade, audible, _), end = self.end(monkeypatch, "silence")
        assert audible == pytest.approx(80, abs=0.2) and audible - fade < 1
        assert end == pytest.approx(77, abs=0.2)       # the card fits before it

    def test_fade_carries_the_end_card(self, monkeypatch):
        (fade, audible, _), end = self.end(monkeypatch, "fade")
        assert fade == pytest.approx(80.3, abs=0.6)
        assert audible == pytest.approx(85, abs=0.3)
        assert end == fade

    def test_long_fade_shortens_the_film_by_8_s_at_most(self, monkeypatch):
        (fade, audible, _), end = self.end(monkeypatch, "long fade")
        assert audible == pytest.approx(80, abs=1.0)
        assert audible - fade == pytest.approx(8, abs=0.11) and end == fade

    def test_quiet_ending_is_not_a_fade(self, monkeypatch):
        (fade, audible, _), end = self.end(monkeypatch, "quiet ending")
        assert audible == pytest.approx(87, abs=0.2) and audible - fade < 1
        assert end == pytest.approx(84, abs=0.2)

    def test_without_cards_the_film_ends_with_the_sound(self, monkeypatch):
        for case in ("fade", "silence", "quiet ending"):
            (_, audible, _), end = self.end(monkeypatch, case, card=0.0, beats=range(90))
            assert end == audible

    def test_beat_within_a_second_is_used(self, monkeypatch):
        (fade, audible, _), _ = self.end(monkeypatch, "fade")
        assert self.end(monkeypatch, "fade", beats=[fade - 5, fade - 0.8])[1] == fade - 0.8
        assert self.end(monkeypatch, "fade", beats=[fade - 1.2])[1] == fade
        # Never so late that the card would outlast the music.
        latest = self.end(monkeypatch, "silence")[1]
        assert self.end(monkeypatch, "silence", beats=[latest + 0.2, latest - 0.9])[1] == latest - 0.9

    def test_unmeasurable_track_uses_the_file_length(self, monkeypatch, capsys):
        import music_driven
        self.track(monkeypatch, None)
        assert music_driven.last_shot_end(Path("x"), 90.0, 3.0, []) == 87.0
        self.track(monkeypatch, [(90, -120, -120)])
        assert music_driven.last_shot_end(Path("x"), 90.0, 3.0, []) == 87.0
        assert capsys.readouterr().out.count("could not be measured") == 2

    def project(self, tmp_path, monkeypatch, case, extra=""):
        self.track(monkeypatch, self.CASES[case])
        music = _music(n=160)                       # beats every 0.5 s, up to 79.5 s
        music["duration"] = 90.0
        return _Project(tmp_path, monkeypatch, music=music, config=(
            "[music_driven]\ndedup_similarity = 0\n"
            f"[intro_outro]\nduration = {self.CARD}\n{extra}"))

    @pytest.mark.parametrize("extra,card,end", [
        ("", 3.0, 79.5), ("[job]\nno_intro = true\n", 0.0, 85.0)])
    def test_dry_run_stops_there(self, tmp_path, monkeypatch, extra, card, end):
        import json
        p = self.project(tmp_path, monkeypatch, "fade", extra)
        seq = p.run()
        saved = json.loads((p.auto / "preview_sequence.json").read_text())
        assert saved["last_shot"]["end"] == pytest.approx(end, abs=0.3)
        shots = sum(s["duration"] for s in seq)
        assert saved["music_ss"] + card + shots == pytest.approx(saved["last_shot"]["end"], abs=0.1)

    @pytest.mark.parametrize("built", [True, False])
    def test_saved_sequence_stops_there_too(self, tmp_path, monkeypatch, built):
        import json
        import music_driven
        # Two thirds of this file are silent: far more than a 10% cut.
        self.track(monkeypatch, [(30, 0, 0), (60, -120, -120)])
        monkeypatch.setattr(music_driven, "_probe_clip_duration", lambda *a: 90.0)
        auto = tmp_path / "_autoframe"
        auto.mkdir()
        (tmp_path / "config.ini").write_text(f"[intro_outro]\nduration = {self.CARD}\n")
        data = {"sequence": [{"scene": f"s{i}", "duration": 3.0} for i in range(28)], "music_ss": 0.5}
        if built:
            data["last_shot"] = {"music": "song.mp3", "end": 26.5}
        (auto / "preview_sequence.json").write_text(json.dumps(data))
        got = []
        monkeypatch.setattr(music_driven, "render", lambda edit, *a, **k: got.extend(edit))
        music_driven.assemble(tmp_path, Path("song.mp3"), use_saved_sequence=True)
        shots = sum(s["duration"] for s in got)
        assert 0.5 + self.CARD + shots == pytest.approx(26.5 if built else 27.0, abs=0.25)

    def test_webapp_keeps_the_boundary_when_the_timeline_is_saved(self, tmp_path):
        import json
        from webapp.routers.jobs import _saved_music_sync
        f = tmp_path / "preview_sequence.json"
        assert _saved_music_sync(f) == {"music_ss": 0.0}
        sync = {"music_ss": 0.52, "last_shot": {"music": "a", "end": 310.9}}
        f.write_text(json.dumps({"sequence": [], **sync}))
        assert _saved_music_sync(f) == sync


# ── Music mix over joined shots ──────────────────────────────────────────────

@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs ffmpeg")
class TestMusicMix:
    """Eight 1 s shots whose AAC is longer than their picture, joined by copy."""
    SR, SHOTS, SS = 48000, 8, 0.5

    def ff(self, *args):
        import subprocess
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], capture_output=True)
        assert r.returncode == 0, r.stderr.decode()
        return r.stdout

    def film(self, tmp_path):
        lines = []
        for i in range(self.SHOTS):
            f = tmp_path / f"s{i}.mp4"
            # 5 ms burst at the start of each shot; sound 0.1 s too long
            self.ff("-f", "lavfi", "-i", "color=s=64x64:r=30:d=1", "-f", "lavfi", "-i",
                    f"aevalsrc='0.8*sin(2*PI*3000*t)*between(t,0.3,0.305)':s={self.SR}:d=1.1",
                    "-c:v", "mpeg4", "-c:a", "aac", f)
            lines += [f"file '{f}'", "duration 1.0"]
        (tmp_path / "l.txt").write_text("\n".join(lines))
        self.ff("-f", "concat", "-safe", "0", "-i", tmp_path / "l.txt", "-c", "copy",
                tmp_path / "film.mp4")
        # One burst every second of the track
        self.ff("-f", "lavfi", "-i",
                f"aevalsrc='0.8*sin(2*PI*1000*t)*lt(mod(t,1),0.005)':s={self.SR}:d=20",
                tmp_path / "music.wav")
        return tmp_path / "film.mp4"

    def bursts(self, tmp_path, cam_vol, music_vol):
        """Times of the bursts in the mix, as its timestamps say."""
        import subprocess
        import numpy as np
        import pipeline
        out = tmp_path / "out.mp4"
        r = subprocess.run(pipeline._music_mix_cmd(
            "ffmpeg", self.film(tmp_path), str(tmp_path / "music.wav"), out,
            float(self.SHOTS), self.SS, music_vol, cam_vol, 30.0, 1.0), capture_output=True)
        assert r.returncode == 0, r.stderr.decode()
        pts = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                              "packet=pts_time", "-of", "csv=p=0", out],
                             capture_output=True, text=True).stdout.replace(",", "").split()
        steps = np.diff([float(t) for t in pts])
        assert steps.min() > 0.0205                       # sample count = playback time
        y = np.frombuffer(self.ff("-i", out, "-vn", "-ac", "1", "-f", "f32le", "-"), np.float32)
        loud = np.flatnonzero(np.abs(y) > 0.2) / self.SR
        return [t for i, t in enumerate(loud) if i == 0 or t - loud[i - 1] > 0.1]

    @pytest.mark.parametrize("cam_vol", [0.001, 0.0])
    def test_music_keeps_its_own_time(self, tmp_path, cam_vol):
        got = self.bursts(tmp_path, cam_vol, 1.0)
        assert got == pytest.approx([i + 0.5 for i in range(self.SHOTS)], abs=0.005)

    def test_camera_sound_stays_with_the_picture(self, tmp_path):
        got = self.bursts(tmp_path, 1.0, 0.0)
        assert got == pytest.approx([i + 0.3 for i in range(self.SHOTS)], abs=0.05)


# ── Cuts exactly on the beat ─────────────────────────────────────────────────

needs_ffmpeg = pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs ffmpeg")


def _ff(*args):
    import subprocess
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], capture_output=True)
    assert r.returncode == 0, r.stderr.decode()
    return r.stdout


def _phone_recording(path, tracks="sound spatial", turned=False):
    """A recording like an iPhone's. ffmpeg cannot write apac, so an AAC track gets its name."""
    tracks = tracks.split()
    _ff("-f", "lavfi", "-i", "testsrc2=s=64x36:r=30:d=2", "-f", "lavfi", "-i", "sine=1000:d=2:r=48000", "-map", "0:v",
        *sum((["-map", "1:a"] for _ in tracks), []), *sum((["-disposition:a", "0"] for _ in tracks[:1]), []),
        *sum(([f"-disposition:a:{i}", "default"] for i, t in enumerate(tracks) if t == "spatial"), []),
        "-c:v", "libx264", "-c:a", "aac", "-f", "mp4", path)
    if turned:
        _ff("-display_rotation", "90", "-i", path, "-map", "0", "-c", "copy", "-f", "mp4", path.with_name("t.mov"))
        path.with_name("t.mov").replace(path)
    head, *entries = path.read_bytes().split(b"mp4a")
    assert len(entries) == len(tracks)
    path.write_bytes(head + b"".join(b"apac" + e.replace(b"esds", b"free", 1) if t == "spatial" else b"mp4a" + e
                                     for t, e in zip(tracks, entries)))


def _streams(path):
    import subprocess
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0", path],
                         capture_output=True, text=True).stdout
    return out.split()


@needs_ffmpeg
class TestPhoneSound:
    CUT = ["-c:v", "libx264", "-c:a", "aac"]

    @pytest.mark.parametrize("tracks, sound", [("sound spatial", ["aac"]), ("spatial sound", ["aac"]),
                                               ("spatial", []), ("", []), ("sound", ["aac"])])
    def test_a_recording_is_cut_with_the_sound_it_has(self, tmp_path, tracks, sound):
        from media_probe import picture_and_sound
        src, out = tmp_path / "IMG_1.mov", tmp_path / "clip.mp4"
        _phone_recording(src, tracks)
        for codecs in (self.CUT, ["-c", "copy"]):
            _ff("-i", src, *picture_and_sound(src), *codecs, out)
            assert _streams(out) == ["h264,64,36", *sound]
        if "sound" in tracks:
            assert np.abs(np.frombuffer(_ff("-i", out, "-f", "s16le", "-"), np.int16)).max() > 1000

    def test_the_scan_cuts_it_the_right_way_up(self, tmp_path, clip_scan, monkeypatch):
        """The very command of the scan; only the NVIDIA parts are swapped, tests have no card."""
        run = clip_scan.subprocess.run

        def without_a_card(cmd, **k):
            swap = {"h264_nvenc": "libx264", "-cq:v": "-crf", "p4": "fast"}
            cmd = [swap.get(c, c) for c in cmd]
            if "-hwaccel" in cmd:
                del cmd[(i := cmd.index("-hwaccel")):i + 2]
            return run(cmd, **k)
        monkeypatch.setattr(clip_scan.subprocess, "run", without_a_card)
        for tracks, sound in (("sound spatial", ["aac"]), ("", [])):
            src = tmp_path / f"{len(tracks)}.mov"
            _phone_recording(src, tracks, turned=True)
            assert clip_scan._extract_clip(src, 0.5, 1.0, tmp_path / "c.mp4")
            assert _streams(tmp_path / "c.mp4") == ["h264,36,64", *sound]

    def test_every_place_that_cuts_recordings_asks(self):
        src = Path(__file__).resolve().parent.parent / "src"
        uses = {f: (src / f).read_text().count("*picture_and_sound(") for f in ("clip_scan.py", "pipeline.py", "make_shorts.py")}
        assert uses == {"clip_scan.py": 1, "pipeline.py": 3, "make_shorts.py": 1}


def _packet_times(path):
    import subprocess
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                          "packet=pts_time", "-of", "csv=p=0", path], capture_output=True, text=True).stdout
    return [float(t) for t in out.replace(",", "").split()]


def _brightness(path):
    import numpy as np
    return np.frombuffer(_ff("-i", path, "-an", "-fps_mode", "passthrough", "-vf", "scale=8:8,format=gray",
                             "-f", "rawvideo", "-"), np.uint8).reshape(-1, 64).mean(1)


def _cuts(path):
    y = _brightness(path) > 128
    return [i for i in range(1, len(y)) if y[i] != y[i - 1]]


def _bursts(path):
    import numpy as np
    y = np.frombuffer(_ff("-i", path, "-vn", "-ac", "1", "-ar", "48000", "-f", "f32le", "-"), np.float32)
    loud = np.flatnonzero(np.abs(y) > 0.2) / 48000
    return [t for i, t in enumerate(loud) if i == 0 or t - loud[i - 1] > 0.1]


class TestSnapFrames:
    def test_boundaries_never_drift(self):
        from media_probe import snap_frames
        durs = [0.62, 1.24, 1.86, 2.48, 0.31] * 40
        for fps in (30, 60):
            frames, t, n = snap_frames(durs, fps), 0.0, 0
            for d, f in zip(durs, frames):
                t, n = t + d, n + f
                assert abs(n / fps - t) <= 0.5 / fps + 1e-9

    @needs_ffmpeg
    @pytest.mark.parametrize("src_fps,src_sec", [(30, 3), (60, 3), (50, 1.4)])
    def test_filter_gives_exactly_the_frames(self, src_fps, src_sec):
        from media_probe import exact_frames
        raw = _ff("-f", "lavfi", "-i", f"testsrc=s=8x8:r={src_fps}:d={src_sec}",
                  "-vf", f"{exact_frames(60, 89)},format=gray", "-f", "rawvideo", "-")
        assert len(raw) == 89 * 64


@needs_ffmpeg
class TestExactFilm:
    """Black and white shots with a 5 ms beep 0.2 s into each one, and a black photo,
    whose picture parameters differ from the shots."""
    DURS = [0.62, 0.47, 0.93, 0.62, 1.01, 0.55]
    PHOTO = 2

    @pytest.fixture
    def film(self, tmp_path):
        import music_driven
        edit = []
        for i, d in enumerate(self.DURS):
            src = tmp_path / f"c{i}.mp4"
            _ff("-f", "lavfi", "-i", f"color=c={('black', 'white')[i % 2]}:s=64x36:r={(60, 30)[i % 3 == 0]}:d=3",
                "-f", "lavfi", "-i", "aevalsrc='0.8*sin(2*PI*3000*t)*between(t,1.2,1.205)':s=48000:d=3",
                "-pix_fmt", "yuv420p", src)
            edit.append({"scene": src.stem, "clip_path": str(src), "clip_ss": 1.0, "duration": d})
        photo, out = tmp_path / "photo.jpg", tmp_path / "film.mp4"
        _ff("-f", "lavfi", "-i", "color=c=black:s=64x36", "-frames:v", "1", photo)
        edit[self.PHOTO] = {"type": "photo", "path": str(photo), "duration": self.DURS[self.PHOTO]}
        music_driven.render(edit, tmp_path / "none", 0.0, out, "ffmpeg", nvenc=False, resolution="64:36")
        return out

    def starts(self):
        return [sum(self.DURS[:i]) for i in range(len(self.DURS))]

    def check(self, path, card):
        t = _packet_times(path)
        assert t == pytest.approx([i / 60 for i in range(len(t))], abs=1e-4)      # no gap, no overlap
        cuts = [i / 60 for i in _cuts(path)]
        want = [card + s for s in self.starts()[1:]]
        assert [min(cuts, key=lambda c: abs(c - w)) for w in want] == pytest.approx(want, abs=0.0084)
        assert _bursts(path) == pytest.approx(
            [card + s + 0.2 for i, s in enumerate(self.starts()) if i != self.PHOTO], abs=0.02)

    def test_highlight(self, film):
        self.check(film, 0.0)
        assert len(_packet_times(film)) == round(sum(self.DURS) * 60)

    def test_sound_stays_with_a_picture_that_starts_later(self, tmp_path):
        import music_driven
        src, out = tmp_path / "late.mkv", tmp_path / "film.mp4"
        # The beep belongs to the frame 0.3 s after the first one.
        _ff("-itsoffset", "0.0667", "-f", "lavfi", "-i", "testsrc=s=64x36:r=30:d=3", "-f", "lavfi", "-i",
            "aevalsrc='0.8*sin(2*PI*3000*t)*between(t,0.3667,0.3717)':s=48000:d=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", src)
        assert music_driven._picture_start(str(src)) == pytest.approx(1 / 15, abs=0.002)
        music_driven.render([{"scene": "a", "clip_path": str(src), "clip_ss": 0.0, "duration": 1.0}],
                            tmp_path / "none", 0.0, out, "ffmpeg", nvenc=False, resolution="64:36")
        assert _bursts(out) == pytest.approx([0.3], abs=0.01)

    @pytest.mark.parametrize("whole", [False, True])
    def test_with_cards(self, film, tmp_path, monkeypatch, whole):
        import asyncio
        import pipeline
        from fractions import Fraction
        if whole:
            async def edges(*a):
                raise ValueError("forced")
            monkeypatch.setattr(pipeline, "_fade_only_edges", edges)
        for card in ("intro", "outro"):
            _ff("-f", "lavfi", "-i", "color=c=black:s=64x36:r=60:d=1", "-pix_fmt", "yuv420p",
                "-bf", "0", tmp_path / f"{card}.mp4")
        faded, out = tmp_path / "faded.mp4", tmp_path / "final.mp4"
        dur = round(sum(self.DURS) * 60) / 60

        async def go():
            line = await pipeline._fade_highlight(film, faded, dur, 0.1, "ffmpeg", "ffprobe",
                                                  ["-c:v", "libx264", "-pix_fmt", "yuv420p"], [])
            await pipeline._join_cards(tmp_path / "intro.mp4", faded, tmp_path / "outro.mp4", film, out,
                                       Fraction(1), "ffmpeg", "ffprobe")
            return line
        assert ("whole film" in asyncio.run(go())) == whole
        self.check(out, 1.0)
        assert len(_packet_times(out)) == round(sum(self.DURS) * 60) + 120
        _ff("-xerror", "-i", out, "-f", "null", "-")


# ── Studio preview ───────────────────────────────────────────────────────────

class TestPreviewTiming:
    def job(self, tmp_path, no_intro=""):
        import json
        (tmp_path / "config.ini").write_text(f"[intro_outro]\nduration = 3\n{no_intro}")
        clip = tmp_path / "a.mp4"
        clip.touch()
        durs = [1.24, 0.62, 1.86] * 50
        (tmp_path / "preview_sequence.json").write_text(json.dumps(
            {"music": "", "music_ss": 0.52,
             "sequence": [{"clip_path": str(clip), "clip_ss": 0, "duration": d} for d in durs]}))
        return durs, type("Job", (), {"params": {"work_dir": str(tmp_path)},
                                      "auto_dir": lambda self: tmp_path})()

    def test_shots_have_whole_frames_without_drift(self, tmp_path):
        import re
        from webapp.routers import jobs
        durs, job = self.job(tmp_path)
        parts = jobs._build_preview_inputs(job)["filter_parts"][:-1]
        frames = [int(re.search(r"end_frame=(\d+)", p).group(1)) for p in parts]
        assert all(abs(sum(frames[:i]) / 30 - sum(durs[:i])) <= 1 / 30 for i in range(len(durs) + 1))

    @pytest.mark.parametrize("no_intro,start", [("", 3.52), ("[job]\nno_intro = true\n", 0.52)])
    def test_music_starts_where_the_film_has_it_at_the_first_shot(self, tmp_path, no_intro, start):
        from webapp.routers import jobs
        _, job = self.job(tmp_path, no_intro)
        assert jobs._build_preview_inputs(job)["music_ss"] == pytest.approx(start)


# ── Shorts from cameras with different frame rates ───────────────────────────

class TestShortRates:
    def test_same_rate_leaves_the_graph_alone(self):
        import make_shorts
        graph, _ = make_shorts.build_xfade_graph(3, 1.5, ["fade", "fade"], 0.2)
        assert graph.startswith("[0:v][1:v]xfade") and "fps=" not in graph

    @needs_ffmpeg
    def test_mixed_rates_join(self, tmp_path):
        import make_shorts
        clips = []
        for i, fps in enumerate(("30", "60", "30000/1001")):
            clips.append(tmp_path / f"{i}.mp4")
            _ff("-f", "lavfi", "-i", f"testsrc=s=64x64:r={fps}:d=1.5", "-pix_fmt", "yuv420p", clips[-1])
        assert make_shorts.common_rate(clips[:1] * 2) == ""
        rate = make_shorts.common_rate(clips)
        assert rate == "60/1"
        graph, out = make_shorts.build_xfade_graph(3, 1.5, ["fade", "fade"], 0.2, rate)
        _ff(*[a for c in clips for a in ("-i", c)], "-filter_complex", graph, "-map", out, tmp_path / "s.mp4")
        assert len(_packet_times(tmp_path / "s.mp4")) == pytest.approx(4.1 * 60, abs=2)


# ── Places, taste (round 11) ─────────────────────────────────────────────────

def _spot(camera, time, pos=None, view=None):
    import numpy as np
    return {"camera": camera, "time": time, "pos": pos, "view": None if view is None else np.array(view, float)}


class TestSamePlace:
    A, NEAR, FAR = (60.0, 7.0), (60.001, 7.0), (60.1, 7.0)

    def same(self, *shots):
        import edit_plan
        return edit_plan.same_place(list(shots), {"phone"})

    def test_position_decides_when_known(self):
        s = self.same(_spot("helmet", 0, self.A), _spot("back", 9000, self.NEAR), _spot("helmet", 5, self.FAR))
        assert s[0, 1] and s[1, 0] and not s[0, 2] and not s[0, 0]

    def test_alike_from_a_little_further_is_the_same_view(self):
        km = (60.02, 7.0)
        s = self.same(_spot("a", 0, self.A, [1, 0]), _spot("a", 900, km, [1, 0]),
                      _spot("a", 900, km, [0, 1]), _spot("a", 0, self.FAR, [1, 0]))
        assert s[0, 1] and not s[0, 2] and not s[0, 3]

    def test_time_decides_without_position(self):
        s = self.same(_spot("a", 0), _spot("b", 50), _spot("b", 200), _spot(None, 300), _spot("phone", 600))
        assert s[0, 1] and not s[0, 2] and s[3, 4] and not s[2, 3]
        assert not self.same(_spot(None, None), _spot(None, None)).any()

    def test_place_twice_at_most_and_a_minute_apart(self):
        import edit_plan
        t = TestPlanFilm()
        clips = t.day(120)
        spots = [_spot(c["camera"], c["time"], (60 + i // 3, 7.0)) for i, c in enumerate(clips)]
        same = edit_plan.same_place(spots, set())
        for c in clips:
            c["q"] = c["q"] * 0.4 + (0.6 if int(c["scene"][1:]) // 3 == 9 else 0)   # one place is the best
        film = t.plan(t.slots(20), clips, same=same)
        at = {}
        for i, c in enumerate(film):
            at.setdefault(int(c["scene"][1:]) // 3, []).append(i * 4.0)
        assert max(map(len, at.values())) <= edit_plan.PLACE_SHOTS
        assert all(b - a >= edit_plan.PLACE_GAP_SEC for v in at.values() for a, b in zip(v, v[1:]))

    def test_uniform_camera_gets_a_quarter(self):
        t = TestPlanFilm()
        clips = t.day(160)
        for c in clips:
            c["q"] = c["q"] * 0.4 + (0.6 if c["camera"] == "back" else 0)
        cams = [c["camera"] for c in t.plan(t.slots(24), clips, uniform={"back"}, rounds=None)]
        assert 0 < cams.count("back") <= 6
        assert "helmet helmet helmet helmet" not in " ".join(cams)

    def test_photos_of_one_view_go_far_apart(self):
        import numpy as np
        import edit_plan
        ev = [{"kind": "photo", "name": n, "want": w, "time": t} for n, w, t in
              (("a", 100.0, 1000), ("b", 101.0, 1010), ("other", 100.0, 5000))]
        same = np.zeros((3, 3), bool)
        same[0, 1] = same[1, 0] = True
        edit_plan.spread_places(ev, same, 10.0, 220.0, {})
        assert ev[1]["want"] - ev[0]["want"] >= 2 * edit_plan.PLACE_GAP_SEC - 1
        assert ev[2]["want"] == 100.0 and "within" not in ev[2]

    def test_place_of_the_opening_comes_back_after_a_minute(self):
        import numpy as np
        import edit_plan
        ev = [{"kind": "photo", "name": "a", "want": 20.0, "time": 1000}]
        edit_plan.spread_places(ev, np.zeros((1, 1), bool), 10.0, 220.0, {0: 5.0})
        assert ev[0]["want"] >= 5 + edit_plan.PLACE_GAP_SEC

    def test_opening_leaves_out_a_place_with_two_photos(self):
        import numpy as np
        import edit_plan
        clips = [_clip(f"c{i}", "helmet", time=i * 9000.0) for i in range(6)]
        for i, c in enumerate(clips):
            c |= {"aes_t": np.full(len(c["q_t"]), 5.0 + (i == 2)), "upright": False, "static": False}

        def first():
            return edit_plan.choose_opening([4.0], clips, [], set(), set(), 0.4)[0]["clip"]["scene"]
        assert first() == "c2"
        clips[2]["crowded"] = True
        assert first() != "c2"


class TestHdr:
    def info(self, monkeypatch, transfer):
        import picture
        monkeypatch.setattr(picture, "picture_info", lambda *a, **k: (320, 180, f"yuv420p10le tv bt2020{transfer}"))
        return picture.sdr_vf("x.mov")

    def test_only_hdr_is_converted(self, monkeypatch):
        assert "tonemapx" in self.info(monkeypatch, " hdr") and self.info(monkeypatch, "") == ""

    def test_probe_recognises_hlg_and_pq(self, tmp_path):
        import subprocess
        import picture
        for transfer, hdr in (("arib-std-b67", True), ("smpte2084", True), ("bt709", False)):
            f = tmp_path / f"{transfer}.mov"
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=64x64:d=0.2", "-vf",
                 f"format=yuv420p10le,setparams=color_trc={transfer}:color_primaries=bt2020:colorspace=bt2020nc",
                 "-c:v", "libx264", str(f)], capture_output=True)
            if r.returncode:
                pytest.skip("no 10-bit x264 here")
            assert bool(picture.sdr_vf(str(f))) is hdr


@pytest.fixture
def taste_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AUTOEDIT_DATA", str(tmp_path))
    return tmp_path / "taste"


def _taste_clip(cid, project="/p", source="s", time=None, q=0.5, camera="helmet"):
    return {"id": cid, "project": project, "scene": cid, "camera": camera, "source": source,
            "ss": 0.0, "q": q, "dur": 4.0, "motion": 5.0, "time": time}


class TestTasteStore:
    def pairs(self, home, n=3):
        import taste
        for i in range(1, n + 1):
            taste.append_line(home / "pairs.jsonl", {"id": i, "a": f"a{i}", "b": f"b{i}"})

    def test_rate_undo_and_come_back(self, taste_home):
        import taste
        self.pairs(taste_home)
        taste.rate(1, "a")
        taste.rate(2, "same")
        with pytest.raises(ValueError):
            taste.rate(2, "b")                          # already rated
        with pytest.raises(ValueError):
            taste.rate(9, "b")
        assert taste.undo() == 2 and [p["id"] for p in taste.waiting(taste.ratings())] == [2, 3]
        taste.rate(2, "b")
        assert taste.ratings() == {1: "a", 2: "b"}      # read from disk every time
        assert taste.undo() == 2 and taste.undo() == 1 and taste.undo() is None

    def test_line_cut_off_by_a_restart(self, taste_home):
        import taste
        self.pairs(taste_home)
        taste.rate(1, "a")
        with open(taste_home / "ratings.jsonl", "a") as f:
            f.write('{"pair": 2, "cho')
        taste.rate(3, "b")
        assert taste.ratings() == {1: "a", 3: "b"}

    def _pool(self, monkeypatch, n=60, projects=4):
        import taste
        pool = object.__new__(taste.Pool)
        pool.marked, pool._info = {}, {}
        pool.clips = {Path(f"/p{p}"): [
            {"project": f"/p{p}", "scene": f"p{p}c{i}", "path": "", "camera": "ab"[i % 2], "source": f"s{i}",
             "duration": 8.0, "ss": 0.0, "q": 0.5, "better": i % 4 < 2, "mark": None, "offset": 0.0}
            for i in range(n)] for p in range(projects)}
        monkeypatch.setattr(taste.Pool, "info", lambda s, p: {
            "times": {f"s{i}": 1e6 + i * 1000.0 for i in range(n)}, "looks": {}, "config": None})
        serial = iter(range(10 ** 6))
        monkeypatch.setattr(taste, "_cut", lambda c, info, film=True: _taste_clip(
            f"{next(serial):016x}", c["project"], c["source"], c["time"], c["q"]) | {"scene": c["scene"]})
        return pool

    def test_drawing_pairs(self, taste_home, monkeypatch):
        import collections
        import taste
        taste.prepare(self._pool(monkeypatch), 100, weak=False)
        pairs = taste.read_lines(taste_home / "pairs.jsonl")
        clips = {c["id"]: c for c in taste.read_lines(taste_home / "clips.jsonl")}
        assert [p["id"] for p in pairs] == list(range(1, 101))
        again = [p for p in pairs if "repeats" in p]
        assert [p["id"] for p in again] == [20, 40, 60, 80, 100]
        for p in again:
            first = pairs[p["repeats"] - 1]
            assert (p["a"], p["b"]) == (first["b"], first["a"]) and 6 < p["id"] - first["id"] < 20
        shown = collections.Counter((clips[p[k]]["project"], clips[p[k]]["scene"]) for p in pairs for k in "ab")
        assert max(shown.values()) <= 3
        new = [(clips[p["a"]], clips[p["b"]]) for p in pairs if "repeats" not in p]
        assert 0.4 < sum(a["project"] == b["project"] for a, b in new) / len(new) < 0.8
        assert not any(taste.neighbours(a, b) for a, b in new)
        assert not any(set(p) - {"id", "a", "b", "repeats"} for p in pairs)

    def test_preparing_stops_when_asked(self, taste_home, monkeypatch):
        import taste
        asked = iter([False, False, True])
        taste.prepare(self._pool(monkeypatch), 50, stop=lambda: next(asked), weak=False)
        assert len(taste.read_lines(taste_home / "pairs.jsonl")) == 2

    def test_which_clips(self, tmp_path):
        import json
        import taste
        root = tmp_path / "2026" / "day"
        auto = root / "_autoframe"
        (auto / "autocut").mkdir(parents=True)
        (root / "inner" / "_autoframe").mkdir(parents=True)
        rows = {"A-clip-001": 100, "A-clip-002": 100, "A-clip-003": 5, "A-clip-004": 100, "P-photo-001": 100,
                "highlight-scene-001": 100, "A-clip-005": 100}
        for s in rows:
            (auto / "autocut" / f"{s}.mp4").write_bytes(b"x")
        (auto / "scene_scores.csv").write_text("scene,score,aesthetic_score,avg_brightness,offset_sec\n" + "".join(
            f"{s},0.2,5,{b},0\n" for s, b in rows.items()))
        (auto / "camera_sources.csv").write_text("source,camera\nA,helmet\n")
        (auto / "duration_cache.json").write_text(json.dumps(
            {f"{s}.mp4": 2.0 if s == "A-clip-004" else 8.0 for s in rows}))
        (auto / "manual_overrides.json").write_text('{"A-clip-002": "ban"}')
        assert taste.projects(tmp_path) == [root]
        assert {c["scene"]: c["mark"] for c in taste.project_clips(root)} == {
            "A-clip-001": None, "A-clip-002": "ban", "A-clip-005": None}


class TestTasteEndpoints:
    def test_answers_and_pause(self, taste_home, monkeypatch):
        import json
        from fastapi import HTTPException
        from webapp.routers import taste as rt
        monkeypatch.setattr(rt, "_wake", lambda: None)
        TestTasteStore().pairs(taste_home, 6)
        assert rt.taste_rate({"pair": 1, "choice": "b"})["rated"] == 1
        with pytest.raises(HTTPException):
            rt.taste_rate({"pair": 1, "choice": "b"})
        state = rt.taste_undo()
        assert state["rated"] == 0 and [p["id"] for p in state["next"]] == [1, 2, 3, 4, 5]
        assert set(state["next"][0]) == {"id", "a", "b"}            # nothing to be swayed by
        assert "/data" not in json.dumps(state)
        job = type("J", (), {"status": "running", "shorts_running": False})()
        monkeypatch.setitem(rt.jobs, "t", job)
        assert rt._busy() and rt.taste_state()["paused"]
        job.status = "done"
        job.shorts_running = True
        assert rt._busy()
        assert not rt.taste_settings({"enabled": False})["enabled"]
        for bad in ("../../etc", "a" * 16, "x"):
            with pytest.raises(HTTPException):
                rt.taste_clip(bad)

    def test_training_needs_ratings(self, taste_home):
        import asyncio
        from fastapi import HTTPException
        from webapp.routers import taste as rt
        with pytest.raises(HTTPException):
            asyncio.run(rt.taste_train())


class TestTasteModel:
    def rated(self, n, taste_of, seed=0, dim=24):
        import numpy as np
        rnd = np.random.default_rng(seed)
        w = rnd.normal(size=dim)
        clips, scored, pairs, done = {}, {}, [], {}
        for i in range(1, n + 1):
            for k in "ab":
                cid = f"{k}{i}"
                clips[cid] = _taste_clip(cid, time=len(clips) * 1000.0, q=float(rnd.random()))
                e = rnd.normal(size=dim)
                scored[cid] = {"emb": np.stack([e, e]), "clip": [0.1, 0.1], "aes": [5.0, 5.0], "sharp": [9.0, 9.0]}
            pairs.append({"id": i, "a": f"a{i}", "b": f"b{i}"})
            d = (scored[f"a{i}"]["emb"][0] - scored[f"b{i}"]["emb"][0]) @ w
            done[i] = str(rnd.choice(["a", "b"])) if taste_of == "random" else "a" if d + rnd.logistic() > 0 else "b"
        return clips, scored, done, pairs

    def test_learns_a_known_taste_and_rejects_noise(self, monkeypatch):
        import taste_model as m
        monkeypatch.setattr(m, "_ROUNDS", 1)
        model, r = m.train(*self.rated(150, "known"), [], report=lambda s: None)
        assert r["accepted"] and r["model"] > 0.75 > r["present"]
        _, r = m.train(*self.rated(150, "random"), [], report=lambda s: None)
        assert not r["accepted"] and 0.3 < r["model"] < 0.65

    def test_neighbours_of_tested_clips_are_not_trained_on(self):
        import numpy as np
        import taste_model as m
        clips, scored, done, pairs = self.rated(12, "known")
        clips["a2"]["time"] = clips["b7"]["time"] + 60                 # same place
        both = {c: {**clips[c], **scored[c]} for c in clips}
        data = m.Data(both, [(p["a"], p["b"], 1.0, False) for p in pairs] + [("b3", "a3", 0.0, True)], [("a4", "b9")])
        rows = np.arange(14)
        assert 6 not in data.train_on(rows, np.array([1]))              # neighbour of a2
        assert 12 not in data.train_on(rows, np.array([2]))             # the repeat
        assert 13 not in data.train_on(rows, np.array([3]))             # weak pair with the same clip
        assert 5 in data.train_on(rows, np.array([1]))

    def test_rating_frames_matches_the_fit(self):
        import numpy as np
        import taste_model as m
        clips, scored, done, pairs = self.rated(60, "known")
        both = {c: {**clips[c], **scored[c]} for c in clips}
        data = m.Data(both, [(p["a"], p["b"], float(done[p["id"]] == "a"), False) for p in pairs], [])
        w_emb, w_raw, how = m.final(data)
        model = {"w_emb": w_emb, "w_raw": w_raw, "emb_mean": data.emb_mean, "emb_size": data.emb_size,
                 "raw_mean": data.raw_mean, "raw_size": data.raw_size}
        diff = [m.rate_with(model, both[p["a"]]).mean() - m.rate_with(model, both[p["b"]]).mean() for p in pairs]
        assert np.allclose(diff, data.predict(np.arange(60), np.arange(60), how), atol=0.02)

    def test_when_it_is_used(self, taste_home):
        import numpy as np
        import taste
        import taste_model as m
        assert m.in_use("x") == (None, "no model yet")
        taste_home.mkdir(parents=True)

        def save(accepted):
            np.savez(taste_home / "model.npz", accepted=accepted, backbone="x")
        save(False)
        assert m.in_use("x")[0] is None and "not clearly better" in m.in_use("x")[1]
        save(True)
        assert m.in_use("x")[0] is not None
        assert m.in_use(None)[0] is None and m.in_use("other")[0] is None
        taste.write_json(taste_home / "settings.json", {"enabled": False})
        assert m.in_use("x")[0] is None

    def test_share_in_the_quality(self):
        import numpy as np
        import edit_plan

        def rate(liked=None, share=0.0):
            clips = [_clip(f"c{i}", "helmet") | {"score": 0.1 * i, "aesthetic": 5.0 + i} for i in range(4)]
            frames = {c["scene"]: {"t": [1.0, 3.0], "clip": [0.1 * i, 0.1 * i + 0.05], "aes": [5.0 + i] * 2,
                                   "sharp": [9.0, 9.0]} for i, c in enumerate(clips)}
            edit_plan.rate_frames(clips, frames, set(), 0.5, liked, share)
            return clips
        plain = np.array([c["q"] for c in rate()])
        assert (plain == [c["q"] for c in rate({}, 0.5)]).all()
        liked = {"c0": np.array([1.0, 0.0])}
        mixed = np.array([c["q"] for c in rate(liked, 0.5)])
        assert np.allclose(mixed[0], 0.5 * plain[0] + 0.5 * liked["c0"]) and (mixed[1:] == plain[1:]).all()
        clips = rate(liked, 0.5)
        photos = [{"scene": "p-photo-001", "aes": 6.0}]
        edit_plan.rate_opening(clips, photos, {**liked, "p-photo-001": np.array([1.0])}, 0.5)
        assert clips[0]["open_t"][0] > clips[0]["open_t"][1] and 0.5 < photos[0]["open"] <= 1

    def test_frame_embeddings_round_trip(self, tmp_path):
        import numpy as np
        import frame_store
        assert frame_store.backbone(tmp_path) is None and frame_store.load(tmp_path) == {}
        frame_store.save(tmp_path, {"b": np.ones((2, 3)), "a": np.zeros((1, 3))}, "m|x")
        got = frame_store.load(tmp_path, "m|x")
        assert {k: v.shape for k, v in got.items()} == {"a": (1, 3), "b": (2, 3)} and got["b"].all()
        assert frame_store.load(tmp_path, "other") == {} and frame_store.backbone(tmp_path) == "m|x"


# ── gravel.py: the gravel road up to a summit ────────────────────────────────

class TestGravelRoad:
    """A day as (minutes, gravel?, stands?) one after the other."""

    @staticmethod
    def find(*day):
        import gravel
        g, s = [], []
        for minutes, on_gravel, stands in day:
            g += [5.0 if on_gravel else 1.0] * int(minutes * 6)
            s += [stands] * int(minutes * 6)
        got = gravel.find([k * gravel.STEP_SEC for k in range(len(g))], g, np.array(s))
        return {k: v if k == "why" else round(v / 60) for k, v in got.items()}

    ROAD, STOP = (60, False, False), (10, False, True)

    def test_up_a_long_stop_and_down(self):
        assert self.find(self.ROAD, (5, True, False), self.STOP, (4, True, False), self.ROAD) == {
            "from": 60, "start": 60, "stop": 65, "go": 75, "end": 79}

    def test_short_breaks_and_stops_do_not_divide_it(self):
        got = self.find(self.ROAD, (1, True, False), (4, True, True), (3, True, False), (0.7, False, False), (3, True, False),
                        (9, True, True), (4, True, False), self.ROAD)
        assert got["from"] == 60 and got["start"] == 65 and got["stop"] == 72 and got["go"] == 81

    def test_what_is_no_climb(self):
        assert "no gravel" in self.find(self.ROAD, self.STOP, self.ROAD)["why"]
        assert "no gravel" in self.find(self.ROAD, (1, True, False), self.STOP, (0.5, True, False), self.ROAD)["why"]      # a yard
        assert "no long stop" in self.find(self.ROAD, (15, True, False), self.ROAD)["why"]
        assert "no long stop" in self.find(self.ROAD, (6, True, False), self.STOP, self.ROAD)["why"]
        assert "much of the day" in self.find((50, True, False), self.STOP, (30, True, False))["why"]
        assert "why" in self.find()

    def test_time_without_the_camera_is_not_ridden(self):
        import gravel
        times = [10.0 * k for k in range(6)] + [5000 + 10.0 * k for k in range(6)]
        assert "0 min" not in gravel.find(times, [5.0] * 12, np.zeros(12, bool))["why"]
        assert "(2 min" in gravel.find(times, [5.0] * 12, np.zeros(12, bool))["why"]

    def test_kept_by_recording_so_a_new_clock_moves_it(self):
        import gravel
        ride = {"start": 130.0, "stop": 250.0}
        saved = {"ride": gravel.anchored(ride, {"A": 100.0, "B": 200.0}, {"A": [0, 50], "B": [0, 60]})}
        assert gravel.ride_of(saved, {"A": 100.0, "B": 200.0}) == ride
        assert gravel.ride_of(saved, {"A": 107.0, "B": 207.0}) == {"start": 137.0, "stop": 257.0}
        assert "gone" in gravel.ride_of(saved, {"A": 100.0})["why"] and "Analyze" in gravel.ride_of({}, {})["why"]

    def test_clips_are_added_only_where_there_are_too_few(self):
        import gravel
        ride = {"from": 0, "start": 0.0, "stop": 600.0, "go": 900.0, "end": 1100}
        scored = [(float(t), t % 50) for t in range(0, 1200, 4)]
        new = gravel.more_moments(ride, scored, [50.0, 100.0, 150.0, 700.0], 12.0)
        where = gravel.parts(ride)
        count = {n: sum(a <= t <= b for t in new) for n, (a, b) in where.items()}
        assert count == {"start": 0, "climb": 3, "arrival": 1, "summit": 1}
        assert all(abs(a - b) >= gravel.PART_GAP_SEC for i, a in enumerate(new) for b in [*new[:i], 700.0])


    RIDE = {"from": 0.0, "start": 0.0, "stop": 200.0, "go": 500.0, "end": 700.0}

    def test_the_way_back_and_a_parked_bike_do_not_tell_it(self):
        import gravel
        def clips(*what):
            return [{"scene": f"{at}", "time": float(at), "end": at + 10.0, "duration": 10.0, "role": "ab"[i % 2],
                     "static": kind == "static", "way_360": "left" if kind == "360" else ""} for i, (at, kind) in enumerate(what)]
        def tell(*what):
            return [s["clip"]["scene"] for s in gravel.tell(self.RIDE, clips(*what), [4.0] * 4, ["a", "b", "a", "b"], lambda c, d: (0.5, 1.0))]
        assert tell((10, ""), (90, ""), (150, ""), (250, "static")) == ["10", "90", "150", "250"]
        assert not tell((10, ""), (90, ""), (150, ""), (600, ""))                       # down again
        assert not tell((10, "static"), (90, ""), (150, ""), (250, ""))
        assert tell((10, ""), (90, ""), (150, ""), (250, "360"), (30, "static"))
        still = clips((10, ""), (90, "360"), (150, ""), (250, ""))
        still[1]["static"] = True                                                       # far hills move little
        assert gravel.tell(self.RIDE, still, [4.0] * 4, ["a", "b", "a", "b"], lambda c, d: (0.5, 1.0))
        assert not tell((10, ""), (90, ""), (93, ""), (250, ""))                         # one moment twice

    def test_on_gravel_a_rider_may_sit_in_another_way(self):
        import insta360_scan as i
        rows = [(float(t), v, 0.1) for t in range(1, 700, 2) for v in ("rear", "left", "right")]
        seated = [(t, 0.9 if t > 200 else 0.4 if t > 60 else 0.0) for t in np.arange(1.0, 700, 2)]      # cut off at first
        got = i.windows_of_the_climb(self.RIDE, 0.0, {"rows": rows, "seated": seated}, 700.0, 6.0, 2.0,
                                     lambda view, start: "wall" if view == "right" else "", [])
        assert got and all(60 < w["ts"] < 500 for w in got)
        assert {w["view"] for w in got if w["ts"] < 200} == {"rear", "left"} and {w["view"] for w in got if w["ts"] >= 200} == {"rear"}
        assert sum(200 <= w["ts"] <= 224 for w in got) == 1


class TestClimbStory:
    """Twelve recordings of 1000 s by two cameras side by side; in a and b number 2 the gravel."""
    RIDE = {"from": 2100, "start": 2100, "stop": 2500, "go": 2800, "end": 2950}

    @pytest.fixture
    def project(self, tmp_path, monkeypatch):
        def make(ride=True, option="", chronology=False, music=None):
            import json
            p = _Project(tmp_path, monkeypatch, n=1, music=music, config=(
                f"[music_driven]\ndedup_similarity = 0\ncam_pattern = ab\nchronology = {chronology}\n{option}\n[job]\ncameras = a,b\n"))
            p.rows.clear()
            p.times = {f"{c}{k}": 1000.0 * k for c in "ab" for k in range(6)}
            p.cams = {s: s[0] for s in p.times}
            for c in "ab":
                for k in range(6):
                    for n in range(16):
                        self.clip(p, f"{c}{k}-clip-{n + 1:03d}", n * 60 + 7 * (c == "b"), 0.3 + (n * 7 + k) % 11 / 100)
            if ride:
                for c in "ab":
                    for n, at in enumerate((130, 210, 330, 420, 520, 640)):
                        self.clip(p, f"{c}2-clip-{501 + n}", at + 20 * (c == "b"), 0.35, 1.0 if at > 500 else 20.0)
            (p.auto / "gravel.json").write_text(json.dumps({"ride": (
                {k: ["a2", v - 2000] for k, v in self.RIDE.items()} if ride else {"why": "no gravel road in the day"})}))
            return p
        return make

    @staticmethod
    def clip(p, scene, at, score, motion=20.0):
        p.rows[scene] = {"score": score, "avg_brightness": 120, "offset_sec": at}
        p.durs[scene], p.motion[scene] = 10.0, motion

    def story(self, seq):
        """How many shots at the end are of the climb; none of its material may play before them."""
        there = [self.RIDE["from"] <= (s["shot_at"] or 0) < self.RIDE["end"] for s in seq]
        n = there[::-1].index(False)
        assert not any(there[4:len(seq) - n]), "gravel outside of the story"
        return n

    @pytest.mark.parametrize("chronology", [False, True])
    def test_closes_the_film_in_the_order_of_the_ride(self, project, capsys, chronology):
        seq = project(chronology=chronology).run()
        _check_film(seq)
        n = self.story(seq)
        times = [s["shot_at"] for s in seq[-n:]]
        assert 4 <= n <= 6 and times == sorted(times) and times[0] < 2300 < 2500 <= times[-1] < 2800
        assert sum(t >= 2500 for t in times) <= 2 and any(2260 <= t < 2500 for t in times)
        assert all(b - a >= 5 for a, b in zip(times, times[1:]))
        assert "".join(s["camera"] for s in seq) == ("ab" * len(seq))[:len(seq)]          # also where the story begins
        assert not any(2440 < s["shot_at"] < 2860 for s in seq[:4])                      # the opening gives nothing away
        lines = [x for x in capsys.readouterr().out.splitlines() if "Gravel climb" in x]
        assert len(lines) == 1 and f"{n} shots close the film, summit at" in lines[0]

    def test_a_pattern_written_out_is_the_same_pattern(self, project):
        p = project()
        config = p.root / "config.ini"

        def shots():
            return [(s["scene"], round(s["duration"], 3)) for s in p.run()]
        short = shots()
        config.write_text(config.read_text().replace("cam_pattern = ab\n", "cam_pattern = ababab\n"))
        assert shots() == short and max(d for _, d in short) < 7

    def test_a_render_plays_the_same(self, project):
        p = project()
        assert [s["scene"] for s in p.run()] == [s["scene"] for s in p.run(dry_run=False)]

    def test_no_gravel_the_film_of_before(self, project, capsys):
        p = project(ride=False)
        without = p.run()
        assert "Gravel climb: none, no gravel road in the day" in capsys.readouterr().out
        (p.auto / "gravel.json").unlink()
        assert p.run() == without

    @pytest.mark.parametrize("why", ["off", "too few"])
    def test_clips_cut_for_a_story_that_is_not_told_change_nothing(self, project, tmp_path, capsys, why):
        import json
        p = project(option="climb_story = false" if why == "off" else "")
        if why != "off":
            (p.auto / "gravel.json").write_text(json.dumps({"ride": {
                k: ["a2", v] for k, v in {"from": 500, "start": 500, "stop": 930, "go": 995, "end": 999}.items()}}))
        got = p.run()
        assert "Gravel climb: none, " + ("climb_story is off" if why == "off" else "the one from") in capsys.readouterr().out
        assert not any("clip-5" in s["scene"] for s in got)
        for s in [s for s in p.rows if "clip-5" in s]:
            del p.rows[s]
        assert p.run() == got

    def test_a_ban_and_a_star(self, project):
        p = project()
        told = [s["scene"] for s in p.run()[-4:]]
        again = p.run({told[1]: "ban"})
        assert told[1] not in {s["scene"] for s in again} and self.story(again) >= 4
        star = "b2-clip-504"
        seq = p.run({star: "include"})
        assert star in [s["scene"] for s in seq[-self.story(seq):]]
        descent = "a2-clip-015"                                            # 2840, on the way down: starred, so it plays
        assert descent in {s["scene"] for s in p.run({descent: "include"})}

    def test_one_photo_of_the_summit_before_the_last_shot(self, project, tmp_path, monkeypatch):
        import json
        from PIL import Image
        p = project(music=_music(240))
        taken = {"top1.jpg": 2600.0, "top2.jpg": 2650.0, "sea.jpg": 4100.0}
        for name in taken:
            Image.new("RGB", (160, 90)).save(tmp_path / name)
        (p.auto / "photo_selection.json").write_text(json.dumps({"photos": [str(tmp_path / n) for n in taken]}))
        monkeypatch.setattr("media_probe.photo_epoch", lambda f: taken[f.name])
        seq = p.run()
        kinds = [s.get("type") == "photo" for s in seq]
        assert sum(kinds) == 2 and kinds[-2] and "top" in seq[-2]["path"] and seq[-1]["shot_at"] >= 2500
        ridden = [s["camera"] for s in seq if s.get("type") != "photo"]
        assert "".join(ridden) == ("ab" * len(ridden))[:len(ridden)]
        assert self.story(seq) >= 5


# ── No fixed score floor, 360 views in proportion, whole-hour clocks ──────────

class TestRelativeChoice:
    def test_prompts_that_do_not_fit_still_give_clips(self, clip_scan):
        raw = [-0.02 - 0.01 * (i % 5 != 2) for i in range(60)]
        ts = [1.5 + 3 * i for i in range(60)]
        assert len(clip_scan._pick_peaks("src", raw, ts, 4)[2]) == 12

    @pytest.fixture
    def saved(self, clip_scan):
        raw = [0.05 if i == 12 else -0.02 - 0.01 * (i % 10 != 2) for i in range(60)]
        ts = [1.5 + 3 * i for i in range(60)]
        return ({"peaks": [{"ts": ts[12], "score": 0.01, "clip_name": "src-clip-001", "clip_start": 33.5}]},
                {"scores": raw, "timestamps": ts})

    def test_left_out_moments_join_under_new_numbers(self, clip_scan, monkeypatch, saved):
        monkeypatch.setattr(clip_scan, "MIN_GAP_SEC", 30.0)
        old, raw = saved
        first = dict(old["peaks"][0])
        assert clip_scan._add_left_out("src", old, raw, 180.0) == len(old["peaks"]) - 1 >= 3
        assert old["peaks"][0] == first
        assert [p["clip_name"] for p in old["peaks"]] == [f"src-clip-{i + 1:03d}" for i in range(len(old["peaks"]))]
        at = sorted(p["ts"] for p in old["peaks"])
        assert min(b - a for a, b in zip(at, at[1:])) >= 30.0
        assert clip_scan._add_left_out("src", old, raw, 180.0) == 0       # once only

    def test_floor_set_by_hand_holds(self, clip_scan, monkeypatch, saved):
        monkeypatch.setattr(clip_scan, "SCORE_FLOOR", 0.0)
        old, raw = saved
        assert clip_scan._add_left_out("src", old, raw, 180.0) == 0
        assert len(old["peaks"]) == 1

    def test_weakest_only_against_its_own_kind(self):
        import edit_plan
        clips = [{"camera": "360", "way_360": w, "v": v} for w, base in (("rear", 0.1), ("left", 0.6))
                 for v in [base + 0.01 * i for i in range(20)]]
        assert edit_plan.weakest(clips, lambda c: c["v"]) == []
        clips.append({"camera": "360", "way_360": "left", "v": 0.1})
        assert edit_plan.weakest(clips, lambda c: c["v"]) == clips[-1:]

    @pytest.mark.parametrize("floor, kept", [("", True), ("min_clip_score = 0\n", False)])
    def test_scores_below_zero_play(self, tmp_path, monkeypatch, floor, kept, capsys):
        p = _Project(tmp_path, monkeypatch, config="[music_driven]\ndedup_similarity = 0\n" + floor)
        for i, r in enumerate(p.rows.values()):
            r["score"] = 0.05 - 0.001 * i
        p.run()
        out = capsys.readouterr().out
        assert ("[music-driven] 130 clips" in out) == kept
        assert ("below min_clip_score = 0" in out) != kept

    def test_the_film_never_runs_short_of_clips(self, tmp_path, monkeypatch):
        p = _Project(tmp_path, monkeypatch, n=40)
        want = len(p.run())
        for s in list(p.rows)[-9:]:
            p.rows[s]["score"] = -0.5
        assert len(p.run()) == want


class TestViewsOf360:
    WANTED = {"rear": 4, "left": 2, "right": 2}

    def test_shares(self):
        from collections import Counter
        from edit_plan import view_shares
        assert view_shares(self.WANTED, Counter(rear=50, left=20, right=20), 30) == {"rear": 0.5, "left": 0.25, "right": 0.25}
        assert view_shares(self.WANTED, Counter(rear=3, left=20, right=20), 30) == pytest.approx(
            {"rear": 0.1, "left": 0.45, "right": 0.45})
        assert view_shares(self.WANTED, Counter(rear=30), 30) == {"rear": 1.0}
        assert view_shares(self.WANTED, Counter(), 30) == {}

    def test_quality_is_compared_within_a_view(self):
        import numpy as np
        import edit_plan
        clips = [{"scene": f"{w}{i}", "camera": "360", "way_360": w, "score": 0.0, "duration": 6.0}
                 for w in ("rear", "left") for i in range(20)]
        low = {"rear": -0.03, "left": 0.03}
        frames = {c["scene"]: {"t": [3.0], "clip": [low[c["way_360"]] + 0.001 * (i % 20)], "aes": [5.0 + low[c["way_360"]] * 10],
                               "sharp": [100.0]} for i, c in enumerate(clips)}
        liked = {c["scene"]: np.array([0.5 + 10 * low[c["way_360"]] + 0.001 * (i % 20)]) for i, c in enumerate(clips)}
        edit_plan.rate_frames(clips, frames, set(), 0.5, liked, 0.5)
        rear, left = ([float(c["q"][0]) for c in clips if c["way_360"] == w] for w in ("rear", "left"))
        assert rear == pytest.approx(left)

    def test_rear_views_of_different_places_are_told_apart(self):
        import numpy as np
        import edit_plan
        rnd = np.random.default_rng(1)
        rider, side = 8 * rnd.normal(size=64), 8 * rnd.normal(size=64)
        shots = [{"camera": "360", "way_360": w, "look": base + rnd.normal(size=64), "time": 7200.0 * i + k}
                 for k, (w, base) in enumerate((("rear", rider), ("left", side))) for i in range(30)]
        edit_plan.set_views(shots, set())
        like = edit_plan._likeness(shots[:30])
        np.fill_diagonal(like, 0)
        assert like.max() < edit_plan._BACKGROUND

    @staticmethod
    def film(quality, views, n=40, counts=(40, 40, 40)):
        import numpy as np
        import edit_plan
        clips = [{"scene": f"{w}{i}", "camera": "360", "source": f"{w}{i}", "way_360": w, "duration": 6.0,
                  "time": 1000.0 * j, "end": 1000.0 * j + 6, "q_t": np.array([3.0]), "q": np.array([quality[w] + 0.001 * i]),
                  "static": False, "emb": None, "action_n": 0.5, "scenic_n": 0.5, "motion_n": 0.5, "gps_n": 0.5}
                 for j, (w, i) in enumerate((w, i) for w, k in zip(quality, counts) for i in range(k))]
        slots = [{"start": 4.0 * i, "duration": 4.0, "energy": 0.5, "level": "mid"} for i in range(n)]
        plan = edit_plan.plan_film(slots, clips, edit_plan.WEIGHTS, chronology=False, views=views, rounds=60)
        return [clips[k]["way_360"] for k in plan]

    def test_film_shows_them_in_proportion_all_along(self):
        worse = {"rear": 0.4, "left": 0.6, "right": 0.6}
        assert self.film(worse, None).count("rear") < 5
        got = self.film(worse, self.WANTED)
        assert abs(got.count("rear") - 20) <= 1 and abs(got.count("left") - 10) <= 1
        assert all(3 <= got[i:i + 8].count("rear") <= 5 for i in range(len(got) - 7))

    def test_others_play_when_a_view_is_short(self):
        got = self.film({"rear": 0.4, "left": 0.6, "right": 0.6}, self.WANTED, counts=(6, 40, 40))
        assert got.count("rear") >= 5 and len(got) == 40


class TestWholeHourClock:
    REF = [27663.0, 31803.0, 33076.0, 39313.0, 48401.0]              # 04.27: five starts of the helmet
    CAM = [38299, 39379, 42581, 43014, 50097, 51486, 51824, 54659, 59148]

    def test_started_one_after_another(self):
        from gps_index import clock_error
        assert clock_error([float(t) for t in self.CAM], self.REF) == (3 * 3600.0, 3)

    def test_a_clock_that_is_right_stays(self):
        from gps_index import clock_error
        assert clock_error([t + d for t, d in zip(self.REF, (-40, 5, 30, -10, 55))], self.REF) == (0.0, 5)

    def test_not_whole_hours_need_a_close_match(self):
        from gps_index import clock_error
        assert clock_error([t + 5400 + d for t, d in zip(self.REF, (-50, 5, 45, -20, 25))], self.REF) is None

    def test_two_hours_that_fit_are_none(self):
        from gps_index import clock_error
        ref = [0.0, 3600.0, 7200.0, 10800.0]
        assert clock_error([t + d for t, d in zip(ref, (-50, 0, 50, 25))], ref) is None


class TestScanParamsAsNumbers:
    """Studio writes a whole number once as 4, once as 4.0."""

    def ids(self, *forms):
        import hashlib
        return hashlib.sha256(":".join(forms).encode()).hexdigest()

    def test_any_way_of_writing_the_same_numbers_is_the_same_scan(self):
        import pipeline
        for saved in (("4", "30", "12"), ("4.0", "30.0", "12.0"), ("4.0", "30", "12.0")):
            for now in (("4", "30", "12"), ("4.0", "30.0", "12.0"), (4, 30.0, 12)):
                for n in (1, 2, 3):
                    assert pipeline._params_id(self.ids(*saved[:n]), *now[:n]) == self.ids(*saved[:n])

    def test_a_changed_number_is_another_scan(self):
        import pipeline
        saved = self.ids("4.0", "30.0", "12.0")
        for now in ((5, 30, 12), (4, 20, 12), (4, 30, 10), (4.5, 30, 12)):
            assert pipeline._params_id(saved, *now) != saved

    def test_without_a_saved_scan_the_id_does_not_depend_on_the_writing(self):
        import pipeline
        assert pipeline._params_id("", "2.5", 30.0) == pipeline._params_id("", 2.5, "30") == self.ids("2.5", "30")


def _shot(clock, road="curves", events=(), unique=1, view="none", text="a road", light=120.0, extra=False, day=1777334400, **more):
    """A described shot of 2026-04-28, clock in UTC."""
    h, m = map(int, clock.split(":"))
    return {"epoch": day + h * 3600 + m * 60.0, "road": road, "events": list(events), "unique": unique, "view": view, "light": light,
            "description": text, "extra": extra, "source": "VID", "t": h * 3600 + m * 60.0, "camera": "helmet", **more}


def _day(*special):
    """An ordinary day, a shot every two minutes from 6 to 18, with some replaced."""
    ordinary = [_shot(f"{h:02d}:{m:02d}") for h in range(6, 18) for m in range(0, 60, 2)]
    shots = {s["epoch"]: s for s in [*ordinary, *special]}
    return [shots[t] for t in sorted(shots)]


class TestDayEvents:
    """The list of events is made by the program, from what a model says of single shots."""

    def _find(self, *special, gravel=lambda s: None, where=lambda t: None, **more):
        import day_events
        shots = _day(*special)
        day_events.mark(shots, gravel, where)
        return day_events.find(shots, **more)

    def test_ordinary_day_has_none(self):
        assert self._find() == []

    def test_ferry_is_one_event_however_long(self):
        long = [_shot(f"10:{m:02d}", "ferry", ["ferry"], 3) for m in range(30, 52, 2)]
        (e,), (short, *_) = self._find(*long), self._find(*long[:2])
        assert e["kinds"] == ["ferry"] and (e["to"] - e["from"]) == 1200
        assert e["score"] <= short["score"] * 1.3          # its length hardly counts

    def test_order_of_importance(self):
        found = self._find(_shot("08:00", "ferry", ["ferry"], 5), _shot("09:00", events=["viewpoint"], unique=5),
                           _shot("10:00", events=["animals"], unique=5))
        assert [e["kinds"][0] for e in found] == ["viewpoint", "ferry", "animals"]

    def test_plain_town_petrol_station_and_car_wash_are_no_events(self):
        assert self._find(_shot("08:00", "town", ["town"], 5, text="A street with shops."),
                          _shot("09:00", "parking", ["people", "landmark"], 5, text="Riders at a petrol station."),
                          _shot("10:00", "parking", ["landmark"], 5, text="Two motorcycles at a Clean & Go motorcycle wash station.")) == []

    def test_town_with_a_church_is(self):
        (e,) = self._find(_shot("14:24", "town", ["town"], 3, text="A square with a red church."))
        assert e["kinds"] == ["landmark"]

    def test_motorway_bridges_and_tunnels(self):
        way = [_shot(f"07:{m:02d}", "motorway") for m in range(0, 40, 2)]
        way[5] |= {"events": ["bridge"], "unique": 4, "description": "passing under a bridge"}
        way[9] |= {"events": ["tunnel"], "unique": 4}
        assert self._find(*way) == []
        way[15] |= {"road": "bridge", "events": ["bridge"], "unique": 4, "description": "a large cable-stayed bridge"}
        assert [e["kinds"] for e in self._find(*way)] == [["bridge"]]

    def test_tunnel_only_on_a_pass(self):
        dark = _shot("12:10", "curves", light=5.0)
        assert self._find(dark) == []
        top = [_shot(f"12:{m:02d}", events=["pass"], view="mountains", unique=4) for m in (0, 2, 4)]
        assert {k for e in self._find(dark, *top) for k in e["kinds"]} == {"pass", "tunnel"}

    def test_pass_by_the_model_alone_needs_three_shots(self):
        two = [_shot(f"12:{m:02d}", events=["pass"], unique=5) for m in (0, 2)]
        assert self._find(*two) == []
        assert self._find(*two, _shot("12:30", events=["pass"], unique=5)) == []       # too far away
        assert len(self._find(*two, _shot("12:06", events=["pass"], unique=5))) == 1

    def test_sunset_only_at_its_hour(self):
        noon = [_shot(f"15:{m:02d}", events=["sunset"], unique=5) for m in (0, 2)]
        assert self._find(*noon) == []
        late = [_shot(f"17:{m:02d}", events=["sunset"], unique=5) for m in (50, 52)]
        assert [e["kinds"] for e in self._find(*late)] == [["sunset"]]
        north = lambda t: (62.0, 10.0)
        assert self._find(*late, where=north) == []         # still high up there

    def test_sun_height(self):
        import day_events
        noon = 1782043200 + 0                                                    # 2026-06-21 12:00 UTC
        assert abs(day_events.sun_height(noon, 51.48, 0.0) - 61.9) < 0.5
        assert abs(day_events.sun_height(noon + 43200, 51.48, 0.0) + 15.1) < 0.6

    def test_daylight_at_midnight_is_a_wrong_hour(self):
        shot = _shot("00:27", events=["landmark"], unique=5, text="a lighthouse", extra=True)
        assert self._find(shot) == []
        assert len(self._find({**shot, "epoch": shot["epoch"] + 12 * 3600})) == 1

    def test_pale_asphalt_is_not_gravel(self):
        pale = [_shot(f"10:{m:02d}", "gravel", ["gravel"], 4) for m in (0, 2, 4)]
        assert self._find(*pale, gravel=lambda s: False) == []
        assert len(self._find(*pale, gravel=lambda s: s["road"] == "gravel")) == 1

    def test_gravel_climb_is_one_event(self):
        climb = [_shot(f"13:{m:02d}", "gravel", ["gravel", "summit", "viewpoint"], 5) for m in range(30, 50, 2)]
        ride = {"start": climb[0]["epoch"], "end": climb[-1]["epoch"]}
        (e,) = self._find(*climb, _shot("13:24", events=["summit"], unique=5, extra=True), climb=ride)
        assert e["climb"] and e["kinds"][:2] == ["gravel", "summit"]

    def _track(self, heights, day=1777334400 + 12 * 3600):
        return [{"ts": day + 10.0 * i, "lat": 47.0 + i * 1e-4, "lon": 12.0, "alt": h} for i, h in enumerate(heights)]

    def test_high_points_and_their_names(self):
        import day_events
        up = list(range(1000, 2000, 10))
        points = self._track(up + up[::-1] + up[:10])
        (top,) = day_events.high_points(points)
        assert top["alt"] == 1990 and top["from"] < top["at"] < top["to"]
        here = (top["lat"], top["lon"])
        assert day_events.name_of(top, [(*here, "summit", "Peak"), (here[0] + 0.004, here[1], "pass", "The Pass")]) == ("pass", "The Pass")
        assert day_events.name_of(top, [(here[0] + 0.1, here[1], "pass", "Far")]) == ("pass", "")
        assert day_events.high_points(self._track(up)) == []        # never came down

    def test_gps_decides_about_passes(self):
        up = list(range(1000, 2000, 10))
        points = self._track(up + up[::-1])
        told = [_shot(f"12:{m:02d}", events=["pass"], unique=5) for m in (0, 2, 4, 6)]
        (e,) = self._find(*told, points=points)
        assert e["known_by"] == ["gps"] and e["alt"] == 1990

    def test_bends_of_a_pass_belong_to_it(self, monkeypatch):
        import day_events
        up = list(range(1000, 2000, 10))
        points = self._track(up + up[::-1])
        top = points[0]["ts"] + 990
        monkeypatch.setattr(day_events, "hairpins", lambda p: [[top - 500 + 20 * i for i in range(6)], [top + 5000, top + 5100]])
        first, *others = self._find(points=points)
        assert first["alt"] == 1990 and set(first["kinds"]) == {"pass", "hairpins"} and first["from"] == top - 500
        assert [e["kinds"] for e in others] == [["hairpins"]]           # an hour later: another road

    def test_hairpins(self):
        import math
        import day_events
        points, lat, lon, t = [], 47.0, 12.0, 0.0
        for leg in range(9):                    # to and fro across the slope
            for _ in range(15):
                lon += (1 if leg % 2 == 0 else -1) * 15 / (111_000 * math.cos(math.radians(47)))
                points.append({"ts": (t := t + 1.5), "lat": lat, "lon": lon, "alt": 1000.0 + leg})
            for _ in range(2):
                lat += 15 / 111_000
                points.append({"ts": (t := t + 1.5), "lat": lat, "lon": lon, "alt": 1000.0 + leg})
        (group,) = day_events.hairpins(points)
        assert len(group) == 8
        straight = [{"ts": i * 1.5, "lat": 47 + i * 2e-4, "lon": 12.0, "alt": 1000.0} for i in range(200)]
        assert day_events.hairpins(straight) == []


class TestEventsInFilm:
    """Each event gets a shot, never more than a third of the film."""

    def _clip(self, scene, source="s", role="a", time=0.0, dur=10.0, way=""):
        return {"scene": scene, "source": source, "role": role, "time": time, "duration": dur, "way_360": way}

    def _event(self, id, *seen, photos=(), **more):
        return {"id": id, "clips": [{"scene": s, "at": [src, at], "view": "", "shows": n} for s, src, at, n in seen],
                "photos": [{"path": p, "shows": 3} for p in photos], **more}

    def _reserve(self, events, clips, there=(), slots=10, room=None, full=lambda c, chosen: False, starts=None):
        import day_events
        day_events.link(events, clips, starts or {c["scene"]: 0.0 for c in clips})
        return day_events.reserve(events, clips, set(there), slots, room or {"a": 9, "b": 9}, lambda c: 0.5, full)

    def test_clip_is_found_by_its_moment_not_its_number(self):
        e = self._event("x", ("s-clip-003", "s", 105.0, 3))
        clips = [self._clip("s-clip-003"), self._clip("s-clip-007")]
        moments, _ = self._reserve([e], clips, starts={"s-clip-003": 0.0, "s-clip-007": 100.0})
        assert moments == {"s-clip-007": 5.0}

    def test_other_view_of_the_moment_does_not_count(self):
        e = self._event("x", ("s-clip-001", "s", 5.0, 3))
        assert self._reserve([e], [self._clip("s-clip-001", way="left")]) == ({}, {"x": "gone"})

    def test_two_shots_only_for_the_most_important(self):
        events = [self._event(n, (f"{n}1", n, 5.0, 3), (f"{n}2", n, 105.0, 3)) for n in "pqr"]
        clips = [self._clip(f"{n}{i}", n, time=1000.0 * k + 100 * i) for k, n in enumerate("pqr") for i in (1, 2)]
        starts = {c["scene"]: 0.0 if c["scene"][1] == "1" else 100.0 for c in clips}
        moments, why = self._reserve(events, clips, starts=starts)
        assert sorted(moments) == ["p1", "p2", "q1", "q2", "r1"] and not why

    def test_least_important_go_first_when_there_is_no_room(self):
        events = [self._event(n, (n, n, 5.0, 3)) for n in "pqr"]
        moments, why = self._reserve(events, [self._clip(n, n) for n in "pqr"], slots=2)
        assert sorted(moments) == ["p", "q"] and why == {"r": "room"}

    def test_photo_in_the_film_is_enough(self):
        e = self._event("x", ("a", "s", 5.0, 2), photos=["/p.jpg"])
        assert self._reserve([e], [self._clip("a")], there={"/p.jpg"}) == ({}, {})

    def test_clearer_view_wins_and_places_are_not_crowded(self):
        e = self._event("x", ("a", "s", 5.0, 2), ("b", "t", 5.0, 3))
        clips = [self._clip("a"), self._clip("b", "t")]
        assert list(self._reserve([e], clips)[0]) == ["b"]
        assert list(self._reserve([e], clips, full=lambda c, chosen: c["scene"] == "b")[0]) == ["a"]
        assert self._reserve([e], clips, full=lambda c, chosen: True)[1] == {"x": "place"}

    def test_every_reason_can_be_told(self):
        import re
        from pathlib import Path
        import day_events
        text = (Path(__file__).parent.parent / "webapp/static/js/app.js").read_text()
        for key in [f"ev_why_{k}" for k in day_events.WHY] + [f"ev_{k.replace(' ', '_')}" for k in day_events.KINDS]:
            assert len(re.findall(rf"'m\.{key}':", text)) == 2, key

    def test_window_holds_the_moment(self):
        import numpy as np
        import edit_plan
        t = np.arange(0.75, 10, 1.5)
        clip = {"duration": 10.0, "q_t": t, "q": np.where(t < 4, 1.0, 0.0)}
        _, ss = edit_plan.window_with(clip, 3.0, 0.5, 9.0)
        assert ss <= 9.0 <= ss + 3.0

    def test_cut_clips_are_kept_apart(self):
        import day_events
        import gravel
        assert day_events.is_cut("VID-clip-801") and not day_events.is_cut("VID-clip-501") and not day_events.is_cut("VID-clip-012")
        assert gravel.is_extra("VID-clip-801")          # never an ordinary shot


class TestEventsScan:
    """The step of Analyze around the model."""

    class Fake:
        """Stands in for shot_model.Model."""

        def __init__(self, fail_after=None):
            import types
            self.asked, self.closed, self.fail_after = 0, False, fail_after
            self.process = types.SimpleNamespace(poll=lambda: None)

        def __enter__(self):
            return self

        def close(self):
            self.closed = True

        def describe(self, pictures, clock=""):
            from shot_model import ModelError
            self.asked += 1
            if self.fail_after is not None and self.asked > self.fail_after:
                raise ModelError("out of memory")
            return {"description": "a road", "road": "curves", "events": [], "view": "none", "flaws": [], "unique": 1}

    def _shots(self, tmp_path, n=4):
        f = tmp_path / "VID_1.mp4"
        if not f.exists():
            f.write_bytes(b"x")
        return [{"file": f, "at": [i, i + 1], "epoch": 1e9 + i} for i in range(n)]

    @pytest.fixture
    def picture_bytes(self):
        import io
        from PIL import Image
        out = io.BytesIO()
        Image.new("RGB", (64, 36), (120, 120, 120)).save(out, "JPEG")
        return [out.getvalue()]

    def _run(self, tmp_path, shots, model, picture_bytes, key="k"):
        import time
        import events_scan as es
        with es.Looker(es.Notes(tmp_path, key), lambda: model, lambda s: picture_bytes, time.time()) as look:
            try:
                return es.describe_all(shots, look)
            finally:
                look.notes.save()

    def test_only_new_shots_are_described(self, tmp_path, picture_bytes):
        shots = self._shots(tmp_path)
        first, again, more = self.Fake(), self.Fake(), self.Fake()
        assert len(self._run(tmp_path, shots, first, picture_bytes)) == 4 and first.asked == 4 and first.closed
        assert len(self._run(tmp_path, shots, again, picture_bytes)) == 4 and again.asked == 0
        self._run(tmp_path, self._shots(tmp_path, 6), more, picture_bytes)
        assert more.asked == 2

    def test_another_model_or_prompt_starts_over(self, tmp_path, picture_bytes):
        self._run(tmp_path, self._shots(tmp_path), self.Fake(), picture_bytes)
        other = self.Fake()
        self._run(tmp_path, self._shots(tmp_path), other, picture_bytes, key="other")
        assert other.asked == 4

    def test_changed_recording_is_looked_at_again(self, tmp_path, picture_bytes):
        self._run(tmp_path, self._shots(tmp_path), self.Fake(), picture_bytes)
        shots = self._shots(tmp_path)
        shots[0]["file"].write_bytes(b"longer")
        other = self.Fake()
        self._run(tmp_path, shots, other, picture_bytes)
        assert other.asked == 4

    def test_failing_model_stops_the_step_and_keeps_what_is_ready(self, tmp_path, picture_bytes):
        from shot_model import ModelError
        model = self.Fake(fail_after=2)
        with pytest.raises(ModelError):
            self._run(tmp_path, self._shots(tmp_path, 9), model, picture_bytes)
        assert model.asked == 5 and model.closed            # three failures in a row are enough
        later = self.Fake()
        self._run(tmp_path, self._shots(tmp_path, 9), later, picture_bytes)
        assert later.asked == 7

    def test_time_limit(self, tmp_path, picture_bytes, monkeypatch):
        import events_scan as es
        from shot_model import ModelError
        monkeypatch.setattr(es, "LIMIT_SEC", -1.0)
        with pytest.raises(ModelError, match="minutes"):
            self._run(tmp_path, self._shots(tmp_path), self.Fake(), picture_bytes)

    def test_missing_weights_are_told(self, tmp_path, capsys, monkeypatch):
        import sys
        import day_events
        import events_scan as es
        (tmp_path / "_autoframe").mkdir()
        (tmp_path / "config.ini").write_text(f"[events]\nserver = {tmp_path}/none\nmodel = {tmp_path}/none.gguf\n")
        monkeypatch.setattr(sys, "argv", ["events_scan.py", str(tmp_path)])
        assert es.main() == 1
        last = capsys.readouterr().out.strip().splitlines()[-1]
        assert last.startswith(day_events.FAILED) and "is missing" in last and "there is no list" in last
        assert not (tmp_path / "_autoframe" / day_events.FILE).exists()

    def test_every_recording_gets_a_shot(self):
        import events_scan as es
        assert es.middles(30) == [15.0] and len(es.middles(1200)) == 10
        for dur in (2.0, 8.0, 30.0, 600.0):
            at = es.spots(dur / 2, dur)
            assert len(at) == 4 and 0 <= at[0] < at[-1] <= dur

    def test_hints_point_at_what_the_samples_miss(self):
        import events_scan as es
        road, bridge, ferry = np.eye(3)
        texts = {"": road[None], "bridge": bridge[None], "ferry": ferry[None]}
        clips = [{"scene": f"c{i}", "epoch": 100.0 * i, "dur": 6.0} for i in range(20)]
        look = {c["scene"]: np.tile(road, (4, 1)) for c in clips}
        look["c7"], look["c8"], look["c15"] = np.tile(bridge, (4, 1)), np.tile(0.9 * bridge + 0.1 * road, (4, 1)), np.tile(ferry, (4, 1))
        look["c15"][:2] = road
        assert [(c["scene"], t) for c, t in es.hints(clips, look, texts)] == [("c7", 0.75), ("c15", 3.75)]      # c8 is the same bridge
        assert es.hints(clips, {}, texts) == []

    def test_second_camera_fills_the_gaps_of_the_first(self, tmp_path):
        from pathlib import Path
        import events_scan as es
        files = {"h1": Path("h1"), "b1": Path("b1"), "b2": Path("b2"), "p": Path("p")}
        cams = {"h1": "helmet", "b1": "back", "b2": "back", "p": "phone"}
        epochs = {"h1": 0.0, "b1": 0.0, "b2": 5000.0, "p": 100.0}
        shots = es.shots_of_day(files, cams, ["helmet", "back", "phone"], {"phone"}, epochs, lambda f: 240.0, [])
        assert {s["source"] for s in shots} == {"h1", "b2", "p"} and all(s["extra"] == (s["source"] == "p") for s in shots)
        alone = es.shots_of_day({"b2": files["b2"]}, cams, ["back"], set(), epochs, lambda f: 240.0, [])
        assert len(alone) == 2

    def test_cut_clips_keep_their_names(self):
        import events_scan as es
        make = lambda *ts: [{"clips": [], "cut": [{"source": "V", "ts": t, "shows": 3}]} for t in ts]
        first = es.number_cuts(make(10.0, 20.0), {}, 10.0)
        assert sorted(first) == ["V-clip-801", "V-clip-802"]
        again = es.number_cuts(make(20.0, 30.0), first, 10.0)
        assert again["V-clip-802"]["ts"] == 20.0 and again["V-clip-803"]["ts"] == 30.0

    def test_removed_event_stays_out_and_can_be_put_back(self, tmp_path):
        import day_events
        e = {"id": "a", "kinds": ["bridge"], "from": 100.0, "to": 200.0}
        day_events.write(tmp_path, {"events": [e, {**e, "id": "b", "kinds": ["ferry"]}], "cut": {}})
        assert day_events.set_removed(tmp_path, "a", True) and not day_events.set_removed(tmp_path, "zz", True)
        assert [x["id"] for x in day_events.for_film(tmp_path)] == ["b"]
        assert day_events.same_event({"kinds": ["bridge", "people"], "from": 190.0, "to": 260.0}, e)
        assert not day_events.same_event({"kinds": ["ferry"], "from": 100.0, "to": 200.0}, e)
        day_events.set_removed(tmp_path, "a", False)
        assert len(day_events.for_film(tmp_path)) == 2

    def _server(self, tmp_path, body):
        server, weights = tmp_path / "llama-server", tmp_path / "m.gguf"
        server.write_text(f"#!{os.sys.executable}\n{body}")
        server.chmod(0o755)
        for f in (weights, tmp_path / "m.mmproj.gguf"):
            f.write_bytes(b"x")
        return server, weights

    def test_model_that_cannot_start(self, tmp_path, monkeypatch):
        import shot_model
        monkeypatch.setattr(shot_model, "_free_mb", lambda: None)
        server, weights = self._server(tmp_path, "print('load failed: out of memory'); raise SystemExit(1)")
        with pytest.raises(shot_model.ModelError, match="out of memory"):
            with shot_model.Model(server, weights):
                pass

    def test_full_card(self, tmp_path, monkeypatch):
        import shot_model
        monkeypatch.setattr(shot_model, "_free_mb", lambda: 100)
        monkeypatch.setattr(shot_model, "ROOM_WAIT_SEC", 0.0)
        with pytest.raises(shot_model.ModelError, match="not enough memory"):
            with shot_model.Model(*self._server(tmp_path, "")):
                pass

    def test_model_dies_with_the_step(self, tmp_path):
        """Cancelling Analyze kills events_scan.py, and the model must not outlive it."""
        import signal
        import subprocess
        import sys
        import time
        server, weights = self._server(tmp_path, f"import os,time; open(r'{tmp_path}/pid','w').write(str(os.getpid())); time.sleep(60)")
        src = str(Path(__file__).parent.parent / "src")
        step = subprocess.Popen([sys.executable, "-c", f"import sys; sys.path.insert(0, {src!r})\nimport shot_model\n"
                                 "from pathlib import Path\nshot_model._free_mb = lambda: None\n"
                                 f"shot_model.Model(Path({str(server)!r}), Path({str(weights)!r})).__enter__()"])
        pid = tmp_path / "pid"
        for _ in range(100):
            if pid.exists() and pid.read_text():
                break
            time.sleep(0.1)
        step.send_signal(signal.SIGKILL)            # even without a chance to clean up
        step.wait()
        for _ in range(50):
            try:
                state = Path(f"/proc/{pid.read_text()}/stat").read_text().split()[2]
            except OSError:
                return
            if state == "Z":
                return
            time.sleep(0.1)
        pytest.fail("the model is still running")


class TestEventsEndpoints:
    def test_remove_and_restore(self, tmp_path, monkeypatch):
        import asyncio
        import json
        import types
        from fastapi import HTTPException
        jobs_router = pytest.importorskip("webapp.routers.jobs")
        import day_events
        job = types.SimpleNamespace(status="done", auto_dir=lambda: tmp_path)
        monkeypatch.setitem(jobs_router.jobs, "ev", job)
        day_events.write(tmp_path, {"events": [{"id": "a", "kinds": ["bridge"], "from": 1.0, "to": 2.0, "text": "t",
                                                "picture": "event_pictures/a b.jpg"}], "cut": {}})
        (tmp_path / "preview_sequence.json").write_text(json.dumps({"events": [{"id": "a", "shows": ["s"], "why": ""}]}))
        (e,) = asyncio.run(jobs_router.get_events("ev"))["events"]
        assert e["shows"] == ["s"] and not e["removed"] and e["picture_url"].endswith("a%20b.jpg")
        asyncio.run(jobs_router.put_event("ev", "a", {"removed": True}))
        assert asyncio.run(jobs_router.get_events("ev"))["events"][0]["removed"]
        job.status = "running"
        with pytest.raises(HTTPException) as busy:
            asyncio.run(jobs_router.put_event("ev", "a", {"removed": False}))
        assert busy.value.status_code == 409
