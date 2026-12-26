"""Regression tests for the pure helpers that have bitten us before.

Run: highlight-env/bin/python -m pytest tests/ -q
No GPU, no ffmpeg, no network — everything here must stay runnable on a
bare checkout.
"""
import os
import time
from pathlib import Path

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


# ── insta360_scan: selection, discovery, geometry, merge, manifest ───────────

class TestForwardExclude:
    def test_boundary_sides_kept_front_excluded(self):
        from insta360_scan import _is_forward
        assert _is_forward(0) is True
        assert _is_forward(45) is True
        assert _is_forward(315) is True
        assert _is_forward(89.9) is True
        assert _is_forward(90) is False      # side: kept
        assert _is_forward(135) is False     # rear-diagonal: kept
        assert _is_forward(180) is False     # rear: kept
        assert _is_forward(225) is False     # rear-diagonal: kept
        assert _is_forward(270) is False     # side: kept

    def test_forward_hard_excluded_even_with_much_higher_score(self):
        # User policy (2026-10-01): forward must be ignored entirely, not
        # just discounted — a dramatically better forward score must NOT
        # win anymore (this used to be allowed under the old soft bias).
        from insta360_scan import select_windows
        rows = [(100, 0, 0.9), (100, 90, 0.05)]
        wins = select_windows(rows, dur_limit=200, clip_dur=6,
                              min_gap=1000, per_file=5)
        assert len(wins) == 1
        assert wins[0]["yaw"] == 90

    def test_negative_scores_forward_still_excluded(self):
        from insta360_scan import select_windows
        rows = [(100, 0, -0.05), (100, 90, -0.05)]
        wins = select_windows(rows, dur_limit=200, clip_dur=6,
                              min_gap=1000, per_file=5)
        assert len(wins) == 1
        assert wins[0]["yaw"] == 90

    def test_file_with_only_forward_candidates_yields_nothing(self):
        # Accepted consequence of a hard exclusion: a file whose only
        # interesting moments are all dead-ahead now gets zero 360 windows
        # rather than a forward-duplicate pick.
        from insta360_scan import select_windows
        rows = [(10, 0, 0.8), (40, 20, 0.7), (70, 340, 0.6)]
        wins = select_windows(rows, dur_limit=100, clip_dur=6,
                              min_gap=5, per_file=5)
        assert wins == []

    def test_forward_yaw_offset_rotates_excluded_wedge(self):
        # Different physical mount: raw yaw=90 is actually dead-ahead for
        # this rig ([insta360] forward_yaw_deg=90). Raw yaw=0 (true left
        # relative to travel) must now be KEPT, and raw yaw=90 EXCLUDED.
        from insta360_scan import _is_forward, select_windows
        assert _is_forward(90, forward_yaw=90) is True
        assert _is_forward(0, forward_yaw=90) is False
        assert _is_forward(180, forward_yaw=90) is False
        rows = [(100, 90, 0.9), (100, 0, 0.05)]
        wins = select_windows(rows, dur_limit=200, clip_dur=6,
                              min_gap=1000, per_file=5, forward_yaw=90)
        assert len(wins) == 1
        assert wins[0]["yaw"] == 0


class TestSelectWindows:
    # yaw=180 (rear) everywhere in this class on purpose: these tests target
    # min_gap/clamp/per_file mechanics, independent of forward-exclusion
    # (covered separately by TestForwardExclude) — yaw=0 rows would now be
    # dropped before any of this logic runs and silently empty the fixture.
    def _rows(self):
        # (ts, yaw, score)
        return [(100, 180, 0.1), (10, 180, 0.9), (12, 180, 0.85),
                (60, 180, 0.5), (200, 180, 0.7)]

    def test_min_gap_suppresses_neighbours(self):
        from insta360_scan import select_windows
        wins = select_windows(self._rows(), dur_limit=300, clip_dur=6,
                              min_gap=30, per_file=10)
        # 12s peak is within 30s of the 10s (higher-score) peak — suppressed;
        # the rest (100/60/200, each >=30s from every pick) all survive.
        assert len(wins) == 4
        assert [w["score"] for w in wins] == [0.9, 0.5, 0.1, 0.7]

    def test_window_clamped_to_file(self):
        from insta360_scan import select_windows
        wins = select_windows([(1, 180, 1.0)], dur_limit=20, clip_dur=6,
                              min_gap=30, per_file=5)
        assert wins[0]["ts"] == 0.0
        wins = select_windows([(19, 180, 1.0)], dur_limit=20, clip_dur=6,
                              min_gap=30, per_file=5)
        assert wins[0]["ts"] == pytest.approx(14.0)

    def test_short_file_yields_nothing(self):
        from insta360_scan import select_windows
        assert select_windows([(1, 0, 1.0)], dur_limit=4, clip_dur=6,
                              min_gap=30, per_file=5) == []

    def test_per_file_cap_and_sorted_by_ts(self):
        from insta360_scan import select_windows
        rows = [(t, 180, 1.0 - t / 1000) for t in range(0, 1000, 40)]
        wins = select_windows(rows, dur_limit=1000, clip_dur=6,
                              min_gap=30, per_file=4)
        assert len(wins) == 4
        assert [w["ts"] for w in wins] == sorted(w["ts"] for w in wins)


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
        assert pairs[0]["stem"] == "VID_20250423_082930_00_001"
        assert pairs[0]["lrv"] is not None

    def test_lrv_optional(self, tmp_path):
        from insta360_scan import discover
        (tmp_path / "VID_20250423_082930_00_001.insv").touch()
        (tmp_path / "VID_20250423_082930_10_001.insv").touch()
        pairs = discover(tmp_path)
        assert len(pairs) == 1 and pairs[0]["lrv"] is None


