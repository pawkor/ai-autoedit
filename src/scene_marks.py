"""Bans, includes and the saved timeline across a rescan.

They are stored by scene name, but -clip-NNN / -scene-NNN are only counters: a
new scan may give the same number to another moment. snapshot() records where
every scene is before the scenes are rebuilt; transfer() afterwards moves the
marks to the scenes that now cover the same footage.
"""
import csv
import json
from pathlib import Path

from cameras import CAMERA_360
from scene_id import is_photo, source_of

POSITIONS_FILE = "scene_positions.json"
RENAMED_FILE = "renamed_scenes.json"     # {old: new}, left by insta360_scan.rename_old_clips()

MIN_SHARED = 0.5     # of the shorter scene
_TOLERANCE_S = 0.1   # offset_sec is stored with 1-3 decimals

# {scene: (start, length[, view])}; a value is None when unknown. view: which way a clip of
# the 360 camera looks, the same moment in another view is another clip.
Positions = dict[str, tuple]


def _view(position: tuple) -> str:
    return position[2] if len(position) > 2 else ""


def _num(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_positions(auto_dir: Path) -> Positions:
    """Positions of the scenes in the pool. Photos have none."""
    from pipeline import _read_scene_times
    scores = auto_dir / "scene_scores_allcam.csv"
    if not scores.exists():
        scores = auto_dir / "scene_scores.csv"
    if not scores.exists():
        return {}
    with open(scores, newline="") as fh:
        rows = {r["scene"]: r for r in csv.DictReader(fh) if r.get("scene")}
    lengths = {k.removesuffix(".mp4"): _num(v)
               for k, v in _read_json(auto_dir / "duration_cache.json").items()}
    detected = _read_scene_times(auto_dir / "csv")
    positions: Positions = {}
    for scene, row in rows.items():
        if is_photo(scene):
            continue
        start = _num(row.get("offset_sec"))
        csv_start, csv_length = detected.get(scene, (None, None))
        positions[scene] = (csv_start if start is None else start,
                            lengths.get(scene) if csv_length is None else csv_length,
                            *([row["view"]] if row.get("view") else []))
    return positions


def snapshot(auto_dir: Path) -> None:
    """Save the current positions. Those left by a failed run win: the marks
    still refer to them."""
    path = auto_dir / POSITIONS_FILE
    positions = {**read_positions(auto_dir), **_read_json(path)}
    auto_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(positions))
    tmp.replace(path)


def _same(a, b) -> bool:
    """Same start and view and, where both are known, same length."""
    (start_a, len_a), (start_b, len_b) = a[:2], b[:2]
    return (_view(a) == _view(b) and start_a is not None and start_b is not None
            and abs(start_a - start_b) < _TOLERANCE_S
            and (len_a is None or len_b is None or abs(len_a - len_b) < _TOLERANCE_S))


def _find(scene: str, old: Positions, new: Positions, by_source: dict) -> str | None:
    """The scene that now shows what `scene` showed, or None."""
    start, length = old.get(scene, (None, None))[:2]
    if start is None:
        return None
    if scene in new and _same(new[scene], old[scene]):
        return scene
    if not length:
        return None
    shared = []
    for name in by_source.get(source_of(scene), ()):
        n_start, n_length = new[name][:2]
        if n_start is None or not n_length or _view(new[name]) != _view(old[scene]):
            continue
        common = min(start + length, n_start + n_length) - max(start, n_start)
        if common > 0 and common >= MIN_SHARED * min(length, n_length):
            shared.append((common, name, abs(n_start + n_length / 2 - start - length / 2)))
    if not shared:
        return None
    # When one scene contains the other several may tie. A new clip length alone
    # keeps the numbering, so the same name is then the same moment.
    best = max(shared)[0] - _TOLERANCE_S
    return min((s for s in shared if s[0] >= best),
               key=lambda s: (s[1] != scene, s[2], s[1]))[1]


def _where(scene: str, old: Positions) -> str:
    start = old.get(scene, (None,))[0]
    at = "unknown position" if start is None else f"{int(start // 60)}:{start % 60:04.1f}"
    return f"{source_of(scene)} at {at}"


