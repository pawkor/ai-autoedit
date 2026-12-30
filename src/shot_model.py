"""A local vision model that describes shots, served by llama.cpp for as long as it is needed.

The server is a process of its own that listens on 127.0.0.1 only: when it ends, the card is
free again for sure. No picture leaves this machine."""
import base64
import ctypes
import hashlib
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

NEED_MB = 6900              # of memory on the card, with the pictures
ROOM_WAIT_SEC = 180.0       # for other programs to free it
START_SEC = 180.0
ANSWER_SEC = 90.0

ROADS = ("hairpins", "curves", "straight", "motorway", "gravel", "town", "tunnel", "bridge", "ferry", "parking", "none")
EVENTS = ("pass", "summit", "viewpoint", "hairpins", "ferry", "bridge", "tunnel", "gravel", "water crossing", "animals",
          "storm", "snow", "sunset", "landmark", "town", "people", "food", "lodging")
VIEWS = ("lake", "sea", "fjord", "mountains", "glacier", "forest", "waterfall", "none")
FLAWS = ("blocked view", "blurred", "dark", "dirty lens", "boring", "none")
SPOILED = ("nothing", "too dark", "view blocked", "blurred")


def _answer(**fields) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}


def _one_of(names) -> dict:
    return {"type": "string", "enum": list(names)}


NOTE = _answer(description={"type": "string", "maxLength": 260}, road=_one_of(ROADS),
               events={"type": "array", "items": _one_of(EVENTS), "maxItems": 5}, view=_one_of(VIEWS),
               flaws={"type": "array", "items": _one_of(FLAWS), "maxItems": 3},
               unique={"type": "integer", "minimum": 1, "maximum": 5})
SEEN = _answer(seen={"type": "string", "maxLength": 160}, shows={"type": "integer", "minimum": 0, "maximum": 3},
               best={"type": "integer", "minimum": 1, "maximum": 4}, spoiled=_one_of(SPOILED))

_SHOT = """These {n} frames, in order, come from one shot of a few seconds filmed during a motorcycle trip{when}. The camera is on the rider's helmet or on the motorcycle, so the handlebar, mirrors, windscreen or the rider may be in the picture; ignore them."""
_PHOTO = """This photo was taken during a motorcycle trip{when}."""
_DESCRIBE = """
Describe only what is clearly visible. Never guess a place name.
Answer in JSON:
- description: one English sentence saying what is seen. Do not start with the point of view or the camera.
- road: the road the motorcycle is on. Always choose the best match: motorway = several lanes in one direction with barriers; town = between houses, shops or parked cars; gravel = unpaved, dirt or loose stones, not old pale asphalt; tunnel = inside or entering one; bridge = on a large bridge; ferry = on a ferry; parking = standing still at a stop, car park or petrol station; hairpins = a bend that turns back by about 180 degrees is visible; curves = any other winding road; straight = any other straight road; none = no road at all.
- events: only those really visible, most shots have none. pass = the road crosses the highest point of a mountain road; summit = on top of a mountain; viewpoint = a place to stop with a wide view; ferry = on or boarding a ferry; bridge = crossing a large bridge; tunnel = going into, through or out of a tunnel, a nearly black picture in the daytime is a tunnel, not a night; gravel = riding an unpaved road; animals = live animals; snow = snow on the ground or on the mountains; sunset = a colourful evening sky or the sun close to the horizon; landmark = an unusual building or structure worth a photo; town = riding through a town or village; people = people close by at a stop; food = eating or drinking; lodging = a hotel or campsite.
- view: the one thing that dominates the landscape. lake, sea and fjord only when water is clearly visible; none = nothing of the list, for example fields, bushes or houses.
- flaws: what spoils the shot.
- unique: how special the shot is for a film of the whole trip. 1 = ordinary road like hours of others, 3 = pleasant, 5 = once in a trip."""
_CHECK = """
Does it show {what}?{about}
Judge only what is visible. Answer in JSON:
- seen: what of it is visible, in a few words, or "nothing"
- shows: 0 = nothing of it, 1 = only a hint, someone who was not there would not recognise it, 2 = clearly recognisable, 3 = it dominates the picture
- best: number of the frame that shows it best, counting from 1
- spoiled: what ruins the shot, if anything"""


class ModelError(RuntimeError):
    """The model cannot be used; the message says why."""


def _intro(pictures: list, clock: str) -> str:
    return (_SHOT if len(pictures) > 1 else _PHOTO).format(n=len(pictures), when=f" at {clock}" if clock else "")