class TestGeometry:
    def test_center_pixel_looks_at_yaw(self):
        pytest.importorskip("cv2")
        np = pytest.importorskip("numpy")
        from insta360_scan import _make_ray_grid, _remap_view
        H, W = 200, 400
        eq = np.zeros((H, W, 3), dtype=np.uint8)
        # paint a band at lon=+90° (x = 3/4 of the width); a 1-px line can
        # fall between sample points of the low-res view grid
        eq[:, int(W * 0.75) - 5:int(W * 0.75) + 5, :] = 255
        rays = _make_ray_grid(64, 32, 100, 62)
        view = _remap_view(eq, rays, 90.0, 0.0)
        col = int(view[:, :, 0].sum(axis=0).argmax())
        assert abs(col - 31) <= 3
        # opposite yaw must not see it at all
        assert int(_remap_view(eq, rays, -90.0, 0.0)[:, :, 0].max()) == 0

    def test_yaw_wraps_across_seam(self):
        pytest.importorskip("cv2")
        np = pytest.importorskip("numpy")
        from insta360_scan import _make_ray_grid, _remap_view
        eq = np.zeros((100, 200, 3), dtype=np.uint8)
        eq[:, 0:8, :] = 255           # content at lon≈-180°
        rays = _make_ray_grid(64, 32, 100, 62)
        view = _remap_view(eq, rays, 180.0, 0.0)
        assert int(view[:, :, 0].max()) == 255


