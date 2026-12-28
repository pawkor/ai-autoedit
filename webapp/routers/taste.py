"""routers/taste.py — /api/taste/*: rating pairs of clips, and learning from it (src/taste.py)."""
import asyncio
import re
import sys
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import FileResponse

import webapp.state as _state
from webapp.state import SCRIPT_DIR, jobs

import taste
import taste_model

router = APIRouter()

_worker: threading.Thread | None = None
_pool: tuple[float, "taste.Pool"] | None = None
_training: dict = {"state": "idle"}      # idle | queued | running | failed, "error"
_task: asyncio.Task | None = None
_writing = threading.Lock()


def _busy() -> bool:
    """Whether anything else needs the machine: clips can wait."""
    return _training["state"] in ("queued", "running") or any(
        j.status in ("running", "queued") or j.shorts_running or getattr(j, "_timeline_building", False)
        for j in list(jobs.values()))


def _prepare() -> None:
    global _pool
    try:
        if _pool is None or time.time() - _pool[0] > 3600:
            _pool = (time.time(), taste.Pool(Path(_state.DATA_ROOT or _state.BROWSE_ROOT)))
        taste.prepare(_pool[1], stop=_busy)
    except Exception as e:
        print(f"[taste] preparing clips failed: {type(e).__name__}: {e}", flush=True)


def _wake() -> None:
    global _worker
    if (_worker is None or not _worker.is_alive()) and not _busy():
        _worker = threading.Thread(target=_prepare, daemon=True)
        _worker.start()


def _state_now() -> dict:
    done = taste.ratings()
    ready = taste.waiting(done)
    return {"rated": len(done), "needed": taste_model.MIN_RATINGS, "ready": len(ready),
            "next": [{"id": p["id"], "a": p["a"], "b": p["b"]} for p in ready[:5]],
            "paused": _busy(), "training": _training, "enabled": taste_model.enabled(),
            "report": taste.read_json(taste.home() / "report.json")}


@router.get("/api/taste")
def taste_state():
    _wake()
    return _state_now()


@router.post("/api/taste/rate")
def taste_rate(data: dict = Body(...)):
    with _writing:
        try:
            taste.rate(int(data["pair"]), str(data["choice"]))
        except (KeyError, TypeError, ValueError) as e:
            raise HTTPException(409, str(e))
    _wake()
    return _state_now()


@router.post("/api/taste/undo")
def taste_undo():
    with _writing:
        if taste.undo() is None:
            raise HTTPException(409, "nothing to undo")
    return _state_now()


@router.get("/api/taste/clip/{clip_id}")
def taste_clip(clip_id: str):
    path = taste.home() / "clips" / f"{clip_id}.mp4"
    if not re.fullmatch(r"[0-9a-f]{16}", clip_id) or not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=86400"})


@router.put("/api/taste/settings")
def taste_settings(data: dict = Body(...)):
    taste.write_json(taste.home() / "settings.json", {"enabled": bool(data.get("enabled"))})
    return _state_now()


@router.post("/api/taste/train")
async def taste_train():
    global _task
    if _training["state"] in ("queued", "running"):
        raise HTTPException(409, "already learning")
    if len(taste.ratings()) < taste_model.MIN_RATINGS:
        raise HTTPException(409, f"{taste_model.MIN_RATINGS} ratings are needed")
    _training.clear()
    _training["state"] = "queued"
    _task = asyncio.create_task(_train())
    return _state_now()


async def _train() -> None:
    last = ""
    try:
        async with _state.job_semaphore:
            _training["state"] = "running"
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-u", str(SCRIPT_DIR / "taste_model.py"), "train",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=str(SCRIPT_DIR))
            try:
                async for raw in proc.stdout:
                    if line := raw.decode("utf-8", errors="replace").rstrip():
                        last = line
                        print(f"[taste] {line}", flush=True)
                await proc.wait()
            finally:
                if proc.returncode is None:
                    proc.terminate()
        if proc.returncode:
            raise RuntimeError(last or f"exit {proc.returncode}")
        _training["state"] = "idle"
    except Exception as e:
        _training.update(state="failed", error=str(e)[:300])