def prompt_id(weights: Path) -> str:
    """Changes with the model, the prompts and the answers asked for."""
    text = json.dumps([_SHOT, _PHOTO, _DESCRIBE, _CHECK, NOTE, SEEN])
    return f"{weights.name}|{weights.stat().st_size}|{hashlib.sha256(text.encode()).hexdigest()[:16]}"


def missing(server: Path, weights: Path) -> str:
    """What has to be there first, "" when all of it is."""
    for f in (server, weights, projector(weights)):
        if not f.is_file():
            return f"{f} is missing, see docs/installation.md"
    return ""


def projector(weights: Path) -> Path:
    return weights.with_name(weights.stem + ".mmproj.gguf")


def _free_mb() -> int | None:
    r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                       capture_output=True, text=True)
    return None if r.returncode else int(r.stdout.split()[0])


def _die_with_parent() -> None:
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)          # PR_SET_PDEATHSIG


class Model:
    """with Model(server, weights) as m: m.describe(…). Raises ModelError."""

    def __init__(self, server: Path, weights: Path, log=print):
        self.server, self.weights, self.log = server, weights, log
        self.process = self._sink = None

    def __enter__(self) -> "Model":
        waited = 0.0
        while (free := _free_mb()) is not None and free < NEED_MB:
            if waited >= ROOM_WAIT_SEC:
                raise ModelError(f"not enough memory on the card, {free} of {NEED_MB} MB free")
            if not waited:
                self.log(f"  waiting for {NEED_MB} MB of free memory on the card")
            time.sleep(5)
            waited += 5
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self._sink = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                [str(self.server), "-m", str(self.weights), "--mmproj", str(projector(self.weights)),
                 "--host", "127.0.0.1", "--port", str(port), "-ngl", "99", "-c", "8192", "-np", "1", "-fa", "on",
                 "--jinja", "--no-webui", "--offline"],
                stdin=subprocess.DEVNULL, stdout=self._sink, stderr=subprocess.STDOUT, preexec_fn=_die_with_parent,
                env={**os.environ, "LD_LIBRARY_PATH": str(self.server.parent)})
            began = time.time()
            while not self._ready():
                if self.process.poll() is not None:
                    raise ModelError(f"the model did not start: {self._last_words()}")
                if time.time() - began > START_SEC:
                    raise ModelError(f"the model did not start in {START_SEC:.0f}s")
                time.sleep(0.5)
        except OSError as e:
            self.close()
            raise ModelError(f"the model did not start: {e}") from e
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self._sink:
            self._sink.close()

    def _ready(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.url}/health", timeout=2) as r:
                return json.load(r).get("status") == "ok"
        except (OSError, ValueError):
            return False

    def _last_words(self) -> str:
        self._sink.seek(0)
        lines = self._sink.read().decode(errors="replace").splitlines()
        wrong = [line for line in lines if "error" in line.lower() or "failed" in line.lower()]
        return (wrong or lines or ["no output"])[0].strip()[:200]

    def _ask(self, pictures: list[bytes], text: str, schema: dict) -> dict:
        content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(p).decode()}}
                   for p in pictures]
        body = {"messages": [{"role": "user", "content": [*content, {"type": "text", "text": text}]}],
                "temperature": 0, "seed": 1, "max_tokens": 300, "cache_prompt": False,
                "chat_template_kwargs": {"enable_thinking": False},
                "response_format": {"type": "json_schema", "json_schema": {"name": "shot", "strict": True, "schema": schema}}}
        request = urllib.request.Request(f"{self.url}/v1/chat/completions", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=ANSWER_SEC) as r:
                answer = json.loads(json.load(r)["choices"][0]["message"]["content"])
        except (OSError, ValueError, KeyError, IndexError) as e:
            if self.process.poll() is not None:
                raise ModelError(f"the model stopped: {self._last_words()}") from e
            raise ModelError(f"no usable answer from the model ({e})") from e
        if not isinstance(answer, dict) or set(schema["required"]) - answer.keys():
            raise ModelError("the answer of the model is incomplete")
        return answer

    def describe(self, pictures: list[bytes], clock: str = "") -> dict:
        """{"description", "road", "events", "view", "flaws", "unique"} of a shot."""
        return self._ask(pictures, _intro(pictures, clock) + _DESCRIBE, NOTE)

    def check(self, pictures: list[bytes], what: str, about: str = "") -> dict:
        """{"seen", "shows", "best", "spoiled"}: how well a shot shows something."""
        about = f' Another shot from this time was described like this: "{about}"' if about else ""
        return self._ask(pictures, _intro(pictures, "") + _CHECK.format(what=what, about=about), SEEN)