class TestDropStaleMarkers:
    def test_removes_other_markers_keeps_current(self, tmp_path):
        from insta360_scan import _drop_stale_markers
        d = tmp_path / "done"
        d.mkdir()
        keep = d / "VID_X_00_001.newwsig"
        old_a = d / "VID_X_00_001.oldwsig"
        other_stem = d / "VID_Y_00_002.somewsig"
        old_a.touch()
        other_stem.touch()
        _drop_stale_markers(d, "VID_X_00_001", keep)
        assert not old_a.exists()          # stale marker of the SAME stem: gone
        assert other_stem.exists()         # different stem: untouched
        # `keep` itself doesn't need to exist yet (it's touched later on
        # success) — the helper must not require or create it.
        assert not keep.exists()

    def test_noop_on_empty_dir(self, tmp_path):
        from insta360_scan import _drop_stale_markers
        d = tmp_path / "done"  # doesn't exist yet
        _drop_stale_markers(d, "VID_X_00_001", d / "VID_X_00_001.wsig")
        assert d.exists()  # mkdir'd, but nothing to remove — no error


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

    def test_hard_no_reuse_and_slot_trim(self):
        # Audit #14 (restored policy): two 4s slots with an 8s and a 1s clip
        # must use BOTH clips (no reuse of the 8s one) and trim the second
        # slot to its 1s source instead of claiming footage it doesn't have.
        from music_driven import match_clips
        clips = [
            {"scene": "a-clip-001", "path": "/x/a.mp4", "duration": 8.0,
             "score": 0.9, "motion_peak": 4.0},
            {"scene": "b-clip-001", "path": "/x/b.mp4", "duration": 1.0,
             "score": 0.1, "motion_peak": 0.5},
        ]
        sched = [{"start": 0.0, "end": 4.0, "duration": 4.0,
                  "energy": 0.5, "n_beats": 2},
                 {"start": 4.0, "end": 8.0, "duration": 4.0,
                  "energy": 0.5, "n_beats": 2}]
        edit = match_clips(sched, clips,
                           temporal_exclusion_sec=0, adjacent_gap_sec=0)
        scenes = sorted(e["scene"] for e in edit)
        assert scenes == ["a-clip-001", "b-clip-001"]
        short = next(e for e in edit if e["scene"] == "b-clip-001")
        assert short["duration"] == pytest.approx(1.0)

    def test_segment_boundary_snaps_to_downbeat(self):
        # User-requested (2026-10-06): "major cuts" = segment (verse/chorus)
        # transitions snap to the nearest downbeat; cuts within a segment
        # stay on the plain beat grid. Fixed n_beats=2 sidesteps the energy
        # percentile tiers — only the segment-boundary slot should move.
        from music_driven import _build_schedule_segments
        beat_times = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5]
        segments = [{"start": 0.0, "end": 2.0, "energy": 0.2},
                   {"start": 2.0, "end": 10.0, "energy": 0.8}]
        downbeat_times = [0.0, 1.8, 3.6]  # deliberately offset from the beat grid
        sched = _build_schedule_segments(
            beat_times, segments, 2, 2, 2, 2, downbeat_times=downbeat_times)
        # Natural beat-grid boundary would be exactly 2.0 — must have moved.
        boundary_slot = next(s for s in sched if s["start"] > 1.0 and s["start"] < 2.0)
        assert boundary_slot["start"] == pytest.approx(1.8)
        prev_slot = sched[sched.index(boundary_slot) - 1]
        assert prev_slot["end"] == pytest.approx(1.8)   # contiguity preserved

    def test_no_downbeats_leaves_grid_unsnapped(self):
        from music_driven import _build_schedule_segments
        beat_times = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5]
        segments = [{"start": 0.0, "end": 2.0, "energy": 0.2},
                   {"start": 2.0, "end": 10.0, "energy": 0.8}]
        sched = _build_schedule_segments(beat_times, segments, 2, 2, 2, 2)
        boundary_slot = next(s for s in sched if s["start"] == pytest.approx(2.0))
        assert boundary_slot is not None

    def test_snap_rejected_if_it_would_empty_adjacent_slot(self):
        # Re-audit (2026-10-06) caught this before I did: a nearest downbeat
        # within the 2-beat-gap bound can still land too close to the
        # PREVIOUS slot's own start, producing a near-zero/negative duration
        # slot. 1.05 is the nearest downbeat to the 2.0 boundary (within
        # bound) but only 0.05s after the previous slot's start (1.0) — the
        # snap must be rejected, keeping the original 2.0 boundary.
        from music_driven import _build_schedule_segments
        beat_times = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5]
        segments = [{"start": 0.0, "end": 2.0, "energy": 0.2},
                   {"start": 2.0, "end": 10.0, "energy": 0.8}]
        downbeat_times = [0.0, 1.05, 3.6]
        sched = _build_schedule_segments(
            beat_times, segments, 2, 2, 2, 2, downbeat_times=downbeat_times)
        boundary_slot = next(s for s in sched if s["start"] == pytest.approx(2.0))
        assert boundary_slot is not None
        # No slot anywhere should have a non-positive duration.
        assert all(s["duration"] > 0 for s in sched)

    def test_reuse_only_when_slots_exceed_pool(self):
        from music_driven import match_clips
        clips = [{"scene": "a-clip-001", "path": "/x/a.mp4", "duration": 8.0,
                  "score": 0.9, "motion_peak": 4.0}]
        sched = [{"start": i * 4.0, "end": i * 4.0 + 4.0, "duration": 4.0,
                  "energy": 0.5, "n_beats": 2} for i in range(3)]
        edit = match_clips(sched, clips,
                           temporal_exclusion_sec=0, adjacent_gap_sec=0)
        assert len(edit) == 3   # unavoidable rotation fills every slot

    def test_clip_source_strips_only_terminal_suffix(self):
        from music_driven import _clip_source
        assert _clip_source("VID_20250423_082930_00_001-clip-001") == \
            "VID_20250423_082930_00_001"
        assert _clip_source("GX01-scene-042") == "GX01"
        assert _clip_source("name-without-suffix") == "name-without-suffix"

    # ── max_static_slot_sec hard cap (2026-10-07, "Wada music-driven" krok 3) ──
    # The production bug: a stopped-at-roadside 360 clip (confirmed low
    # motion_level, high CLIP score because the FRAME looks nice) won a long
    # slot purely because the music was calm there. The cap must reject it
    # from long slots while leaving it free to win SHORT ones, and must never
    # punish a clip whose motion is merely unmeasured (motion_unknown) or a
    # placeholder (motion_synthetic) rather than confirmed-static.

    def _static_vs_dynamic(self):
        return [
            {"scene": "static-clip-001", "path": "/x/static.mp4", "duration": 8.0,
             "score": 0.95, "motion_peak": 2.0, "motion_level": 1.0},
            {"scene": "dynamic-clip-001", "path": "/x/dynamic.mp4", "duration": 8.0,
             "score": 0.50, "motion_peak": 2.0, "motion_level": 20.0},
        ]

    def test_static_cap_excludes_clip_from_long_slot(self):
        from music_driven import match_clips
        sched = [{"start": 0.0, "end": 6.0, "duration": 6.0, "energy": 0.3, "n_beats": 4}]
        edit = match_clips(sched, self._static_vs_dynamic(),
                           temporal_exclusion_sec=0, adjacent_gap_sec=0,
                           max_static_slot_sec=2.5, static_motion_field="motion_level",
                           static_motion_threshold=5.0)
        assert edit[0]["scene"] == "dynamic-clip-001"

    def test_static_cap_off_by_default_lets_score_win(self):
        # Without the cap, the higher-scored (but static) clip wins — this
        # pins the pre-existing/default behaviour so the cap is opt-in.
        from music_driven import match_clips
        sched = [{"start": 0.0, "end": 6.0, "duration": 6.0, "energy": 0.3, "n_beats": 4}]
        edit = match_clips(sched, self._static_vs_dynamic(),
                           temporal_exclusion_sec=0, adjacent_gap_sec=0)
        assert edit[0]["scene"] == "static-clip-001"

    def test_static_cap_does_not_apply_to_short_slots(self):
        from music_driven import match_clips
        sched = [{"start": 0.0, "end": 2.0, "duration": 2.0, "energy": 0.3, "n_beats": 1}]
        edit = match_clips(sched, self._static_vs_dynamic(),
                           temporal_exclusion_sec=0, adjacent_gap_sec=0,
                           max_static_slot_sec=2.5, static_motion_field="motion_level",
                           static_motion_threshold=5.0)
        assert edit[0]["scene"] == "static-clip-001"

    def test_static_cap_exempts_motion_unknown_clips(self):
        from music_driven import match_clips
        clips = [
            {"scene": "unknown-clip-001", "path": "/x/u.mp4", "duration": 8.0,
             "score": 0.95, "motion_peak": 2.0, "motion_level": 1.0,
             "motion_unknown": True},
            {"scene": "dynamic-clip-001", "path": "/x/dynamic.mp4", "duration": 8.0,
             "score": 0.50, "motion_peak": 2.0, "motion_level": 20.0},
        ]
        sched = [{"start": 0.0, "end": 6.0, "duration": 6.0, "energy": 0.3, "n_beats": 4}]
        edit = match_clips(sched, clips, temporal_exclusion_sec=0, adjacent_gap_sec=0,
                           max_static_slot_sec=2.5, static_motion_field="motion_level",
                           static_motion_threshold=5.0)
        assert edit[0]["scene"] == "unknown-clip-001"

    def test_static_cap_relaxes_when_no_alternative_exists(self):
        # Codex's requirement: never leave a slot empty — the cap is the
        # LAST relaxation, not a hard failure, when nothing else is available.
        from music_driven import match_clips
        clips = [
            {"scene": "static-clip-001", "path": "/x/static.mp4", "duration": 8.0,
             "score": 0.95, "motion_peak": 2.0, "motion_level": 1.0},
        ]
        sched = [{"start": 0.0, "end": 6.0, "duration": 6.0, "energy": 0.3, "n_beats": 4}]
        edit = match_clips(sched, clips, temporal_exclusion_sec=0, adjacent_gap_sec=0,
                           max_static_slot_sec=2.5, static_motion_field="motion_level",
                           static_motion_threshold=5.0)
        assert len(edit) == 1 and edit[0]["scene"] == "static-clip-001"


