"""What a recording is called and what its camera does in the film, for every module."""
import configparser
from pathlib import Path

from media_probe import INSV_EXT, is_time_source

CAMERA_360 = "360"
SUFFIX_360 = f"-{CAMERA_360}"


def source_name(recording: Path) -> str:
    """Name its clips start with. A 360 recording may share its file name with one
    of another camera, so it gets a suffix."""
    stem = Path(recording).stem
    return stem + SUFFIX_360 if Path(recording).suffix.lower() == INSV_EXT else stem


def recordings(work_dir: Path) -> dict[str, Path]:
    """{source name: file} of everything recorded for a project."""
    return {source_name(f): f for f in sorted(Path(work_dir).rglob("*"))
            if is_time_source(f) and "_autoframe" not in f.parts}


def project_cameras(work_dir: Path) -> list[str]:
    """[job] cameras of a project, in its order; cam_a, cam_b when there is no list."""
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        cp.read(Path(work_dir) / "config.ini")
    except configparser.Error:
        return []
    listed = cp.get("job", "cameras", fallback="") or ",".join(
        cp.get("job", k, fallback="") for k in ("cam_a", "cam_b"))
    return list(dict.fromkeys(c.strip() for c in listed.split(",") if c.strip()))


def film_roles(cameras: list[str], phones: set[str] = frozenset()) -> dict[str, str]:
    """
    {camera: the camera it counts as in the film}, in the order of the pattern letters.
    The first one looks ahead (a), the second sideways and back (b); "back" is never the
    first while there is another. 360 footage has no views ahead: it counts as the second
    camera, or is the second one itself. Phones come last.
    """
    riding = sorted((c for c in cameras if c != CAMERA_360),
                    key=lambda c: (c in phones, c.lower() == "back"))
    roles = {c: c for c in riding}
    if CAMERA_360 in cameras:
        second = [c for c in riding if c not in phones][1:2]
        roles[CAMERA_360] = second[0] if second else CAMERA_360
        if not second:
            order = [c for c in riding if c not in phones] + [CAMERA_360] + [c for c in riding if c in phones]
            roles = {c: roles[c] for c in order}
    return roles
