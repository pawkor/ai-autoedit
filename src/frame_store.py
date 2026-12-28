"""Embeddings of the frames rated by Analyze (clip_scan.py, phase frames), kept so
that a new taste model or a new plan never has to decode the clips again."""
from __future__ import annotations

from pathlib import Path

import numpy as np

NAME = "frame_embeddings.npz"


def save(auto_dir: Path, embeddings: dict[str, np.ndarray], model: str) -> None:
    """embeddings: {scene: one row per scored frame}; model: the backbone they are from."""
    names = sorted(embeddings)
    rows = [np.asarray(embeddings[n], np.float16) for n in names]
    part = auto_dir / f"{NAME}.tmp"
    with open(part, "wb") as f:
        np.savez(f, names=np.array(names), counts=np.array([len(r) for r in rows], int), model=model,
                 embeddings=np.concatenate(rows) if rows else np.zeros((0, 0), np.float16))
    part.replace(auto_dir / NAME)


def backbone(auto_dir: Path) -> str | None:
    try:
        with np.load(auto_dir / NAME) as z:
            return str(z["model"])
    except (OSError, ValueError, KeyError):
        return None


def load(auto_dir: Path, model: str | None = None) -> dict[str, np.ndarray]:
    """{scene: embeddings of its frames}; {} without the file, or when model is
    given and the file comes from another one."""
    try:
        with np.load(auto_dir / NAME) as z:
            if model is not None and str(z["model"]) != model:
                return {}
            ends = np.cumsum(z["counts"])
            return dict(zip(z["names"].tolist(), np.split(z["embeddings"], ends[:-1])))
    except (OSError, ValueError, KeyError):
        return {}