# ── media_probe: motion_cache_* (dry-run/render motion parity, 2026-10-07) ───
# The "static roadside clip in a long slot" bug traced back to Build Timeline
# (--dry-run) fabricating motion_level=0 for every clip, so the static filter
# never had real data to act on. The fix is a shared motion_cache.json that
# clip_scan.py/insta360_scan.py populate at extraction time and that BOTH
# dry-run and the real render read — these pin the cache contract itself.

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
        def fake_run(cmd, **_):
            for out in [a for a in cmd if a.endswith("%05d.jpg")]:
                for n in (1, 2, 3):
                    Path(out % n).write_bytes(b"x")
            return type("R", (), {"returncode": 0, "stderr": b""})()
        monkeypatch.setattr(insta360_scan.subprocess, "run", fake_run)
        rows = insta360_scan.scan_lrv(
            tmp_path / "a.insv", tmp_path / "raw" / "a.json", 2.0, [90], "h",
            "ffmpeg", lambda items: [[ts, yaw, 0.1] for _, ts, yaw in items], 4.8)
        assert [r[0] for r in rows] == [1.0, 3.0, 4.8]


# ── music_driven.assemble(): per-beat energy and manual includes ─────────────

def _music(n=120, beat=0.5, chorus=(60, 90)):
    e = [1.0 if chorus[0] <= i < chorus[1] else 0.0 for i in range(n)]
    return {"duration": n * beat, "tempo": 60 / beat,
            "beat_times": [i * beat for i in range(n)], "downbeat_times": [],
            "beat_energy": list(e), "onset_energy": list(e), "harm_energy": list(e),
            "section_energy": list(e), "onset_env_perc": [], "segments": [],
            "sr": 22050, "hop": 512}


class _Project:
    """Minimal analysed project; no ffmpeg, no footage."""
    def __init__(self, root, monkeypatch, n=130, music=None, config=""):
        import music_driven
        self.md, self.root, self.mp = music_driven, root, monkeypatch
        self.auto = root / "_autoframe"
        (self.auto / "autocut").mkdir(parents=True)
        (root / "config.ini").write_text(config or "[music_driven]\ndedup_similarity = 0\n")
        self.rows = {f"S{i % 10}-clip-{i:03d}": {"score": 0.5 - i * 0.001,
                                                "avg_brightness": 120, "offset_sec": i * 40}
                     for i in range(n)}
        self.durs = {s: 10.0 for s in self.rows}
        self.motion = {s: 20.0 for s in self.rows}
        self.no_file = set()
        music = music or _music()
        monkeypatch.setattr(music_driven, "analyze_music", lambda _p: music)
        monkeypatch.setattr(music_driven, "_probe_clip_duration",
                            lambda p, _f: self.durs[p.stem] if p.exists() else 0.0)

    def run(self, overrides=None, dry_run=True, top_percent=0.4):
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
        (self.auto / "duration_cache.json").write_text(
            json.dumps({f"{s}.mp4": d for s, d in self.durs.items()}))
        if dry_run:
            out = self.md.assemble(self.root, Path("song.mp3"), dry_run=True,
                                   top_percent=top_percent)
            return json.loads(out.read_text())["sequence"]
        got = {}
        self.mp.setattr(self.md, "render", lambda edit, *a, **k: got.update(edit=edit))
        self.md.assemble(self.root, Path("song.mp3"), output=self.root / "o.mp4",
                         top_percent=top_percent)
        return got["edit"]