def move_marks(marks: dict, old: Positions, new: Positions) -> tuple[dict, list[str]]:
    """(marks under the new scene names, log lines)."""
    by_source: dict[str, list[str]] = {}
    for name in new:
        by_source.setdefault(source_of(name), []).append(name)
    moved: dict = {}
    origin: dict[str, str] = {}
    lines: list[str] = []
    fate: dict[str, str] = {}
    for scene, mark in marks.items():
        target = scene if is_photo(scene) else _find(scene, old, new, by_source)
        if target is None:
            fate[scene] = "removed"
            lines.append(f"  ! {mark} removed: {scene} ({_where(scene, old)}): "
                         f"no matching scene")
            continue
        fate[scene] = "unchanged" if target == scene else "moved"
        if target in moved and (mark == "include") != (moved[target] == "include"):
            lost = scene if mark == "include" else origin[target]
            lines.append(f"  ! include dropped: {lost} ({_where(lost, old)}): "
                         f"{target} is banned")
            fate[lost] = "removed"
        if target not in moved or moved[target] == "include":
            moved[target], origin[target] = mark, scene
        if fate[scene] == "moved":
            lines.append(f"  {mark} moved: {scene} -> {target} ({_where(scene, old)})")
    fates = list(fate.values())
    lines.append("  Bans and includes: " + ", ".join(
        f"{fates.count(k)} {k}" for k in ("unchanged", "moved", "removed")))
    return moved, lines


def rename_slots(slots, names: dict[str, str]) -> None:
    """Point the slots of a timeline at the new names of the same clips."""
    for slot in slots if isinstance(slots, list) else []:
        old = slot.get("scene") or ""
        if old not in names:
            continue
        for key in ("scene", "clip_path", "frame_path", "frame_url"):
            if isinstance(slot.get(key), str):
                slot[key] = slot[key].replace(old, names[old]).replace(f"{names[old]}_f0.", f"{names[old]}.")
        if "camera" in slot:
            slot["camera"] = CAMERA_360


def rename_marks(params: dict, auto_dir: Path) -> None:
    """Bring the marks and the timeline of a job to the new names of 360 clips."""
    names = _read_json(auto_dir / RENAMED_FILE)
    if not names:
        return
    if params.get("manual_overrides"):
        params["manual_overrides"] = {names.get(k, k): v for k, v in params["manual_overrides"].items()}
    rename_slots(params.get("manual_timeline"), names)
    (auto_dir / RENAMED_FILE).unlink()


def _timeline_moved(slots, old: Positions, new: Positions) -> bool:
    for slot in slots if isinstance(slots, list) else []:
        scene = slot.get("scene") or ""
        if slot.get("type") == "photo" or is_photo(scene):
            continue
        if scene not in old or scene not in new or not _same(old[scene], new[scene]):
            return True
    return False


def transfer(params: dict, auto_dir: Path, new: Positions) -> tuple[bool, list[str]]:
    """Bring params and the files in auto_dir from the snapshot to the new
    positions, then drop the snapshot. Returns (anything changed, log lines)."""
    rename_marks(params, auto_dir)
    path = auto_dir / POSITIONS_FILE
    if not path.exists():
        return False, []
    if not new:
        return False, ["  ! No scene positions after the scan: bans and includes not checked"]
    old: Positions = {k: tuple(v) for k, v in _read_json(path).items()}
    changed, lines = False, []

    marks = params.get("manual_overrides")
    if marks:
        moved, lines = move_marks(marks, old, new)
        changed = moved != marks
        (auto_dir / "manual_overrides.json").write_text(json.dumps(moved))
        params["manual_overrides"] = moved

    sequence = auto_dir / "preview_sequence.json"
    if (_timeline_moved(params.get("manual_timeline"), old, new)
            or _timeline_moved(_read_json(sequence).get("sequence"), old, new)):
        params["manual_timeline"] = None
        sequence.unlink(missing_ok=True)
        changed = True
        lines.append("  ! Timeline cleared: its scenes changed. Run Build Timeline again")

    path.unlink()
    return changed, lines
