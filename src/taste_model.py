"""
taste_model.py — learns from the pairs rated in Studio which shots the user likes,
and rates frames with it when it does so better than the present quality.

A linear value of a frame (its SigLIP2 embedding, CLIP, aesthetics, sharpness and
the movement in the clip), fitted so that the preferred clip of a pair gets more:
a strongly regularised logistic regression on the differences between the two.

CLI: taste_model.py train — score the frames of rated clips (GPU), fit, check, save
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __name__ == "__main__":       # many small systems: held_out() runs them side by side
    os.environ["OPENBLAS_NUM_THREADS"] = "1"

import numpy as np

import picture
import taste
from edit_plan import _scale

MIN_RATINGS = 150
MARGIN = 0.03                    # agreement points it has to win by
_SCALARS = ("clip", "aes", "sharp", "motion")
_RIDGE = (0.3, 1.0, 3.0, 10.0, 30.0)
_SCALAR_SIZE = (0.5, 1.5)        # of the scalars next to the whole embedding
_WEAK = (0.0, 0.25)              # weight of a ban or include next to a rating
_FOLDS, _INNER, _ROUNDS = 8, 4, 2


# ── Fitting ───────────────────────────────────────────────────────────────────

def fit(K: np.ndarray, y: np.ndarray, weight: np.ndarray, ridge: float) -> np.ndarray:
    """Weights of the training pairs, so that K[new, train] @ result is the log-odds
    of a being better. K: products of pair differences; y: 1, 0 or 0.5 for no difference."""
    a = np.zeros(len(y))
    for _ in range(25):
        p = 1 / (1 + np.exp(-np.clip(f := K @ a, -30, 30)))
        curve = np.maximum(weight * p * (1 - p), 1e-6)
        new = np.linalg.solve(K + np.diag(ridge / curve), f + weight * (y - p) / curve)
        done = np.abs(new - a).max() < 1e-4 * (1e-3 + np.abs(new).max())
        a = new
        if done:
            break
    return a


def _loss(f: np.ndarray, y: np.ndarray) -> np.ndarray:
    return np.logaddexp(0, f) - y * f


class Data:
    """Rated pairs, then weak pairs, as differences of standardised clip values."""

    def __init__(self, clips: dict[str, dict], pairs: list[tuple[str, str, float, bool]],
                 weak: list[tuple[str, str]]):
        """clips: {id: {"emb", "clip", "aes", "sharp" (per frame), "motion", "project", "source", "time"}};
        pairs: (a, b, 1 | 0 | 0.5, is a repeat); weak: (better, worse)."""
        ids = sorted({c for p in [*pairs, *weak] for c in p[:2]})
        at = {c: i for i, c in enumerate(ids)}
        emb = np.stack([np.mean(np.asarray(clips[c]["emb"], np.float32), 0) for c in ids])
        raw = np.stack([scalars(clips[c]).mean(0) for c in ids])
        self.emb_mean = emb.mean(0)
        self.emb_size = float(np.sqrt(((emb - self.emb_mean) ** 2).sum(1).mean())) + 1e-9
        self.raw_mean = np.nanmean(raw, 0)
        self.raw_size = np.nanstd(raw, 0) + 1e-9
        X = (emb - self.emb_mean) / self.emb_size
        S = np.nan_to_num((raw - self.raw_mean) / self.raw_size) / np.sqrt(raw.shape[1])
        a = np.array([at[p[0]] for p in [*pairs, *weak]])
        b = np.array([at[p[1]] for p in [*pairs, *weak]])
        self.D, self.S = X[a] - X[b], S[a] - S[b]
        self.y = np.array([p[2] for p in pairs] + [1.0] * len(weak))
        self.n = len(pairs)
        self.repeat = np.array([p[3] for p in pairs], bool)
        K, Ks = self.D @ self.D.T, self.S @ self.S.T
        self.K = {s: (K + s * s * Ks).astype(float) for s in _SCALAR_SIZE}
        near = np.array([[i == j or taste.neighbours(clips[c], clips[d]) for j, d in enumerate(ids)]
                         for i, c in enumerate(ids)])
        self.touch = near[np.ix_(a, a)] | near[np.ix_(a, b)] | near[np.ix_(b, a)] | near[np.ix_(b, b)]

    def train_on(self, rows: np.ndarray, test: np.ndarray) -> np.ndarray:
        """rows without anything that shows the clips of test, or their neighbours."""
        return rows[~self.touch[np.ix_(rows, test)].any(1)]

    def predict(self, train: np.ndarray, test: np.ndarray, how: tuple) -> np.ndarray:
        ridge, size, weak = how
        train = train[(train < self.n) | (weak > 0)]
        if not len(train):
            return np.zeros(len(test))
        K, w = self.K[size], np.where(train < self.n, 1.0, weak)
        return K[np.ix_(test, train)] @ fit(K[np.ix_(train, train)], self.y[train], w, ridge)

    def choose(self, rows: np.ndarray, rnd: np.random.Generator) -> tuple:
        """Settings that predict held-out ratings among rows best."""
        rated = rows[rows < self.n]
        parts = np.array_split(rnd.permutation(rated), _INNER)
        splits = [(self.train_on(np.setdiff1d(rows, t), t), t) for t in parts if len(t)]
        ways = [(r, s, w) for w in _WEAK if not w or (rows >= self.n).any()
                for s in _SCALAR_SIZE for r in _RIDGE]
        return min(ways, key=lambda how: sum(_loss(self.predict(tr, t, how), self.y[t]).sum() for tr, t in splits))


def held_out(data: Data, part: float = 1.0, seed: int = 0, rounds: int = _ROUNDS) -> np.ndarray:
    """Log-odds of every rated pair from models that never saw its clips or their
    neighbours, with the settings chosen without it as well. part: share of the
    training ratings to use."""
    out = np.zeros((rounds, data.n))

    def one(job: tuple[int, np.ndarray]) -> None:
        i, test = job
        rnd = np.random.default_rng([seed, i, int(test[0])])
        rows = np.setdiff1d(np.arange(data.n), test)
        if part < 1:
            rows = np.sort(rnd.choice(rows, int(len(rows) * part), replace=False))
        train = data.train_on(np.concatenate([rows, np.arange(data.n, len(data.y))]), test)
        out[i, test] = data.predict(train, test, data.choose(train, rnd))

    jobs = [(i, t) for i in range(rounds)
            for t in np.array_split(np.random.default_rng([seed, i]).permutation(data.n), _FOLDS) if len(t)]
    side_by_side = os.environ.get("OPENBLAS_NUM_THREADS") == "1"
    with ThreadPoolExecutor(min(8, os.cpu_count() or 1) if side_by_side else 1) as pool:
        list(pool.map(one, jobs))
    return out.mean(0)


def agreement(value: np.ndarray, y: np.ndarray) -> np.ndarray:
    """1 where the higher value was preferred, 0 where not, 0.5 where values are even."""
    return np.where(value == 0, 0.5, (value > 0) == (y > 0.5))


def check(data: Data, now: np.ndarray, report=lambda line: None) -> dict:
    """What the window shows, and whether the model may be used. now: difference in
    present quality (rows: pairs, columns: ways of measuring it; the best one counts)."""
    value = held_out(data)
    clear = (data.y[:data.n] != 0.5) & ~data.repeat
    y = data.y[:data.n]
    model = agreement(value[clear], y[clear])
    present = max((agreement(col[clear], y[clear]) for col in now.T), key=np.mean)
    report(f"  agreement on {clear.sum()} pairs: model {model.mean():.1%}, present quality {present.mean():.1%}")
    rnd = np.random.default_rng(0)
    draws = rnd.integers(0, len(model), (4000, len(model)))
    won = np.percentile((model - present)[draws].mean(1), [2.5, 97.5])
    sure = np.percentile(model[draws].mean(1), [2.5, 97.5])
    # Would more ratings help? Compare with models that got half of them.
    half = np.mean([_loss(held_out(data, 0.5, seed, 1), y) for seed in (1, 2, 3)], 0)
    gain = (half - _loss(value, y))[~data.repeat]
    return {"pairs": int(clear.sum()), "model": round(float(model.mean()), 4),
            "model_range": [round(float(v), 4) for v in sure],
            "present": round(float(present.mean()), 4),
            "won_range": [round(float(v), 4) for v in won],
            "more_helps": bool(gain.mean() > max(0.004, 2 * gain.std() / np.sqrt(len(gain)))),
            "accepted": bool(won[0] > 0 and sure[0] > 0.5 and (model - present).mean() >= MARGIN)}


def final(data: Data) -> tuple[np.ndarray, np.ndarray, tuple]:
    """Weights for the standardised embedding and scalars, and the settings used."""
    rows = np.arange(len(data.y))
    ridge, size, weak = how = data.choose(rows, np.random.default_rng(0))
    if not weak:
        rows = rows[:data.n]
    a = fit(data.K[size][np.ix_(rows, rows)], data.y[rows], np.where(rows < data.n, 1.0, weak), ridge)
    return data.D[rows].T @ a, size * size * (data.S[rows].T @ a) / np.sqrt(data.S.shape[1]), how


# ── Rating frames ─────────────────────────────────────────────────────────────

def scalars(clip: dict) -> np.ndarray:
    """One row per frame; not-a-number where something is unknown."""
    n = len(clip["clip"])
    return np.stack([np.asarray(clip["clip"], float), np.asarray(clip["aes"], float),
                     np.log1p(np.asarray(clip["sharp"], float)),
                     np.full(n, np.nan if clip["motion"] is None else np.log1p(float(clip["motion"])))], 1)


def rate_with(model: dict, clip: dict) -> np.ndarray:
    """How much the user would like each frame of {"emb", "clip", "aes", "sharp", "motion"}."""
    emb = (np.asarray(clip["emb"], np.float32) - model["emb_mean"]) / model["emb_size"]
    raw = np.nan_to_num((scalars(clip) - model["raw_mean"]) / model["raw_size"])
    return emb @ model["w_emb"] + raw @ model["w_raw"]


def enabled() -> bool:
    return bool((taste.read_json(taste.home() / "settings.json") or {}).get("enabled", True))


def in_use(backbone: str | None) -> tuple[dict | None, str]:
    """(the model, "") or (None, why it is not used). backbone: what the embeddings
    of the project come from, None when it has none."""
    try:
        with np.load(taste.home() / "model.npz") as z:
            model = {k: z[k] for k in z.files}
    except (OSError, ValueError):
        return None, "no model yet"
    if not enabled():
        return None, "switched off in the Taste window"
    if not bool(model["accepted"]):
        return None, "the last model was not clearly better than the present quality"
    if backbone is None:
        return None, "this project has no frame embeddings, run Analyze"
    if backbone != str(model["backbone"]):
        return None, f"the embeddings come from {backbone}, the model needs {model['backbone']}"
    return model, ""


# ── Training ──────────────────────────────────────────────────────────────────

def features(clips: dict[str, dict]) -> tuple[dict[str, dict], str]:
    """{id: per-frame scores and embeddings}, scoring what is not in features.npz yet."""
    store = taste.home() / "features.npz"

    def read() -> tuple[dict[str, dict], str]:
        try:
            with np.load(store) as z:
                ends = np.cumsum(z["counts"])[:-1]
                cols = [np.split(z[k], ends) for k in ("emb", "clip", "aes", "sharp")]
                return {n: dict(zip(("emb", "clip", "aes", "sharp"), v))
                        for n, *v in zip(z["names"].tolist(), *cols)}, str(z["backbone"])
        except (OSError, ValueError, KeyError):
            return {}, ""

    known, _ = read()
    frames: dict[str, list[str]] = {}
    for f in sorted((taste.home() / "frames").glob("*.jpg")):
        frames.setdefault(f.stem.rsplit("_", 1)[0], []).append(str(f))
    todo = [c for c in clips if c not in known and c in frames]
    if todo:
        prompts = {}
        for p in {clips[c]["project"] for c in todo}:
            cp = picture._project_config(Path(p))
            prompts[p] = [cp.get("clip_prompts", k, fallback="") for k in ("positive", "negative")]
        taste.write_json(taste.home() / "to_score.json", {
            "prompts": prompts, "clips": [{"id": c, "project": clips[c]["project"], "frames": frames[c]}
                                          for c in todo]})
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("clip_scan.py"))],
                              env={**os.environ, "CLIP_SCAN_PHASE": "taste", "WORK_DIR": str(taste.home()),
                                   "AUTO_DIR": str(taste.home()), "OPENBLAS_NUM_THREADS": ""})
        if done.returncode:
            raise RuntimeError("the frames could not be scored")
    return read()


def train(clips: dict[str, dict], scored: dict[str, dict], done: dict[int, str], pairs: list[dict],
          weak: list[dict], report=print) -> tuple[dict, dict]:
    """(model, report) from the ratings {pair: a | b | same}."""
    clips = {c: {**clips[c], **scored[c]} for c in clips if c in scored}
    y = {"a": 1.0, "b": 0.0, "same": 0.5}
    rated = [(p["a"], p["b"], y[done[p["id"]]], "repeats" in p) for p in pairs
             if p["id"] in done and p["a"] in clips and p["b"] in clips]
    extra = [(w["a"], w["b"]) for w in weak if w.get("a") in clips and w.get("b") in clips]
    data = Data(clips, rated, extra)
    # The present quality, as the project rates it and measured anew on the same frames
    ids = sorted({c for p in rated for c in p[:2]})
    fresh = {}
    for cam in {clips[c]["camera"] for c in ids}:
        mine = [c for c in ids if clips[c]["camera"] == cam]
        q = [_scale(np.array([np.mean(clips[c][k]) for c in mine])) for k in ("clip", "aes")]
        fresh |= dict(zip(mine, np.nan_to_num(np.mean(q, 0), nan=0.5)))
    now = np.array([[clips[a]["q"] - clips[b]["q"], fresh[a] - fresh[b]] for a, b, *_ in rated])
    result = check(data, now, report)
    w_emb, w_raw, how = final(data)
    flip = {"a": "b", "b": "a", "same": "same"}
    twice = [done[p["id"]] == flip[done[p["repeats"]]] for p in pairs
             if "repeats" in p and p["id"] in done and p["repeats"] in done]
    result |= {"ratings": len(done), "repeats": len(twice), "repeats_same": int(sum(twice)),
               "weak_used": len(extra) if how[2] else 0, "weak": len(extra), "at": time.time()}
    model = {"w_emb": w_emb.astype(np.float32), "w_raw": w_raw, "emb_mean": data.emb_mean,
             "emb_size": data.emb_size, "raw_mean": data.raw_mean, "raw_size": data.raw_size,
             "accepted": result["accepted"]}
    return model, result


def main() -> None:
    home, t0 = taste.home(), time.time()
    done, pairs = taste.ratings(), taste.read_lines(home / "pairs.jsonl")
    if len(done) < MIN_RATINGS:
        sys.exit(f"{len(done)} ratings, {MIN_RATINGS} are needed")
    weak = taste.read_lines(home / "weak.jsonl")
    need = {p[k] for p in pairs if p["id"] in done for k in ("a", "b")}
    need |= {w[k] for w in weak if "a" in w for k in ("a", "b")}
    clips = {c["id"]: c for c in taste.read_lines(home / "clips.jsonl") if c["id"] in need}
    print(f"Taste: {len(done)} ratings, {len(clips)} clips", flush=True)
    scored, backbone = features(clips)
    model, result = train(clips, scored, done, pairs, weak)
    part = home / "model.tmp.npz"
    np.savez(part, backbone=backbone, **model)
    part.replace(home / "model.npz")
    taste.write_json(home / "report.json", result)
    print(f"Taste model {'accepted' if result['accepted'] else 'not better, kept but not used'} "
          f"in {time.time() - t0:.0f}s: {json.dumps(result)}", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] != ["train"]:
        sys.exit(__doc__)
    main()