class TestIntroSyncEnergy:
    @pytest.mark.parametrize("method", ["segments", "section"])
    def test_chorus_starts_where_the_music_has_it(self, tmp_path, monkeypatch, method):
        music = _music()
        if method == "segments":
            music["segments"] = [{"start": 0.0, "end": 60.0, "energy": 0.5}]
        p = _Project(tmp_path, monkeypatch, music=music, config=(
            f"[music_driven]\ndedup_similarity = 0\nbeats_method = {method}\n"
            "beat_lock = false\n[intro_outro]\nduration = 3\n"))
        seq = p.run()
        # Chorus at 30 s in the track; the first clip starts at 3 s (intro card).
        first = next(s["music_start"] for s in seq if s["energy"] > 0.5)
        assert first + 3.0 == pytest.approx(30.0, abs=2.0)   # ≤ one slow slot
        assert first + 3.0 >= 30.0

    def test_all_per_beat_arrays_cut_together(self):
        from music_driven import _PER_BEAT_KEYS, _drop_beats
        beats = {k: list(range(10)) for k in _PER_BEAT_KEYS}
        beats["harm_energy"] = None
        out = _drop_beats(beats, 4)
        assert out.pop("harm_energy") is None
        assert all(v == list(range(4, 10)) for v in out.values())


class TestManualInclude:
    X = "S9-clip-129"      # lowest score of 130: outside the pool of 50

    @pytest.fixture(params=[True, False], ids=["dry-run", "render"])
    def dry(self, request):
        return request.param

    def _check(self, p, dry, **kw):
        assert self.X not in {s["scene"] for s in p.run({}, dry, **kw)}
        assert self.X in {s["scene"] for s in p.run({self.X: "include"}, dry, **kw)}

    def test_pool_limit_and_top_percent(self, tmp_path, monkeypatch, dry):
        self._check(_Project(tmp_path, monkeypatch), dry, top_percent=0.01)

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

    def test_motion_filter_and_static_cap(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch)
        p.rows[self.X]["score"] = 0.9
        p.motion[self.X] = 0.1
        self._check(p, dry)

    def test_min_clip_score(self, tmp_path, monkeypatch, dry):
        p = _Project(tmp_path, monkeypatch, config=(
            "[music_driven]\ndedup_similarity = 0\nmin_clip_score = 0.45\n"))
        self._check(p, dry)

    def test_sync_ban_spares_include_but_direct_ban_wins(self, tmp_path, monkeypatch, dry):
        import media_probe
        p = _Project(tmp_path, monkeypatch)
        for i in range(10):
            (tmp_path / f"S{i}.mp4").write_bytes(b"x")
        monkeypatch.setattr(media_probe, "creation_epoch", lambda f, _p: 1000.0)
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
        assert "S2-clip-002 — clip too short" in out
        assert "gone-clip-001 — no usable entry" in out


class TestMatchIncluded:
    def _clips(self):
        return [{"scene": f"S{i % 5}-clip-{i:03d}", "path": "x",
                 "duration": [3.0, 6.0, 9.0][i % 3], "score": ((i * 37) % 100) / 500,
                 "motion_peak": 2.0, "motion_norm": ((i * 53) % 100) / 100,
                 "motion_level": float((i * 29) % 20), "camera": "ab"[i % 2],
                 "source_start": i * 97.0, "clip_time_norm": i / 23} for i in range(24)]

    def _sched(self, n=12, energy=None):
        return [{"start": i * 3.0, "end": i * 3.0 + 3, "duration": 3.0, "n_beats": 4,
                 "energy": ((i * 41) % 100) / 100 if energy is None else energy}
                for i in range(n)]

    def _match(self, sched, clips, **kw):
        from music_driven import match_clips
        return match_clips(sched, clips, chron_weight=0.2, max_static_slot_sec=2.5,
                           static_motion_threshold=5.0, **kw)

    def test_no_include_matches_previous_output(self):
        # Sequence produced by match_clips() before includes were reserved.
        golden = [8, 5, 2, 4, 1, 10, 13, 11, 23, 22, 17, 14]
        for kw in ({}, {"included": set()}):
            edit = self._match(self._sched(), self._clips(), **kw)
            assert [int(e["scene"][-3:]) for e in edit] == golden

    def test_more_includes_than_slots(self, capsys):
        clips = self._clips()
        inc = {c["scene"] for c in clips[:8]}
        edit = self._match(self._sched(5), clips, included=inc)
        ranked = sorted((c for c in clips[:8]), key=lambda c: -c["score"])
        assert {e["scene"] for e in edit} == {c["scene"] for c in ranked[:5]}
        out = capsys.readouterr().out
        assert all(c["scene"] in out for c in ranked[5:])

    def test_includes_follow_energy(self):
        clips = [{"scene": f"S{i}-clip-001", "path": "x", "duration": 9.0, "score": 0.1,
                  "motion_peak": 2.0, "motion_norm": 0.5} for i in range(20)]
        clips[0]["motion_norm"], clips[1]["motion_norm"] = 1.0, 0.0
        sched = self._sched(10, energy=0.5)
        sched[6]["energy"], sched[3]["energy"] = 0.95, 0.05
        from music_driven import match_clips
        edit = match_clips(sched, clips, included={"S0-clip-001", "S1-clip-001"})
        assert edit[6]["scene"] == "S0-clip-001"
        assert edit[3]["scene"] == "S1-clip-001"

    def test_equal_includes_spread_over_timeline(self):
        clips = [{"scene": f"S{i}-clip-001", "path": "x", "duration": 9.0, "score": 0.1,
                  "motion_peak": 2.0, "motion_norm": 0.5} for i in range(40)]
        inc = {f"S{i}-clip-001" for i in range(4)}
        from music_driven import match_clips
        edit = match_clips(self._sched(20, energy=0.5), clips, included=inc)
        pos = [i for i, e in enumerate(edit) if e["scene"] in inc]
        assert min(b - a for a, b in zip(pos, pos[1:])) >= 2
        assert pos[0] < 8 and pos[-1] >= 12

    def test_fill_respects_included_neighbour(self):
        # Free slot before an include must not take a clip shot next to it.
        base = {"path": "x", "duration": 9.0, "motion_peak": 2.0, "motion_norm": 0.5}
        clips = [{**base, "scene": "A-clip-001", "score": 0.1, "source_start": 5000.0},
                 {**base, "scene": "B-clip-001", "score": 0.9, "source_start": 5060.0},
                 {**base, "scene": "C-clip-001", "score": 0.5, "source_start": 100.0}]
        from music_driven import match_clips
        sched = self._sched(2, energy=0.5)
        sched[1]["duration"], sched[0]["duration"] = 3.0, 8.0
        clips[0]["duration"] = 4.0        # the include only fits slot 1
        edit = match_clips(sched, clips, included={"A-clip-001"})
        assert [e["scene"] for e in edit] == ["C-clip-001", "A-clip-001"]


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
    @pytest.mark.parametrize("mode", ["segments", "section", "peaks"])
    @pytest.mark.parametrize("first_beat", [0.0, 9.0])
    def test_film_ends_with_the_music(self, tmp_path, monkeypatch, mode, photos, first_beat):
        import json
        music = _music(n=int((self.LEN - first_beat) / 0.5))
        music["duration"] = self.LEN
        music["beat_times"] = [first_beat + t for t in music["beat_times"]]
        music["segments"] = [{"start": 0.0, "end": self.LEN, "energy": 0.5}]
        if mode == "peaks":
            fps = 22050 / 512
            env = [0.0] * int(self.LEN * fps)
            for t in range(int(first_beat) + 1, int(self.LEN), 2):
                env[int(t * fps)] = 1.0
            music["onset_env_perc"] = env
        cfg = "beats_auto = true" if mode == "peaks" else f"beats_method = {mode}"
        p = _Project(tmp_path, monkeypatch, music=music, config=(
            f"[music_driven]\ndedup_similarity = 0\n{cfg}\n"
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
        assert film >= self.LEN - music_ss - 1.5 - rounding      # tail-fill threshold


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
        (8273, 321.4, (10, 2, 6)),
        (16000, 321.4, (17, 3, 6)),
        (16000, 0, (22, 4, 7)),          # no track → 240 s
        (300, 240, (10, 2, 6)),          # lower limits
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
        assert got == {"total_sec": 3000, "min_gap": 10, "interval": 2, "clip_dur": 6}

    def test_without_configured_cameras_every_directory_is_one(self, tmp_path, monkeypatch):
        assert self._suggest(tmp_path, monkeypatch, {})["total_sec"] == 9000

    def test_form_cameras_win_over_saved_ones(self, tmp_path, monkeypatch):
        saved = {"cameras": ["a"], "cam_no_trim": {"b": 1},
                 "selected_track": str(tmp_path / "song.mp3")}
        assert self._suggest(tmp_path, monkeypatch, saved, "b,c")["min_gap"] == 15
        assert self._suggest(tmp_path, monkeypatch, saved, "")["total_sec"] == 3000


class TestLowPool:
    def _low(self, p):
        import json
        p.run()
        return json.loads((p.auto / "preview_sequence.json").read_text()).get("low_pool")

    def test_warns_below_two_clips_per_slot(self, tmp_path, monkeypatch, capsys):
        p = _Project(tmp_path, monkeypatch, n=40)
        low = self._low(p)
        assert low["clips"] == 40 and low["slots"] > 20
        assert "Lower Min gap" in capsys.readouterr().out

    def test_clips_outside_the_capped_pool_count(self, tmp_path, monkeypatch):
        # The pool stops at 2 per slot, so one static clip in it is not a shortage.
        p = _Project(tmp_path, monkeypatch, n=300)
        p.motion["S0-clip-000"] = 0.0
        assert self._low(p) is None
        for s in list(p.rows)[30:]:
            p.motion[s] = 0.0
        assert self._low(p) is not None


# ── Photo slots ──────────────────────────────────────────────────────────────

def _slots(*cuts):
    return [{"start": a, "end": b, "duration": b - a, "energy": 0.5, "n_beats": 4}
            for a, b in zip(cuts, cuts[1:])]


class TestPlacePhotos:
    BEATS = [i * 0.5 for i in range(121)]

    def place(self, slots, n, energy=lambda a, b: 0.5, points=None, min_slot=0.8):
        from music_driven import place_photos
        return place_photos(slots, [f"/p/{i}.jpg" for i in range(n)],
                            points or self.BEATS, energy, min_slot)

    def check(self, base, out, points, gap=10.0):
        assert out[0]["start"] == base[0]["start"] and out[-1]["end"] == base[-1]["end"]
        kinds = [s.get("type") == "photo" for s in out]
        assert not kinds[0] and not kinds[-1]
        photos = [s for s in out if s.get("type") == "photo"]
        assert all(s["start"] >= base[0]["start"] + 15 - 1e-3 for s in photos)
        assert all(b["start"] - a["end"] >= gap - 1e-3 for a, b in zip(photos, photos[1:]))
        old_cuts = {s["start"] for s in base}
        for i, s in enumerate(out):
            assert s["duration"] == pytest.approx(s["end"] - s["start"])
            if i:
                assert s["start"] == out[i - 1]["end"]
            if kinds[i]:
                assert 2.0 <= s["duration"] <= 3.5
                assert s["start"] in points and s["end"] in points
            else:
                assert s["duration"] >= 0.8
                assert s["start"] in old_cuts or kinds[i - 1]

    def test_calmest_place_in_every_part(self):
        base = _slots(*range(0, 61, 2))
        calm = (20.0, 38.0, 52.0)
        out, skipped = self.place(
            base, 3, lambda a, b: min(abs((a + b) / 2 - c) for c in calm))
        self.check(base, out, self.BEATS)
        photos = [s for s in out if s.get("type") == "photo"]
        assert not skipped and [s["path"] for s in photos] == ["/p/0.jpg", "/p/1.jpg", "/p/2.jpg"]
        for s, c in zip(photos, calm):
            assert abs((s["start"] + s["end"]) / 2 - c) <= 0.5

    def test_other_cuts_stay(self):
        base = _slots(*range(0, 61, 2))
        out, _ = self.place(base, 1, lambda a, b: abs(a - 21.0))
        cuts = {s["start"] for s in out}
        assert {s["start"] for s in base} - cuts == {22}      # the one under the photo
        assert cuts - {s["start"] for s in base} == {21.0, 23.0}

    def test_ideal_length_when_it_fits(self):
        out, _ = self.place(_slots(*range(0, 76, 5)), 1,
                            points=[i * 0.5 for i in range(151)])
        assert [s["duration"] for s in out if s.get("type") == "photo"] == [2.5]

    def test_neighbours_keep_the_minimum(self):
        # 1.4 s slots on a 0.7 s grid: a 0.7 s remainder is below the 0.8 s minimum.
        beats = [round(i * 0.7, 3) for i in range(41)]
        base = _slots(*beats[::2])
        out, skipped = self.place(base, 1, lambda a, b: a, points=beats)
        assert not skipped
        self.check(base, out, beats)

    def test_spacing_shrinks_before_photos_are_skipped(self):
        base = _slots(*range(0, 61, 2))
        out, log = self.place(base, 5)                 # 9 s per photo
        placed = [s for s in out if s.get("type") == "photo"]
        assert len(placed) == 5 and len(log) == 1 and "spacing reduced from 10s to" in log[0]
        gap = float(log[0].split(" to ")[1].split("s")[0])
        assert 4 <= gap < 10
        self.check(base, out, self.BEATS, gap)

    def test_too_many_photos_are_skipped_by_name(self):
        base = _slots(*range(0, 61, 2))
        out, log = self.place(base, 20)
        self.check(base, out, self.BEATS, 4.0)
        placed = [s["path"] for s in out if s.get("type") == "photo"]
        skipped = [line for line in log if "skipped" in line]
        assert 6 <= len(placed) and len(placed) + len(skipped) == 20
        assert all(".jpg" in line for line in skipped)

    def test_wide_spacing_stays_when_shrinking_does_not_help(self):
        # No beats in the last third: that photo cannot be placed anyway.
        base = _slots(*range(0, 61, 2))
        out, log = self.place(base, 3, points=[p for p in self.BEATS if p < 44])
        self.check(base, out, self.BEATS, 10.0)
        assert len(log) == 1 and "skipped" in log[0]

    def test_peaks_mode_uses_cut_points(self):
        cuts = (0, 1.7, 4.0, 5.1, 6.3, 9.0, 10.2, 12.9, 14.0, 16.3, 18.0, 20.7, 22.0, 24.5, 26.0)
        base = _slots(*cuts)
        out, _ = self.place(base, 1, points=list(cuts))
        self.check(base, out, cuts)
        assert any(s.get("type") == "photo" for s in out)
        assert {s["start"] for s in out} <= set(cuts)

    def test_no_photos_no_change(self):
        base = _slots(0, 2, 4)
        assert self.place(base, 0) == (base, [])

    @pytest.mark.parametrize("n", [130, 12])
    @pytest.mark.parametrize("dry_run", [True, False])
    def test_film_keeps_length_and_order(self, tmp_path, monkeypatch, dry_run, n):
        import json
        p = _Project(tmp_path, monkeypatch, n=n)
        plain = p.run(dry_run=dry_run, top_percent=1.0)
        paths = [tmp_path / f"p{i}.jpg" for i in range(4)]
        for f in paths:
            f.write_bytes(b"x")
        (p.auto / "photo_selection.json").write_text(
            json.dumps({"photos": [str(f) for f in paths]}))
        seq = p.run(dry_run=dry_run, top_percent=1.0)
        photos = [s for s in seq if s.get("type") == "photo"]
        got = [s["path"] for s in photos]
        assert got and got == [str(f) for f in paths if str(f) in got]
        if n == 130:
            assert len(got) == 4
        assert not {seq[0].get("type"), seq[-1].get("type")} & {"photo"}
        clips = [s["scene"] for s in seq if s.get("type") != "photo"]
        assert len(clips) == len(set(clips))
        t = 0.0
        for s in seq:
            assert s["music_start"] == pytest.approx(t, abs=0.1)
            t += s["duration"]
        if n == 130:
            assert t == pytest.approx(sum(s["duration"] for s in plain), abs=0.2)
        else:                                  # too few clips: shorter film, no reuse
            assert len(clips) <= n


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
        import media_probe
        import music_driven
        cap = {}
        real = music_driven.match_clips
        def spy(schedule, clips, **kw):
            cap.update(clips=clips, **kw)
            return real(schedule, clips, **kw)
        monkeypatch.setattr(music_driven, "match_clips", spy)
        p = _Project(tmp_path, monkeypatch)
        starts = {f"S{i}": 1.79e9 + i * 600 for i in range(10)}
        starts["S9"] += 60 * self.DAY
        (tmp_path / "cam").mkdir()
        for s in starts:
            (tmp_path / "cam" / f"{s}.mov").write_bytes(b"x")
        monkeypatch.setattr(media_probe, "creation_epoch", lambda f, _p: starts[f.stem])
        seq = p.run()
        norm = {c["scene"]: c["clip_time_norm"] for c in cap["clips"]}
        out = {k: v for k, v in norm.items() if k.startswith("S9")}
        rest = [v for k, v in norm.items() if k not in out]
        assert out and set(out.values()) == {None}
        assert min(rest) == 0.0 and max(rest) == 1.0
        assert cap["adjacent_gap_sec"] == pytest.approx(720)     # 600 s × 1.2
        assert any(s["scene"].startswith("S9") for s in seq)
        assert "S9.mov" in capsys.readouterr().out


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
        assert got == (90.0, 90.0, 90.0) and end == (87.0, False)

    def test_silence_after_a_sudden_stop(self, monkeypatch):
        (fade, audible, _), (end, moved) = self.end(monkeypatch, "silence")
        assert audible == pytest.approx(80, abs=0.2) and audible - fade < 1
        assert end == pytest.approx(77, abs=0.2) and moved       # the card fits before it

    def test_fade_carries_the_end_card(self, monkeypatch):
        (fade, audible, _), (end, _) = self.end(monkeypatch, "fade")
        assert fade == pytest.approx(80.3, abs=0.6)
        assert audible == pytest.approx(85, abs=0.3)
        assert end == fade

    def test_long_fade_shortens_the_film_by_8_s_at_most(self, monkeypatch):
        (fade, audible, _), (end, _) = self.end(monkeypatch, "long fade")
        assert audible == pytest.approx(80, abs=1.0)
        assert audible - fade == pytest.approx(8, abs=0.11) and end == fade

    def test_quiet_ending_is_not_a_fade(self, monkeypatch):
        (fade, audible, _), (end, _) = self.end(monkeypatch, "quiet ending")
        assert audible == pytest.approx(87, abs=0.2) and audible - fade < 1
        assert end == pytest.approx(84, abs=0.2)

    def test_without_cards_the_film_ends_with_the_sound(self, monkeypatch):
        for case in ("fade", "silence", "quiet ending"):
            (_, audible, _), (end, _) = self.end(monkeypatch, case, card=0.0, beats=range(90))
            assert end == audible

    def test_beat_within_a_second_is_used(self, monkeypatch):
        (fade, audible, _), _ = self.end(monkeypatch, "fade")
        assert self.end(monkeypatch, "fade", beats=[fade - 5, fade - 0.8])[1][0] == fade - 0.8
        assert self.end(monkeypatch, "fade", beats=[fade - 1.2])[1][0] == fade
        # Never so late that the card would outlast the music.
        latest = self.end(monkeypatch, "silence")[1][0]
        assert self.end(monkeypatch, "silence", beats=[latest + 0.2, latest - 0.9])[1][0] == latest - 0.9

    def test_unmeasurable_track_uses_the_file_length(self, monkeypatch, capsys):
        import music_driven
        self.track(monkeypatch, None)
        assert music_driven.last_shot_end(Path("x"), 90.0, 3.0, []) == (87.0, False)
        self.track(monkeypatch, [(90, -120, -120)])
        assert music_driven.last_shot_end(Path("x"), 90.0, 3.0, []) == (87.0, False)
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
